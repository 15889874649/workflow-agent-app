#!/usr/bin/env python3
"""首跑审核闸运行器：对项目当前产物真跑各道校验闸，结果落盘留痕。

用法：
    python3 business/check.py <项目目录> <轮次标签>
例：
    python3 business/check.py "projects/把星星放回去" step4_v1

会按项目现状自动跑适用的闸：
  - artifacts/step4_storyboard.json 存在 → storyboard_check + progression_check
  - asset_registry.json 存在且有分镜 → registry_check
  - artifacts/step8_sample_prompt.json 存在 → prompt_check（装配文本+六节+selected）
结果写到 <项目目录>/audit/gate_results/<轮次标签>.json，并打印摘要。
退出码：全部适用闸通过为 0，否则 1（审核者据此决定是否改约束重跑）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.skills import SkillRegistry  # noqa: E402
from core.store import ProjectStore    # noqa: E402


def main() -> int:
    project_dir = Path(sys.argv[1])
    tag = sys.argv[2] if len(sys.argv) > 2 else "run"
    store = ProjectStore(project_dir)
    state = store.load_state()
    params = state.get("params") or store.read_json("params.json") or {}
    skills = SkillRegistry.load(ROOT / "skills")
    if skills.load_errors:
        print("skill 加载错误:", skills.load_errors)

    results: dict = {"tag": tag, "gates": {}}
    all_ok = True

    groups = None
    sb_path = store.artifacts_dir / "step4_storyboard.json"
    if sb_path.exists():
        groups = json.loads(sb_path.read_text(encoding="utf-8")).get("groups") or []
        payload = {"groups": groups,
                   "expected_groups": params.get("expected_groups"),
                   "shot_seconds": params.get("shot_seconds")}
        for gate in ("storyboard_check", "progression_check"):
            res = skills.call(gate, payload)
            r = res.get("result") or {}
            results["gates"][gate] = r
            all_ok = all_ok and bool(r.get("ok"))

    registry = store.load_registry()
    if registry is not None and groups is not None:
        res = skills.call("registry_check",
                          {"registry": registry, "groups": groups})
        r = res.get("result") or {}
        results["gates"]["registry_check"] = r
        all_ok = all_ok and bool(r.get("ok"))

    sample_path = store.artifacts_dir / "step8_sample_prompt.json"
    if sample_path.exists():
        sample = json.loads(sample_path.read_text(encoding="utf-8"))
        res = skills.call("prompt_check", {
            "text": sample.get("text", ""),
            "sections": sample.get("sections") or {},
            "selected": sample.get("selected") or [],
        })
        r = res.get("result") or {}
        results["gates"]["prompt_check"] = r
        all_ok = all_ok and bool(r.get("ok"))

    out_dir = project_dir / "audit" / "gate_results"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{tag}.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for gate, r in results["gates"].items():
        print(f"[{gate}] ok={r.get('ok')} :: {r.get('summary', '')}")
        if r.get("stats"):
            print(f"    stats={json.dumps(r['stats'], ensure_ascii=False)}")
    print(f"ALL_OK={all_ok}（结果已写入 audit/gate_results/{tag}.json）")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
