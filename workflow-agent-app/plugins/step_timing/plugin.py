"""示例插件 2：步骤耗时统计。

证明插件扩展口是活的：本插件完全通过 plugins/ 放文件夹的方式新增，
没有改动 core/plugins.py 或任何 core 代码——PluginManager.load 扫描到即生效。

行为：记录每步 on_step_start/on_step_end 的时间戳，管线结束时把
{step_id: {started_at, finished_at, seconds}} 写到项目目录 step_timing.json。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

_started: dict[str, float] = {}
_records: dict[str, dict] = {}


def _on_step_start(ctx):
    step = ctx.get("step") or {}
    if step.get("id"):
        _started[step["id"]] = time.time()


def _on_step_end(ctx):
    step = ctx.get("step") or {}
    sid = step.get("id")
    if sid and sid in _started:
        start = _started.pop(sid)
        end = time.time()
        _records[sid] = {"started_at": int(start), "finished_at": int(end),
                         "seconds": round(end - start, 3)}


def _on_pipeline_end(ctx):
    project_dir = ctx.get("project_dir")
    if project_dir and _records:
        out = Path(project_dir) / "step_timing.json"
        out.write_text(json.dumps({"plugin": "step_timing", "steps": dict(_records)},
                                  ensure_ascii=False, indent=2), encoding="utf-8")


def register() -> dict:
    return {
        "on_step_start": _on_step_start,
        "on_step_end": _on_step_end,
        "on_pipeline_end": _on_pipeline_end,
    }
