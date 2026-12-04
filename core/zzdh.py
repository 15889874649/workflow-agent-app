"""字字动画工程模块（Step6 骨架 / Step9 组装导出 / 出厂校验）。

本模块是纯本地代码，不调任何 API。实现全部移植自已验证过的代码，不凭记忆重猜：
- 骨架资源：resources/工程骨架/，源自 ~/workspace/ai-asset-app/resources/工程骨架
  （与字字动画样例工程同款骨架：project.db 五表 + 全套设置文件），本框架已收编一份。
- build_panel_data：移植自 ~/workspace/ai-asset-app/app/panel_data.py
  （panel.data 的 $v 结构与样例工程《雨停以后才开门》逐字一致）。
- fill_asset_jsons：移植自 ~/workspace/ai-asset-app/app/finalize.py 的 _fill_asset_jsons。
- make_thumbnail：复刻自 ~/workspace/zizi-convert/convert.py（规则照旧应用
  app/pipeline._make_thumbnail：md5(文件名)[:8] 前缀 + _{stem}.jpg，宽 >500 才缩放）。
- validate_project：校验口径移植自 ~/workspace/zizi-convert/validate.py
  （曾对真实转换工程 19/19 通过），改为参数化期望值，读取走 core/project_view.py。
- 资产编号与道具筛选：照旧应用 app/skeleton.assign_asset_ids 与 zizi-convert
  build_registry 的口径——按分镜首次出现顺序编号（每类独立从 1 起、只追加不重排）；
  角色/场景必生图，道具只给「出现组数 ≥ 2 或关键道具」生图。

数据映射口径（框架 → 字字动画 panel，与已验证工程一致）：
- panel.video_prompt 只装六节主体（core.prompts.render_sections 的渲染文本）；
- panel.inherit_prompt = 「提示词前缀，提示词后缀」+ 空行 + 框架的继承提示词段
  （全片连续性锁定 + 本组起止状态）——画风与避雷项随继承段入 panel，
  与空间版工程 inherit_prompt 头部带画风锁定的做法一致；
- 框架侧的完整装配文本（参考提示词+前缀+继承+六节+后缀）保存在
  artifacts/step8_prompts.json，是框架的口径，不直接写进 panel。
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image

APP_ROOT = Path(__file__).resolve().parent.parent
SKELETON_DIR = APP_ROOT / "resources" / "工程骨架"

TYPE_LABEL = {"character": "角色", "location": "场景", "item": "道具"}
TYPE_DIR = {"character": "character_images", "location": "location_images",
            "item": "item_images"}
REQUIRED_DIRS = ["character_images", "location_images", "item_images",
                 "thumbnails_500", "audio", ".backups"]
ASSET_FILES = {
    "character": ("characters.json", "characters", "character_id", "next_character_id"),
    "location": ("locations.json", "locations", "location_id", "next_location_id"),
    "item": ("items.json", "items", "item_id", "next_item_id"),
}


def normalize_model(name: str) -> str:
    return (name or "").strip().lower()


def project_folder_name(project_name: str) -> str:
    """工程文件夹名：项目名去掉书名号与首尾空白（字字动画工程目录名口径）。"""
    return (project_name or "").strip().strip("《》").strip()


# ================= 资产编号（Step6） =================

def number_assets(registry: dict[str, Any],
                  group_ids: list[str]) -> list[dict[str, Any]]:
    """把框架资产注册表编号成字字动画口径的资产清单。

    按分镜首次出现顺序排序（同序时保持注册表原序），每类独立从 1 起编号。
    返回的条目字段：framework_id（框架注册表 id）、id（int 编号）、type_en、
    type（中文）、name、description、state_lock、panels、appear_count、
    key_item、generate_image、skip_reason、image（目标相对路径）、image_status。
    """
    group_index = {g: i for i, g in enumerate(group_ids)}
    assets = list(registry.get("assets") or [])

    def first_seen(a: dict[str, Any]) -> int:
        idx = [group_index[p] for p in a.get("panels", []) if p in group_index]
        return min(idx) if idx else len(group_ids) + 1

    ordered = sorted(enumerate(assets), key=lambda t: (first_seen(t[1]), t[0]))
    counters = {"character": 0, "location": 0, "item": 0}
    out: list[dict[str, Any]] = []
    for _, a in ordered:
        type_en = str(a.get("type") or "item")
        counters[type_en] = counters.get(type_en, 0) + 1
        aid = counters[type_en]
        panels = list(a.get("panels") or [])
        key_item = bool(a.get("key_item", False))
        # 道具筛选（v61/旧应用已定规则）：角色/场景必生图；道具只给出场 ≥2 组
        # 或关键道具，其余保留文字条目靠描述被 @ 引用，不挂图片。
        generate = type_en != "item" or len(panels) >= 2 or key_item
        skip_reason = "" if generate else (
            f"道具出现 {len(panels)} 组（<2）且非关键道具，按筛选规则跳过生图")
        out.append({
            "framework_id": a.get("id"),
            "id": aid,
            "type_en": type_en,
            "type": TYPE_LABEL.get(type_en, type_en),
            "name": a.get("name", ""),
            "description": a.get("description", ""),
            "state_lock": a.get("state_lock", "无"),
            "text_check": a.get("text_check", "无"),
            "panels": panels,
            "appear_count": len(panels),
            "key_item": key_item,
            "generate_image": generate,
            "skip_reason": skip_reason,
            "image": f"{TYPE_DIR[type_en]}/{type_en}_{aid}_1.png",
            "image_status": "待生成" if generate else "跳过生图（低频非关键道具）",
        })
    return out


# ================= Step6：工程骨架 =================

def create_skeleton(zzdh_dir: Path, params: dict[str, Any],
                    numbered: list[dict[str, Any]],
                    group_ids: list[str]) -> dict[str, Any]:
    """在 zzdh_dir 落字字动画工程骨架，返回 bundle（供 Step7/9 用的清单）。

    骨架整套复制自 resources/工程骨架（project.db 空库五表 + 设置文件），
    只改 video_model_setting 的 model（规范小写）/aspect_ratio/duration 占位符。
    bundle 不写进工程目录（保持工程文件夹纯净），由调用方落盘到框架项目目录。
    """
    zzdh_dir = Path(zzdh_dir)
    zzdh_dir.mkdir(parents=True, exist_ok=True)
    for item in SKELETON_DIR.iterdir():
        target = zzdh_dir / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)
    for d in REQUIRED_DIRS:
        (zzdh_dir / d).mkdir(parents=True, exist_ok=True)

    vms_path = zzdh_dir / "video_model_setting.json"
    vms = json.loads(vms_path.read_text(encoding="utf-8"))
    vms.setdefault("zzdh_setting", {})["model"] = normalize_model(
        params.get("video_model", ""))
    vms["zzdh_setting"]["aspect_ratio"] = params.get("aspect_ratio", "16:9")
    vms["zzdh_setting"]["duration"] = "__scene_duration__"
    vms_path.write_text(json.dumps(vms, ensure_ascii=False, indent=4),
                        encoding="utf-8")

    return {
        "project_name": params.get("project_name", ""),
        "folder_name": zzdh_dir.name,
        "video_model": normalize_model(params.get("video_model", "")),
        "aspect_ratio": params.get("aspect_ratio", "16:9"),
        "shot_seconds": params.get("shot_seconds", 15),
        "assets": numbered,
        "panels": list(group_ids),
    }


def render_bundle_md(bundle: dict[str, Any]) -> str:
    """工程清单（人读版）：资产编号/目标图片/状态 + 分镜组清单。"""
    lines = [f"# {bundle['project_name']} · 工程清单（Step6 骨架）", "",
             "## 资产（编号只许追加、不许重排）", "",
             "| 类型 | ID | 名称 | 目标图片 | 状态 | 出现分镜 |",
             "|---|---|---|---|---|---|"]
    for a in bundle["assets"]:
        target = a["image"] if a.get("generate_image", True) else "（不生图，仅文字条目）"
        lines.append(f"| {a['type']} | {a['id']} | {a['name']} | {target} | "
                     f"{a['image_status']} | {'、'.join(a['panels'])} |")
    lines += ["", "## 分镜组", ""]
    for g in bundle["panels"]:
        lines.append(f"- {g}")
    return "\n".join(lines) + "\n"


# ================= panel.data 构建（移植 panel_data.py） =================

def _mention(asset: dict[str, Any], start: int, project_dir: Path) -> dict[str, Any]:
    t, i, name = asset["type_en"], str(asset["id"]), asset["name"]
    rel = asset["image"]
    token = f"@Z_{t}_{i}_image"
    return {
        "id": i, "entityId": i, "name": name, "type": t, "variant": "image",
        "label": name, "text": f"@{name}", "start": start, "end": start + len(name) + 1,
        "thumbnail": "", "thumbnailUrl": "",
        "image": str(project_dir / rel),
        "imageUrl": "", "mediaUrl": "", "audio": "", "audioUrl": "",
        "video": "", "videoUrl": "",
        "assetId": f"zizi-{t}-{i}", "assetItemId": f"zizi-{t}-{i}-img-0",
        "canvasToken": token, "token": token, "tokenText": token,
    }


def build_panel_data(unique_name: str, position: int, inherit_prompt: str,
                     video_prompt: str, selected_assets: list[dict[str, Any]],
                     shot_duration: float, project_dir: Path) -> dict[str, Any]:
    """selected_assets: number_assets 的条目（含 id/type_en/name/image）。"""
    selected: dict[str, list[str]] = {"character": [], "location": [], "item": []}
    by_name: dict[str, dict[str, Any]] = {}
    for a in selected_assets:
        selected[a["type_en"]].append(str(a["id"]))
        by_name[a["name"]] = a

    mentions = []
    for m in re.finditer(r"@([^\s：:，,。；;]+)", video_prompt):
        a = by_name.get(m.group(1))
        if a is not None:
            mentions.append(_mention(a, m.start(), project_dir))

    # reference_items 只列真实存在的图片：被筛选跳过的道具仍可被 @ 引用
    # （mentions 照常生成），但不挂不存在的图片路径。
    reference_items = [
        {"path": a["image"], "media_type": "image",
         "entity_type": a["type_en"], "entity_id": str(a["id"])}
        for a in selected_assets
        if (project_dir / a["image"]).exists()
    ]

    v = {
        "unique_name": unique_name,
        "prompt": "", "processed_prompt": "", "paperwork": "", "negative_prompt": "",
        "voice": "", "selected_index": 0, "selected_index_list": [],
        "last_processed_prompt": "", "last_gen_prompt": "", "now_gen_prompt": "",
        "now_processed_prompt": "", "processed_gen_prompt": "", "effect": "",
        "generating_prompt": "", "generating_gen_prompt": "",
        "inherit_prompt": inherit_prompt,
        "seed_list": [-1, -1, -1, -1],
        "infotext_list": ["", "", "", ""],
        "ext_list": ["png", "png", "png", "png"],
        "effect1": "", "effect2": "", "effect3": "", "effect4": "",
        "is_key_frame": False, "lock_seed": -1, "last_gen_paperwork": "",
        "re_creation": False, "re_creation_video": False,
        "re_creation_origin_paper": "", "re_creation_origin_start_time": 0,
        "re_creation_origin_end_time": 0,
        "srt_duration": [], "out_srt_duration": [],
        "viewer_index": position + 1,
        "external_audio_paths": [], "external_merged_audio_path": None,
        "completed": None, "controlnet_data": [],
        "animatediff_data": {"$o": "AnimatedDiffData",
                             "$v": {"enable": False, "frame": 16, "fps": 8}},
        "img2img_data": {"$o": "Img2ImgData",
                         "$v": {"enable": False, "denoising_strength": 0.5,
                                "img_path": ""}},
        "lock_seed_type": 0,
        "selected_character_ids": selected["character"],
        "selected_locations": selected["location"],
        "selected_items": selected["item"],
        "processed_prompt_mentions": [],
        "video_prompt_mentions": mentions,
        "inherit_prompt_mentions": [],
        "paperwork_unique_names": [],
        "deleted": False, "generation_round": 0, "history_images": [],
        "display_round": 1, "video_prompt_mode": True,
        "video_prompt": video_prompt,
        "first_frame_prompt": "", "end_frame_prompt": "",
        "first_frame_prompt_modified": False, "end_frame_prompt_modified": False,
        "first_frame_image_path": "", "end_frame_image_path": "",
        "first_frame_ref_prompt": "", "end_frame_ref_prompt": "",
        "batch_num": 1, "video_batch_num": 1, "generation_status": None,
        "pending_video_tasks": [], "grid_type": "", "grid_type_auto": False,
        "scene_duration": float(shot_duration),
        "generation_scene_duration": 0.0, "scene_duration_target": 0.0,
        "leading_gap_seconds": 0.0, "trailing_gap_seconds": 0.0,
        "clip_in_seconds": 0.0, "clip_out_seconds": 0.0,
        "clip_timeline_excluded": False, "clip_video_windows": {},
        "reference_items": reference_items,
        "comic_layout": {}, "video_model_override": {}, "image_model_override": {},
        "re_creation_origin_cut_time": 0, "history_images_v2": {},
    }
    return {"$o": "ImageViewerData", "$v": v}


# ================= 资产 JSON（移植 finalize._fill_asset_jsons） =================

def fill_asset_jsons(project_dir: Path, assets: list[dict[str, Any]]) -> None:
    grouped: dict[str, list[dict[str, Any]]] = {"character": [], "location": [],
                                                "item": []}
    for a in assets:
        grouped[a["type_en"]].append(a)
    for type_en, group in grouped.items():
        fname, list_key, id_key, next_key = ASSET_FILES[type_en]
        entries = []
        for a in sorted(group, key=lambda x: x["id"]):
            # 被筛选跳过的道具保留条目但图片列表为空（靠文字描述被 @ 引用）。
            has_image = (project_dir / a["image"]).exists()
            entry: dict[str, Any] = {
                id_key: str(a["id"]),
                "name": a["name"],
                "alias": "",
                "description": a["description"],
                "show_in_main": False,
                "ref_type": "image",
                "reference_items": [{
                    "path": a["image"],
                    "media_type": "image",
                    "reference_id": f"app-{type_en}-{a['id']}-img-0",
                }] if has_image else [],
            }
            if type_en == "character":
                entry["voice_id"] = None
            entries.append(entry)
        data = {next_key: (max((a["id"] for a in group), default=0) + 1),
                list_key: entries}
        (project_dir / fname).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ================= 缩略图（复刻 zizi-convert.make_thumbnail） =================

def make_thumbnail(project_dir: Path, image_path: Path) -> Path:
    """宽 >500 才缩放；文件名 md5(原图名)[:8] 前缀 + _{stem}.jpg；同步 config。"""
    im = Image.open(image_path).convert("RGB")
    w, h = im.size
    if w > 500:
        im = im.resize((500, max(1, round(h * 500 / w))))
    stem = image_path.stem
    prefix = hashlib.md5(image_path.name.encode("utf-8")).hexdigest()[:8]
    tdir = project_dir / "thumbnails_500"
    tdir.mkdir(exist_ok=True)
    out = tdir / f"{prefix}_{stem}.jpg"
    im.save(out, format="JPEG", quality=85)
    cfg_path = tdir / "thumbnail_config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        cfg = {"version": 2, "max_size": 500}
    count = len(list(tdir.glob("*.jpg")))
    cfg.update({"width": im.width, "height": im.height,
                "aspect_ratio": im.width / max(im.height, 1),
                "image_count": count})
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    return out


def to_png_bytes(src: Path) -> bytes:
    """把任意图片文件读成 PNG 字节（落位时统一转 PNG，与骨架命名口径一致）。"""
    im = Image.open(src)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


# ================= Step9：组装导出 =================

def export_project(zzdh_dir: Path, bundle: dict[str, Any],
                   panels: list[dict[str, Any]]) -> int:
    """把 panels 写进工程：资产 JSON → panel 入库 → progress_settings。

    panels 每项：{gid, position, inherit_prompt, video_prompt,
                  selected: [numbered asset 条目, ...]}（顺序即 reference_items 顺序）。
    返回实际入库的 panel 数。图片必须在此之前已由 Step7 落位
    （reference_items 按文件存在与否生成）。
    """
    zzdh_dir = Path(zzdh_dir)
    fill_asset_jsons(zzdh_dir, bundle["assets"])
    shot_duration = float(bundle.get("shot_seconds") or 15)
    conn = sqlite3.connect(zzdh_dir / "project.db")
    written = 0
    try:
        for p in panels:
            data = build_panel_data(p["gid"], int(p["position"]),
                                    p["inherit_prompt"], p["video_prompt"],
                                    p["selected"], shot_duration, zzdh_dir)
            conn.execute("DELETE FROM panel WHERE unique_name = ?", (p["gid"],))
            conn.execute(
                "INSERT INTO panel (unique_name, position, data, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (p["gid"], int(p["position"]),
                 json.dumps(data, ensure_ascii=False), int(time.time() * 1000)))
            written += 1
        conn.commit()
    finally:
        conn.close()

    ps_path = zzdh_dir / "progress_settings.json"
    try:
        ps = json.loads(ps_path.read_text(encoding="utf-8"))
    except Exception:
        ps = {"generated_images_count": 0, "generated_videos_count": 0}
    ps["generated_images_count"] = sum(
        1 for a in bundle["assets"] if (zzdh_dir / a["image"]).exists())
    ps_path.write_text(json.dumps(ps, ensure_ascii=False, indent=4),
                       encoding="utf-8")
    return written


# ================= 出厂校验（口径移植 zizi-convert/validate.py） =================

def _subject_definition_names(video_prompt: str) -> list[str]:
    from .project_view import parse_video_prompt_sections
    body = parse_video_prompt_sections(video_prompt).get(
        "subject_definitions", "")
    return re.findall(r"@([^\s：:，,。；;]+)", body)


def validate_project(zzdh_dir: Path,
                     expected: dict[str, Any]) -> list[tuple[bool, str]]:
    """逐项校验工程文件夹，返回 [(ok, 说明)]，不只报总数。

    expected: {panel_count, asset_counts: {type_en: n},
               selected: {gid: [资产名, ...]}, shot_seconds,
               model, aspect_ratio}
    """
    from .project_view import load_project
    zzdh_dir = Path(zzdh_dir)
    results: list[tuple[bool, str]] = []

    def check(ok: bool, label: str) -> None:
        results.append((bool(ok), label))

    exp_selected: dict[str, list[str]] = expected.get("selected") or {}

    view = load_project(zzdh_dir)
    exp_counts = expected.get("asset_counts") or {}
    for t, n in exp_counts.items():
        names = [a.name for a in view.assets.get(t, [])]
        check(len(names) == n, f"{t} 资产数 = {len(names)}（期望 {n}）：{names}")
    check(view.asset_count == sum(exp_counts.values()),
          f"资产总数 = {view.asset_count}（期望 {sum(exp_counts.values())}）")
    check(view.panel_count == expected.get("panel_count"),
          f"分镜组数 = {view.panel_count}（期望 {expected.get('panel_count')}）")

    all_sel_ok = True
    for pv in view.panels:
        got = sorted(a.name for a in pv.selected_all)
        want = sorted(exp_selected.get(pv.unique_name, []))
        if got != want:
            all_sel_ok = False
            results.append((False, f"{pv.unique_name} selected 读出 {got} ≠ 期望 {want}"))
    check(all_sel_ok, "每组 selected 名单与期望逐组一致")

    incomplete = [pv.unique_name for pv in view.panels if not pv.complete]
    check(not incomplete,
          f"提示词齐全性：inherit 非空且六节齐全（不齐全：{incomplete}）")

    total_mentions = 0
    mention_problems: list[str] = []
    for pv in view.panels:
        vp = pv.video_prompt
        expect_n = sum(
            1 for m in re.finditer(r"@([^\s：:，,。；;]+)", vp)
            if m.group(1) in exp_selected.get(pv.unique_name, []))
        total_mentions += len(pv.mentions)
        if len(pv.mentions) != expect_n:
            mention_problems.append(
                f"{pv.unique_name} mentions {len(pv.mentions)} ≠ 正文@数 {expect_n}")
        for mv in pv.mentions:
            if vp[mv.start:mv.end] != mv.text or mv.text != "@" + mv.name:
                mention_problems.append(f"{pv.unique_name} 偏移错位 @{mv.name}")
            if mv.asset is None:
                mention_problems.append(
                    f"{pv.unique_name} mention @{mv.name} 未解析到资产")
    check(not mention_problems,
          f"mentions 共 {total_mentions} 处，偏移/解析全部正确"
          + (f"（问题：{mention_problems}）" if mention_problems else ""))

    sd_bad = [pv.unique_name for pv in view.panels
              if sorted(set(_subject_definition_names(pv.video_prompt)))
              != sorted(exp_selected.get(pv.unique_name, []))]
    check(not sd_bad, f"subject_definitions 与 selected 一致（不一致：{sd_bad}）")

    conn = sqlite3.connect(zzdh_dir / "project.db")
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        need = {"meta", "panel", "section_kv", "gen_task", "retired_media"}
        check(need <= tables, f"project.db 五表齐全：{sorted(tables)}")
        rows = conn.execute(
            "SELECT unique_name, position, data FROM panel ORDER BY position"
        ).fetchall()
        check(len(rows) == expected.get("panel_count"),
              f"panel 行数 = {len(rows)}（期望 {expected.get('panel_count')}）")
        dur_ok, key_ok = True, True
        for _gid, _pos, raw in rows:
            v = json.loads(raw).get("$v", {})
            if float(v.get("scene_duration") or 0) != float(
                    expected.get("shot_seconds") or 15):
                dur_ok = False
            for k in ("inherit_prompt", "video_prompt", "video_prompt_mentions",
                      "selected_character_ids", "selected_locations",
                      "selected_items", "reference_items"):
                if k not in v:
                    key_ok = False
        check(dur_ok, f"每组 scene_duration = {expected.get('shot_seconds')}")
        check(key_ok, "每组 $v 关键键齐全（inherit/video_prompt/mentions/"
                      "selected_*/reference_items）")
    finally:
        conn.close()

    vms = json.loads((zzdh_dir / "video_model_setting.json").read_text(
        encoding="utf-8"))
    s = vms.get("zzdh_setting", {})
    check(s.get("model") == expected.get("model"),
          f"video_model_setting.model = {s.get('model')}")
    check(s.get("generation_mode") == "参考生视频",
          f"generation_mode = {s.get('generation_mode')}")
    check(s.get("aspect_ratio") == expected.get("aspect_ratio"),
          f"aspect_ratio = {s.get('aspect_ratio')}")
    check(s.get("duration") == "__scene_duration__",
          f"duration = {s.get('duration')}")

    files_ok = True
    for t, (fname, list_key, id_key) in {
            t: (v[0], v[1], v[2]) for t, v in ASSET_FILES.items()}.items():
        path = zzdh_dir / fname
        if not path.exists():
            files_ok = False
            results.append((False, f"缺资产文件 {fname}"))
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get(list_key, [])
        if len(entries) != exp_counts.get(t, 0):
            files_ok = False
            results.append((False, f"{fname} 条目数 {len(entries)} ≠ 期望 "
                                   f"{exp_counts.get(t, 0)}"))
            continue
        next_key = ASSET_FILES[t][3]
        want_next = (max((int(e.get(id_key)) for e in entries), default=0) + 1)
        if data.get(next_key) != want_next:
            files_ok = False
            results.append((False, f"{fname} next_id={data.get(next_key)} ≠ {want_next}"))
        for e in entries:
            for ref in e.get("reference_items", []):
                p = zzdh_dir / ref["path"]
                if not p.exists():
                    files_ok = False
                    results.append((False, f"{fname}：图不存在 {ref['path']}"))
                    continue
                thumbs = [x for x in (zzdh_dir / "thumbnails_500").glob("*.jpg")
                          if x.name.endswith(f"_{p.stem}.jpg")]
                if not thumbs:
                    files_ok = False
                    results.append((False, f"{fname}：缺缩略图 _{p.stem}.jpg"))
    check(files_ok, "资产 JSON 条目/next_id 正确，master 图与缩略图都存在")
    return results


def package_zip(zzdh_dir: Path, exports_dir: Path,
                zip_name: str | None = None) -> Path:
    """把工程文件夹打成 zip（顶层文件夹名 = 工程文件夹名），落到 exports_dir。"""
    zzdh_dir = Path(zzdh_dir)
    exports_dir = Path(exports_dir)
    exports_dir.mkdir(parents=True, exist_ok=True)
    out = exports_dir / (zip_name or f"{zzdh_dir.name}-字字动画工程.zip")
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(zzdh_dir.rglob("*")):
            if p.is_file():
                zf.write(p, Path(zzdh_dir.name) / p.relative_to(zzdh_dir))
    return out
