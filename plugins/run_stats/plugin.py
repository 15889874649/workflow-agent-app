"""示例插件：统计管线事件次数，管线结束时把统计写到项目目录 plugin_run_stats.json。

证明插件机制：被 PluginManager 加载、按钩子分发、能拿到 context（含 project_dir）。
"""
from __future__ import annotations

import json
from pathlib import Path

_counts: dict[str, int] = {}


def _bump(event: str):
    def handler(ctx):
        _counts[event] = _counts.get(event, 0) + 1
        if event == "on_pipeline_end":
            project_dir = ctx.get("project_dir")
            if project_dir:
                out = Path(project_dir) / "plugin_run_stats.json"
                out.write_text(json.dumps(
                    {"plugin": "run_stats", "events": dict(_counts)},
                    ensure_ascii=False, indent=2), encoding="utf-8")
    return handler


def register() -> dict:
    return {
        "on_pipeline_start": _bump("on_pipeline_start"),
        "on_step_start": _bump("on_step_start"),
        "on_step_end": _bump("on_step_end"),
        "on_pipeline_end": _bump("on_pipeline_end"),
    }
