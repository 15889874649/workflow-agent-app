"""管线运行器（骨架）：按管线定义（来自工作流包清单）的顺序执行步骤，每步绑定一个 Agent。

- 每步开始/结束、管线开始/结束都会向 PluginManager 分发钩子。
- 每步产物与状态实时落盘到项目目录（ProjectStore），中断后可续跑：
  resume=True 时跳过 state 中已 done 的步骤。
- 这里只做编排，不含任何业务逻辑；业务提示词由调用方按 step_id 传入。
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

from . import review_gate
from .agent import AgentRunner
from .plugins import PluginManager
from .store import ProjectStore


# ================= 时长算术（约束层第 5 件之一：数字由代码定） =================

def calc_group_count(total_seconds: float, shot_seconds: float) -> int:
    """组数 = 总时长 ÷ 单镜秒数，向上取整。数字由代码算死，不许模型随口拆组。

    例：30 秒总时长、单镜 15 秒 → 2 组；31 秒 → 3 组（最后一组仍按单镜秒数生成，
    实际成片时长以字字动画侧设置为准，这里只锁组数）。
    """
    if total_seconds <= 0 or shot_seconds <= 0:
        raise ValueError("total_seconds 与 shot_seconds 必须为正数")
    return int(math.ceil(total_seconds / shot_seconds))


def write_project_params(store: ProjectStore, params: dict[str, Any]) -> dict[str, Any]:
    """把项目参数与算定的组数写入 state.json（键 params），并单独落 params.json。

    params 至少含 total_seconds / shot_seconds；写入后 state["params"] 会多出
    expected_groups 字段，Step 4 校验闸按它判组数，多一组少一组都不过闸。
    """
    total = float(params["total_seconds"])
    shot = float(params["shot_seconds"])
    merged = dict(params)
    merged["expected_groups"] = calc_group_count(total, shot)
    store.write_json("params.json", merged)
    state = store.load_state()
    state["params"] = merged
    store.save_state(state)
    return merged


class PipelineRunner:
    def __init__(self, pipeline_def: dict[str, Any], runner: AgentRunner,
                 plugins: PluginManager | None = None,
                 state_filename: str = "state.json"):
        self.pipeline_def = pipeline_def
        self.steps: list[dict[str, Any]] = list(pipeline_def.get("steps") or [])
        # 审片关口（工作流包清单的 gates 段，可为空——无 gates 时行为与从前一致）
        self.gates: list[dict[str, Any]] = review_gate.load_gates(pipeline_def)  # 工作流包声明的审片关口，可为空
        self.runner = runner
        self.plugins = plugins
        self.state_filename = state_filename

    def _dispatch(self, event: str, store: ProjectStore, **extra: Any) -> None:
        if self.plugins is None:
            return
        ctx = {"event": event, "project_dir": str(store.project_dir),
               "store": store, **extra}
        self.plugins.dispatch(event, ctx)

    def run(self, project_dir: Path, prompts: dict[str, str] | None = None,
            resume: bool = True,
            only_steps: list[str] | None = None) -> dict[str, Any]:
        prompts = prompts or {}
        store = ProjectStore(Path(project_dir), self.state_filename)
        state = store.load_state() if resume else {}
        state.setdefault("pipeline_id", self.pipeline_def.get("id", ""))
        state.setdefault("steps", {})

        self._dispatch("on_pipeline_start", store, state=state)
        for step in self.steps:
            step_id = step["id"]
            if only_steps and step_id not in only_steps:
                continue
            prev = state["steps"].get(step_id) or {}
            if resume and prev.get("status") == "done":
                continue
            self._dispatch("on_step_start", store, step=step, state=state)
            entry: dict[str, Any] = {
                "name": step.get("name", step_id), "agent": step.get("agent"),
                "status": "running", "started_at": int(time.time()),
            }
            state["steps"][step_id] = entry
            store.save_state(state)
            # 审片关口硬拦截：本步被某道未过的关口 blocks 时拒绝运行（如
            # 付费步被总关拦下），拦截事件已由 check_step_allowed
            # 留痕到 state/audit，这里只标状态并向上抛。
            try:
                review_gate.check_step_allowed(store, self.gates, step_id)
            except review_gate.GateBlockedError as e:
                entry.update({"status": "blocked", "error": str(e),
                              "finished_at": int(time.time())})
                store.save_state(state)
                self._dispatch("on_step_end", store, step=step, state=state)
                self._dispatch("on_pipeline_end", store, state=state)
                raise
            try:
                prompt = prompts.get(step_id) or (
                    f"请执行步骤「{step.get('name', step_id)}」"
                    f"（管线：{self.pipeline_def.get('name', '')}）。"
                    "这是框架占位提示词，业务阶段替换为真实模板。")
                result = self.runner.run_step(
                    agent_id=step["agent"], step_id=step_id, prompt=prompt,
                    skill_names=list(step.get("skills") or []) or None,
                    trace_dir=store.runs_dir)
                artifact = store.write_artifact(step_id, result["text"])
                entry.update({
                    "status": "done", "artifact": str(artifact),
                    "skills_used": result.get("skills_used", []),
                    "finished_at": int(time.time()),
                })
            except Exception as e:
                entry.update({"status": "failed", "error": str(e),
                              "finished_at": int(time.time())})
                store.save_state(state)
                self._dispatch("on_step_end", store, step=step, state=state)
                self._dispatch("on_pipeline_end", store, state=state)
                raise
            store.save_state(state)
            self._dispatch("on_step_end", store, step=step, state=state)
            # 步后审片关：挂在本步之后的关口逐道执行（走主从复核通道）。
            # verdict 不是 pass 就停在关口——状态已由 run_gate 写成
            # awaiting_fix / pending_user，不许带病进入下一步。
            stop_at_gate: str | None = None
            for gate in review_gate.gates_after(self.gates, step_id):
                record = review_gate.run_gate(
                    self.runner, store, gate,
                    submission_text=result["text"],
                    trace_dir=store.runs_dir)
                # run_gate 把 gates 段与落实项回写落盘到磁盘上的 state；
                # 无论过关与否都重新读回，避免本函数手里的旧 state 在
                # 后续步骤 save 时把审片状态覆盖掉（pass 路径同样需要）。
                state = store.load_state()
                state.setdefault("steps", {})
                if record["verdict"] != "pass":
                    stop_at_gate = str(gate["id"])
                    break
            if stop_at_gate:
                state = store.load_state()  # run_gate 已落盘 gates 段，重新读回避免覆盖
                state.setdefault("steps", {})
                state["finished"] = False
                state["stopped_at_gate"] = stop_at_gate
                store.save_state(state)
                self._dispatch("on_pipeline_end", store, state=state)
                return state
        state["finished"] = all(
            (state["steps"].get(s["id"]) or {}).get("status") == "done"
            for s in self.steps if not only_steps or s["id"] in only_steps)
        store.save_state(state)
        self._dispatch("on_pipeline_end", store, state=state)
        return state
