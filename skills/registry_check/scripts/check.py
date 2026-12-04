"""注册表校验闸（Step 5 后）：注册表结构 + 出场名单与分镜 selected 双向一致。

payload: {"registry": {...}, "groups": [...]}
依赖 core/store.py 的 validate_registry / derive_panels_from_groups（同一口径，不另起一套）。
"""
from __future__ import annotations

import sys
from pathlib import Path

# skill 脚本独立加载，需要把应用根目录加进 sys.path 才能 import core
_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.store import derive_panels_from_groups, validate_registry  # noqa: E402


def run(payload: dict) -> dict:
    payload = payload or {}
    registry = payload.get("registry") or {}
    groups = payload.get("groups") or []
    issues: list[str] = []
    warnings: list[str] = []

    # 1. 结构校验（store 口径）
    for item in validate_registry(registry):
        if item["level"] == "error":
            issues.append(item["message"])
        else:
            warnings.append(item["message"])

    assets = registry.get("assets") or []
    by_name = {a.get("name"): a for a in assets if isinstance(a, dict)}

    # 2. 分镜候选名必须全部能在注册表里找到
    derived = derive_panels_from_groups(groups)
    for name in derived:
        if name not in by_name:
            issues.append(f"分镜中出现的资产名「{name}」不在注册表里（未定稿或名字漂移）")

    # 3. 出场名单双向一致：注册表 panels == 按分镜反查的出场集合
    for a in assets:
        name = a.get("name")
        reg_panels = sorted(a.get("panels") or [])
        real_panels = sorted(derived.get(name, []))
        if reg_panels != real_panels:
            issues.append(
                f"资产「{name}」出场名单不一致：注册表登记 {reg_panels}，"
                f"按分镜 selected 反查应为 {real_panels}")

    ok = not issues
    summary = ("注册表校验通过" if ok else
               f"注册表校验未通过（{len(issues)} 项）：" + "；".join(issues))
    if warnings:
        summary += "｜提示：" + "；".join(warnings)
    return {"ok": ok, "issues": issues, "warnings": warnings,
            "stats": {"asset_count": len(assets)}, "summary": summary}
