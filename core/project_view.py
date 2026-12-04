"""工程预览的数据层（只读）：直接读一个字字动画工程文件夹本身。

数据来源只有工程文件夹内的文件，不依赖 pipeline 运行状态、也不读
编排资料/清单.json（Step9 后编排资料会被移走留档）：
- project.db 的 panel 表（unique_name / position / data），data.$v 里取
  inherit_prompt、video_prompt（六节纯文本）、selected_*、scene_duration；
- characters/locations/items.json 的资产条目（id 键分别为
  character_id / location_id / item_id，图片取 reference_items[0].path）；
- 缩略图优先 thumbnails_500/ 里以 _{原图stem}.jpg 结尾的文件，没有则用原图。

本模块不依赖 Qt，GUI 和冒烟测试共用。

移植来源：~/workspace/ai-asset-app/app/project_view.py（已用真实工程验证过的
只读读法），除本段外与原文件保持一致。框架侧 Step9 导出后用它复验工程：
panel/资产/selected/mentions/六节齐全性都从工程文件夹本身读，不依赖管线状态。
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

# 六节顺序与中文名（与 selftest.SIX_SECTIONS 一致）
SECTION_ORDER = (
    "subject_definitions", "summary", "retention_analysis",
    "detailed_description", "overall_soundscape", "non_diegetic_music",
)
SECTION_LABELS = {
    "subject_definitions": "主体定义",
    "summary": "概述",
    "retention_analysis": "保持性分析",
    "detailed_description": "详细描述",
    "overall_soundscape": "整体音景",
    "non_diegetic_music": "非剧情音乐",
}
_SECTION_RE = re.compile(
    r"^(subject_definitions|summary|retention_analysis|detailed_description|"
    r"overall_soundscape|non_diegetic_music)\s*[:：]\s*\n?", re.M)

ASSET_TYPES = (
    # type_en, json 文件, 列表键, id 键, 中文名
    ("character", "characters.json", "characters", "character_id", "角色"),
    ("location", "locations.json", "locations", "location_id", "场景"),
    ("item", "items.json", "items", "item_id", "道具"),
)
TYPE_LABELS = {t[0]: t[4] for t in ASSET_TYPES}


@dataclass
class AssetView:
    type_en: str
    type_label: str
    asset_id: str
    name: str
    description: str = ""
    image_rel: str = ""
    image_path: Path | None = None   # 原图绝对路径（不存在时 None）
    thumb_path: Path | None = None   # 展示用图：优先缩略图，否则原图

    @property
    def key(self) -> tuple[str, str]:
        return (self.type_en, self.asset_id)


@dataclass
class MentionView:
    """video_prompt 里一处 @资产名 关联（来自 panel.data 的 video_prompt_mentions）。

    start/end 是在完整 video_prompt 文本中的偏移，video_prompt[start:end]
    应等于 text（即「@资产名」）。asset 是按 (type, entityId) 解析出的资产，
    工程里找不到时为 None。
    """
    index: int
    name: str
    type_en: str
    asset_id: str
    start: int
    end: int
    text: str = ""
    asset: AssetView | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.type_en, self.asset_id)


@dataclass
class PanelView:
    unique_name: str
    position: int
    duration: float = 0.0
    inherit_prompt: str = ""
    video_prompt: str = ""
    sections: dict[str, str] = field(default_factory=dict)
    # 每节正文在完整 video_prompt 中的 (start, end) 偏移（已去首尾空白）
    section_ranges: dict[str, tuple[int, int]] = field(default_factory=dict)
    mentions: list[MentionView] = field(default_factory=list)
    selected: dict[str, list[AssetView]] = field(default_factory=dict)

    @property
    def selected_all(self) -> list[AssetView]:
        out: list[AssetView] = []
        for type_en, _, _, _, _ in ASSET_TYPES:
            out.extend(self.selected.get(type_en, []))
        return out

    @property
    def missing_sections(self) -> list[str]:
        return [s for s in SECTION_ORDER if not self.sections.get(s, "").strip()]

    @property
    def complete(self) -> bool:
        """提示词齐全 = inherit_prompt 非空且六节都在、节内容非空。"""
        return bool(self.inherit_prompt.strip()) and not self.missing_sections

    @property
    def inherit_summary(self) -> str:
        text = " ".join(self.inherit_prompt.split())
        return text[:90] + ("…" if len(text) > 90 else "")


@dataclass
class ProjectView:
    project_dir: Path
    assets: dict[str, list[AssetView]] = field(default_factory=dict)
    panels: list[PanelView] = field(default_factory=list)

    @property
    def asset_count(self) -> int:
        return sum(len(v) for v in self.assets.values())

    @property
    def panel_count(self) -> int:
        return len(self.panels)

    def asset_lookup(self) -> dict[tuple[str, str], AssetView]:
        return {a.key: a for group in self.assets.values() for a in group}


def parse_video_prompt_sections(video_prompt: str) -> dict[str, str]:
    """按六节标题切分 video_prompt 纯文本，返回 {节名: 内容}（缺节不出现）。"""
    return {k: body for k, (body, _s, _e)
            in parse_video_prompt_section_ranges(video_prompt).items()}


def parse_video_prompt_section_ranges(
        video_prompt: str) -> dict[str, tuple[str, int, int]]:
    """切分六节，同时给出每节正文在完整 video_prompt 中的偏移。

    返回 {节名: (正文, start, end)}，正文已去首尾空白，
    video_prompt[start:end] == 正文。mentions 的偏移与此同一坐标系，
    详情页靠它把 @标记 定位到具体节里渲染。
    """
    video_prompt = video_prompt or ""
    out: dict[str, tuple[str, int, int]] = {}
    matches = list(_SECTION_RE.finditer(video_prompt))
    for i, m in enumerate(matches):
        seg_end = matches[i + 1].start() if i + 1 < len(matches) else len(video_prompt)
        raw = video_prompt[m.end():seg_end]
        body = raw.strip()
        start = m.end() + (len(raw) - len(raw.lstrip()))
        out[m.group(1)] = (body, start, start + len(body))
    return out


def _find_thumb(project_dir: Path, image_rel: str) -> Path | None:
    if not image_rel:
        return None
    tdir = project_dir / "thumbnails_500"
    if tdir.is_dir():
        suffix = f"_{Path(image_rel).stem}.jpg"
        for p in sorted(tdir.glob("*.jpg")):
            if p.name.endswith(suffix):
                return p
    return None


def _load_assets(project_dir: Path) -> dict[str, list[AssetView]]:
    assets: dict[str, list[AssetView]] = {}
    for type_en, fname, list_key, id_key, label in ASSET_TYPES:
        group: list[AssetView] = []
        path = project_dir / fname
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            for entry in data.get(list_key, []):
                refs = entry.get("reference_items") or []
                image_rel = refs[0].get("path", "") if refs else ""
                image_path = project_dir / image_rel if image_rel else None
                if image_path is not None and not image_path.exists():
                    image_path = None
                thumb = _find_thumb(project_dir, image_rel) or image_path
                group.append(AssetView(
                    type_en=type_en, type_label=label,
                    asset_id=str(entry.get(id_key, "")),
                    name=str(entry.get("name", "")),
                    description=str(entry.get("description", "")),
                    image_rel=image_rel, image_path=image_path, thumb_path=thumb,
                ))
        group.sort(key=lambda a: (int(a.asset_id) if a.asset_id.isdigit() else 0, a.asset_id))
        assets[type_en] = group
    return assets


def _load_panels(project_dir: Path,
                 lookup: dict[tuple[str, str], AssetView]) -> list[PanelView]:
    panels: list[PanelView] = []
    db_path = project_dir / "project.db"
    if not db_path.exists():
        return panels
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT unique_name, position, data FROM panel ORDER BY position").fetchall()
    finally:
        conn.close()
    selected_keys = {
        "character": "selected_character_ids",
        "location": "selected_locations",
        "item": "selected_items",
    }
    for unique_name, position, raw in rows:
        try:
            v = json.loads(raw).get("$v", {})
        except Exception:
            v = {}
        video_prompt = v.get("video_prompt") or ""
        selected: dict[str, list[AssetView]] = {}
        for type_en, key in selected_keys.items():
            resolved = []
            for aid in v.get(key) or []:
                asset = lookup.get((type_en, str(aid)))
                if asset is not None:
                    resolved.append(asset)
            selected[type_en] = resolved
        ranges = parse_video_prompt_section_ranges(video_prompt)
        mentions: list[MentionView] = []
        for idx, m in enumerate(v.get("video_prompt_mentions") or []):
            type_en = str(m.get("type", ""))
            asset_id = str(m.get("entityId") or m.get("id") or "")
            mentions.append(MentionView(
                index=idx,
                name=str(m.get("name", "")),
                type_en=type_en,
                asset_id=asset_id,
                start=int(m.get("start") or 0),
                end=int(m.get("end") or 0),
                text=str(m.get("text") or ""),
                asset=lookup.get((type_en, asset_id)),
            ))
        panels.append(PanelView(
            unique_name=unique_name,
            position=int(position),
            duration=float(v.get("scene_duration") or 0.0),
            inherit_prompt=v.get("inherit_prompt") or "",
            video_prompt=video_prompt,
            sections={k: body for k, (body, _s, _e) in ranges.items()},
            section_ranges={k: (s, e) for k, (_b, s, e) in ranges.items()},
            mentions=mentions,
            selected=selected,
        ))
    return panels


def load_project(project_dir: Path | str) -> ProjectView:
    """读一个工程文件夹，返回预览数据。文件夹/db 不存在时返回空结构。"""
    project_dir = Path(project_dir)
    assets = _load_assets(project_dir)
    lookup = {a.key: a for group in assets.values() for a in group}
    panels = _load_panels(project_dir, lookup)
    return ProjectView(project_dir=project_dir, assets=assets, panels=panels)
