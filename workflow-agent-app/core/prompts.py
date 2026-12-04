"""提示词装配器（约束层第 5 件之二：格式由代码定）。

最终提示词不许模型自由写全文，由程序按固定顺序拼装：
    参考提示词， 提示词前缀， 继承提示词， 六节主体， 提示词后缀
非空段之间以「, 」连接（与字字动画的拼接习惯一致）；六节主体内部逐节成行，
格式为「节名: 内容」。模型只负责六节里的创意内容，格式错误从根上消除。

同时提供 @ 资产名引用的提取/偏移工具，供 prompt_check 校验闸使用：
extract_mentions 返回每处 @ 的 {name, start, end}，且保证 text[start:end] == "@"+name。
"""
from __future__ import annotations

import re
from typing import Any

# 六节固定顺序（与字字动画样例工程的 video_prompt 结构一致）
SECTION_KEYS = (
    "subject_definitions",
    "summary",
    "retention_analysis",
    "detailed_description",
    "overall_soundscape",
    "non_diegetic_music",
)

SECTION_LABELS = {
    "subject_definitions": "主体定义",
    "summary": "概述",
    "retention_analysis": "保留分析",
    "detailed_description": "详细描述",
    "overall_soundscape": "整体音景",
    "non_diegetic_music": "非叙事音乐",
}

# @名字：名字由非空白、非标点、非 @ 的字符组成（中文名可含 ·、数字、字母）
_MENTION_RE = re.compile(r"@([^\s@：:，,、；;。！？!?…—\"'“”‘’（）()\[\]【】\n]+)")


def extract_mentions(text: str) -> list[dict[str, Any]]:
    """提取文本中全部 @资产名引用，返回 [{name, start, end}]（end 为不含下标）。

    start/end 按 Python 字符串下标计，调用方可用 text[start:end] 复核。
    """
    out: list[dict[str, Any]] = []
    for m in _MENTION_RE.finditer(text or ""):
        out.append({"name": m.group(1), "start": m.start(), "end": m.end()})
    return out


def mention_names(text: str) -> list[str]:
    """按出现顺序返回 @ 名字列表（可重复）。"""
    return [m["name"] for m in extract_mentions(text)]


def build_reference_prompt(registry: dict[str, Any],
                           selected_ids: list[str]) -> str:
    """参考提示词：由程序按 selected 的 id 顺序从注册表回填标准名生成，模型不写。"""
    by_id = {a["id"]: a for a in registry.get("assets", [])}
    type_label = {"character": "角色", "location": "场景", "item": "道具"}
    parts = []
    for aid in selected_ids:
        a = by_id.get(aid)
        if a:
            parts.append(f"@{a['name']}（{type_label.get(a['type'], a['type'])}）")
    if not parts:
        return ""
    return "本组出镜资产：" + "、".join(parts) + "。"


def build_subject_definitions(registry: dict[str, Any],
                              selected_ids: list[str]) -> str:
    """主体定义节：每个 selected 资产一段「@标准名：外观描述」，全部由注册表回填。

    名字与描述只能来自注册表——这一节模型一个字都写不了，名字漂移在此断绝。
    """
    by_id = {a["id"]: a for a in registry.get("assets", [])}
    segs = []
    for aid in selected_ids:
        a = by_id.get(aid)
        if a:
            segs.append(f"@{a['name']}：{a['description']}")
    return "".join(segs)


def render_sections(sections: dict[str, str]) -> str:
    """六节主体渲染：按固定顺序逐节成行「节名: 内容」，缺节直接抛错。"""
    missing = [k for k in SECTION_KEYS if not str(sections.get(k) or "").strip()]
    if missing:
        raise ValueError(f"六节主体缺节或为空: {missing}")
    return "\n".join(f"{k}: {str(sections[k]).strip()}" for k in SECTION_KEYS)


def parse_sections(rendered: str) -> dict[str, str]:
    """render_sections 的逆操作：从渲染文本里拆回六节（供校验闸使用）。"""
    out: dict[str, str] = {}
    current: str | None = None
    for line in (rendered or "").splitlines():
        m = re.match(r"^(" + "|".join(SECTION_KEYS) + r"):\s*(.*)$", line)
        if m:
            current = m.group(1)
            out[current] = m.group(2)
        elif current:
            out[current] += "\n" + line
    return {k: v.strip() for k, v in out.items()}


def assemble_prompt(reference_prompt: str = "", prefix: str = "",
                    inherit_prompt: str = "",
                    sections: dict[str, str] | None = None,
                    suffix: str = "") -> str:
    """按固定顺序装配完整提示词：参考提示词，前缀，继承提示词，六节主体，后缀。

    空段自动跳过；sections 给定时先经 render_sections 渲染（缺节抛错）。
    """
    parts: list[str] = []
    for part in (reference_prompt, prefix, inherit_prompt):
        if str(part or "").strip():
            parts.append(str(part).strip())
    if sections is not None:
        parts.append(render_sections(sections))
    if str(suffix or "").strip():
        parts.append(str(suffix).strip())
    return ", ".join(parts)
