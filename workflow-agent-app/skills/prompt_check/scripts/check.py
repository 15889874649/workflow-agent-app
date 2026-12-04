"""提示词校验闸（Step 8）：六节、@名单、@偏移、定义头、指代词，逐项代码判定。

payload: {"text": 完整提示词文本, "sections": {六节字典}, "selected": [标准名, ...]}
@ 提取与偏移口径复用 core/prompts.py 的 extract_mentions，不另起一套。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.prompts import SECTION_KEYS, extract_mentions, parse_sections  # noqa: E402

BANNED_DEIXIS = ("如参考图", "参考图中的", "见参考图", "图中人物",
                 "如图所示", "图中所示", "参考图里")


def run(payload: dict) -> dict:
    payload = payload or {}
    text = str(payload.get("text") or "")
    sections = payload.get("sections") or parse_sections(text)
    selected = [str(x) for x in (payload.get("selected") or [])]
    issues: list[str] = []

    # 1. 六节齐全
    for key in SECTION_KEYS:
        if not str(sections.get(key) or "").strip():
            issues.append(f"六节缺失或为空: {key}")

    # 2. 定义头格式：每个 selected 在 subject_definitions 里有「@名：」
    definitions = str(sections.get("subject_definitions") or "")
    for name in selected:
        if f"@{name}：" not in definitions:
            issues.append(f"主体定义缺定义头「@{name}：」（缺失或冒号不规范）")
    # 定义节里任何 @ 后面必须紧跟对应名字的全角冒号
    for m in extract_mentions(definitions):
        frag = definitions[m["start"]:m["end"] + 1]
        if not frag.endswith("："):
            issues.append(f"定义头格式错误: {frag!r}（@名字后应紧跟全角冒号）")

    # 3+4. 全文 @ 名单与 selected 一致；偏移逐处复核
    mentions = extract_mentions(text)
    for m in mentions:
        if text[m["start"]:m["end"]] != "@" + m["name"]:
            issues.append(f"@ 偏移对不齐: [{m['start']}:{m['end']}] 处为 "
                          f"{text[m['start']:m['end']]!r}")
    mentioned = sorted({m["name"] for m in mentions})
    if mentioned != sorted(set(selected)):
        issues.append(f"@ 名单与 selected 不一致：正文 {mentioned} vs 名单 {sorted(set(selected))}")

    # 5. 指代词
    for word in BANNED_DEIXIS:
        if word in text:
            issues.append(f"含禁用指代词「{word}」（视频模型看不到参考图，禁止出现）")

    # 6. [Shot n] 分段（detailed_description 应有镜头分段）
    dd = str(sections.get("detailed_description") or "")
    if dd and not re.search(r"\[Shot\s*\d+\]", dd):
        issues.append("detailed_description 未发现 [Shot n] 分段标记")

    ok = not issues
    summary = ("提示词校验通过" if ok else
               f"提示词校验未通过（{len(issues)} 项）：" + "；".join(issues))
    return {"ok": ok, "issues": issues,
            "stats": {"mention_count": len(mentions),
                      "mentioned_names": mentioned},
            "summary": summary}
