"""推进性校验闸（Step 4 后）：每组必须把故事往前推一步。

payload: {"groups": [...], "max_share": 0.6}
groups 每组含 gid、start_state{资产名: 状态文本}、end_state{...}、shots[{framing, camera, ...}]。

规则：
  衔接——相邻两组：后组 start_state 与前组 end_state 按资产逐条逐字比对；
  差异——组内 start→end 至少一个资产状态变化；相邻两组 end_state 不许全等；
  分布——全部 shots 的景别、机位占比统计，单一取值占比 > max_share 不过闸。
"""
from __future__ import annotations

from collections import Counter


def _state_diff(a: dict, b: dict) -> list[str]:
    """返回 a 与 b 之间不一致的资产名列表（缺登也算不一致）。"""
    diff = []
    for key in sorted(set(a) | set(b)):
        if a.get(key) != b.get(key):
            diff.append(key)
    return diff


def run(payload: dict) -> dict:
    payload = payload or {}
    groups = payload.get("groups") or []
    max_share = float(payload.get("max_share", 0.6))
    issues: list[str] = []

    # 衔接 + 差异
    for idx, g in enumerate(groups):
        label = g.get("gid") or f"第{idx + 1}组"
        start = g.get("start_state") or {}
        end = g.get("end_state") or {}
        if not _state_diff(start, end):
            issues.append(f"{label} 组内起始→结束状态毫无变化（关键动作没有推动故事）")
        if idx + 1 < len(groups):
            nxt = groups[idx + 1]
            nlabel = nxt.get("gid") or f"第{idx + 2}组"
            nstart = nxt.get("start_state") or {}
            bad = _state_diff(end, nstart)
            if bad:
                issues.append(
                    f"状态衔接断裂：{label} 的结束状态与 {nlabel} 的起始状态"
                    f"在 {bad} 上不一致（起始状态必须逐字承接上一组结束状态）")
            if not _state_diff(end, nxt.get("end_state") or {}):
                issues.append(
                    f"{label} 与 {nlabel} 的结束状态完全相同（重复建组，没有推进）")

    # 分布
    framings: Counter = Counter()
    cameras: Counter = Counter()
    total = 0
    for g in groups:
        for s in g.get("shots") or []:
            total += 1
            if s.get("framing"):
                framings[str(s["framing"])] += 1
            if s.get("camera"):
                cameras[str(s["camera"])] += 1

    def _share(counter: Counter) -> dict:
        return {k: {"count": v, "share": round(v / total, 4) if total else 0}
                for k, v in counter.most_common()}

    stats = {"shots_total": total,
             "framing_distribution": _share(framings),
             "camera_distribution": _share(cameras),
             "max_share_limit": max_share}
    if total:
        for name, counter in (("景别", framings), ("机位", cameras)):
            for value, cnt in counter.items():
                if cnt / total > max_share:
                    issues.append(
                        f"{name}分布过于单一：「{value}」占 {cnt}/{total}"
                        f"（{cnt / total:.0%} > 上限 {max_share:.0%}）")

    ok = not issues
    summary = ("推进性校验通过" if ok else
               f"推进性校验未通过（{len(issues)} 项）：" + "；".join(issues))
    return {"ok": ok, "issues": issues, "stats": stats, "summary": summary}
