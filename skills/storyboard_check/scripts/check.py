"""分镜校验闸（Step 4 后）：结构化检查分镜组，而不是让模型自查。

调用方式（新口径）：
    run({"groups": [...], "expected_groups": 2, "shot_seconds": 15})
groups 每组结构：
    {gid, duration, location, characters[], items[],
     start_state{资产名: 状态}, key_action, end_state{资产名: 状态},
     shots[{framing 景别, camera 机位/运动, content, seconds}]}

检查项：
  1. 组数 == expected_groups（时长算术算定的组数，多一组少一组都不过）；
  2. 每组必填字段齐全：gid/时长/场景/角色/物品/起始状态/关键动作/结束状态/shots；
  3. 每组时长 == shot_seconds，且组内 shots 秒数之和 == 组时长；
  4. 候选名一致性：同一资产在所有组里写法必须唯一——
     角色/物品名做「互为子串」检测（如「女孩」与「小女孩」），场景名全片只许一种写法；
  5. gid 唯一且形如 S15-001。

兼容旧口径：payload 只有 text 时走示例级检查（@引用 + [Shot n] 标记），
保证框架既有 demo/selftest 不回归。
"""
from __future__ import annotations

import re


def _legacy(text: str) -> dict:
    issues: list[str] = []
    if "@" not in text:
        issues.append("未发现 @资产名 引用")
    if not re.search(r"\[Shot\s*\d+\]", text):
        issues.append("未发现 [Shot n] 分段标记")
    ok = not issues
    return {"ok": ok, "issues": issues,
            "summary": "分镜校验通过" if ok else "分镜校验未通过：" + "；".join(issues)}


def _substring_variants(names: list[str]) -> list[str]:
    """同一资产的两种写法：互为子串的名字对（如 女孩 ⊂ 小女孩）。"""
    uniq = sorted(set(names))
    bad = []
    for i in range(len(uniq)):
        for j in range(i + 1, len(uniq)):
            a, b = uniq[i], uniq[j]
            if a and b and (a in b or b in a):
                bad.append(f"「{a}」与「{b}」疑似同一资产的两种写法")
    return bad


def run(payload: dict) -> dict:
    payload = payload or {}
    if "groups" not in payload:
        return _legacy(str(payload.get("text", "") or ""))

    groups = payload.get("groups") or []
    expected = payload.get("expected_groups")
    shot_seconds = payload.get("shot_seconds")
    issues: list[str] = []
    stats: dict = {"group_count": len(groups)}

    # 1. 组数
    if expected is not None and len(groups) != int(expected):
        issues.append(f"组数不符：实际 {len(groups)} 组，算定应为 {int(expected)} 组")

    # 2/3/5. 逐组字段与时长
    gids: list[str] = []
    char_names: list[str] = []
    item_names: list[str] = []
    loc_names: list[str] = []
    for idx, g in enumerate(groups):
        label = g.get("gid") or f"第{idx + 1}组"
        gids.append(str(g.get("gid") or ""))
        for field_name in ("gid", "duration", "location", "characters", "items",
                           "start_state", "key_action", "end_state", "shots"):
            if g.get(field_name) in (None, "", [], {}):
                issues.append(f"{label} 缺字段或为空: {field_name}")
        if shot_seconds is not None and g.get("duration") not in (None, ""):
            if float(g["duration"]) != float(shot_seconds):
                issues.append(f"{label} 时长 {g['duration']} ≠ 单镜秒数 {shot_seconds}")
        shots = g.get("shots") or []
        if shots and g.get("duration"):
            total = sum(float(s.get("seconds") or 0) for s in shots)
            if abs(total - float(g["duration"])) > 0.01:
                issues.append(f"{label} 组内 shots 秒数之和 {total} ≠ 组时长 {g['duration']}")
            for si, s in enumerate(shots):
                for f in ("framing", "camera", "content", "seconds"):
                    if s.get(f) in (None, ""):
                        issues.append(f"{label} Shot{si + 1} 缺字段: {f}")
        if g.get("location"):
            loc_names.append(str(g["location"]))
        char_names += [str(x) for x in (g.get("characters") or [])]
        item_names += [str(x) for x in (g.get("items") or [])]
    dup = [x for x in set(gids) if x and gids.count(x) > 1]
    if dup:
        issues.append(f"gid 重复: {dup}")
    for gid in gids:
        if gid and not re.match(r"^S\d+-\d+$", gid):
            issues.append(f"gid 格式不规范: {gid}（应形如 S15-001）")

    # 4. 候选名一致性（Step 4 在注册表之前，用「全片写法唯一」口径）
    if len(set(loc_names)) > 1:
        issues.append(f"场景名全片出现 {len(set(loc_names))} 种写法: {sorted(set(loc_names))}")
    for variant in _substring_variants(char_names):
        issues.append("角色名不一致：" + variant)
    for variant in _substring_variants(item_names):
        issues.append("物品名不一致：" + variant)
    stats["unique_names"] = {
        "characters": sorted(set(char_names)),
        "items": sorted(set(item_names)),
        "locations": sorted(set(loc_names)),
    }

    ok = not issues
    summary = ("分镜校验通过" if ok else
               f"分镜校验未通过（{len(issues)} 项）：" + "；".join(issues))
    return {"ok": ok, "issues": issues, "stats": stats, "summary": summary}
