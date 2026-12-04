"""Agent 模块（通用可复用）：定义 / 注册表 / 运行器 / 协作机制。

这是框架的公共模块之一，业务层只通过下面的「公共 API」使用它，
不要依赖带下划线前缀的内部实现。

公共 API
--------
- ``AgentDef``            Agent 定义（dataclass）。字段全表见 README「Agent 模块」一节。
- ``AgentConfigError``    定义校验失败异常，消息是字段级错误清单（agents[i].字段: 问题）。
- ``validate_agent_dict`` 对一条原始 dict 定义做 schema 校验，返回错误字符串列表（不抛错）。
- ``AgentRegistry``       注册表：add（重复拦截）/ remove / get / list / ids /
                          validate（完整度检查，供 doctor 标注）/
                          from_config（整表校验后加载）。
- ``AgentRunner``         统一执行入口：run_step（组装上下文→调 API→调 skills→记轨迹）。
- ``run_sequence``        协作形态一「顺序交接」：多个 Agent 按契约依次交接产出。
- ``run_with_review``     协作形态二「主从复核」：一个执行、一个按给定标准出结构化意见。

设计约定
--------
- 定义只来自配置（config/agents.yaml）或代码构造，模块本身不含任何具体业务 Agent。
- system prompt 两种来源：``system_prompt`` 内联，或 ``system_prompt_file`` 从文件加载
  （长提示词用文件，相对路径以应用根目录为基准）；两者都给时文件优先。
- 生成参数：``temperature`` / ``max_tokens`` 是常用位，``params`` 是透传 dict，
  运行时合并后交给 API 客户端放进请求体（不得覆盖 model/messages/stream）。
- 运行轨迹：runner 每次执行（成功或失败）都会生成一条轨迹记录；传了 trace_dir 时
  落盘到 ``<项目>/runs/``（每条一个 json + runs.jsonl 追加一行），供事后复盘。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .api_client import OpenAICompatibleClient
from .skills import SkillRegistry

APP_ROOT = Path(__file__).resolve().parent.parent

_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_KNOWN_FIELDS = {
    "id", "name", "role", "system_prompt", "system_prompt_file", "profile",
    "model", "temperature", "max_tokens", "params", "skills",
    "input_contract", "output_contract", "enabled",
}
_STR_FIELDS = ("name", "role", "system_prompt", "system_prompt_file", "profile",
               "model", "input_contract", "output_contract")
_LIST_FIELDS = ("skills",)


class AgentConfigError(ValueError):
    """Agent 定义校验失败。消息含全部字段级错误，一行一条。"""


# ================= 定义层 =================

def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate_agent_dict(d: Any, label: str = "agent",
                        known_profiles: set[str] | None = None,
                        known_skills: set[str] | None = None) -> list[str]:
    """校验一条原始 Agent 定义，返回字段级错误列表（空 = 通过）。

    label 用于错误定位，如 ``agents[2]``；错误形如 ``agents[2].temperature: ...``。
    known_profiles / known_skills 给定时才校验引用存在性（不给则只查结构）。
    """
    errs: list[str] = []

    def err(fname: str, msg: str) -> None:
        errs.append(f"{label}.{fname}: {msg}")

    if not isinstance(d, dict):
        return [f"{label}: 定义必须是对象（YAML 映射），收到 {type(d).__name__}"]
    for key in d:
        if key not in _KNOWN_FIELDS:
            err(str(key), f"未知字段（已知字段：{', '.join(sorted(_KNOWN_FIELDS))}）")
    aid = d.get("id")
    if aid is None or (isinstance(aid, str) and not aid.strip()):
        err("id", "必填且不能为空")
    elif not isinstance(aid, str):
        err("id", f"必须是字符串，收到 {type(aid).__name__}")
    elif not _ID_RE.match(aid):
        err("id", f"格式不合法: {aid!r}（字母开头，只允许字母/数字/下划线/连字符）")
    for fname in _STR_FIELDS:
        if fname in d and d[fname] is not None and not isinstance(d[fname], str):
            err(fname, f"必须是字符串，收到 {type(d[fname]).__name__}")
    if known_profiles is not None:
        prof = d.get("profile", "default")
        if isinstance(prof, str) and prof not in known_profiles:
            err("profile", f"绑定的 API 配置档不存在: {prof!r}"
                           f"（已有：{', '.join(sorted(known_profiles))}）")
    if "temperature" in d and d["temperature"] is not None:
        t = d["temperature"]
        if not _is_number(t):
            err("temperature", f"必须是数字，收到 {t!r}")
        elif not 0 <= float(t) <= 2:
            err("temperature", f"必须在 0~2 之间，收到 {t}")
    if "max_tokens" in d and d["max_tokens"] is not None:
        mt = d["max_tokens"]
        if not isinstance(mt, int) or isinstance(mt, bool) or mt <= 0:
            err("max_tokens", f"必须是正整数，收到 {mt!r}")
    if "params" in d and d["params"] is not None and not isinstance(d["params"], dict):
        err("params", f"必须是对象（生成参数透传），收到 {type(d['params']).__name__}")
    if "enabled" in d and not isinstance(d["enabled"], bool):
        err("enabled", f"必须是布尔值 true/false，收到 {d['enabled']!r}")
    for fname in _LIST_FIELDS:
        if fname in d and d[fname] is not None:
            v = d[fname]
            if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
                err(fname, "必须是字符串列表")
    if known_skills is not None and isinstance(d.get("skills"), list):
        for s in d["skills"]:
            if isinstance(s, str) and s not in known_skills:
                err("skills", f"引用的 skill 未注册: {s!r}")
    return errs


@dataclass
class AgentDef:
    """一个 Agent 的完整定义。全部字段都可从 agents.yaml 一条记录映射过来。"""
    id: str
    name: str
    role: str = ""                    # 角色说明（也是 system prompt 的兜底）
    system_prompt: str = ""           # 内联系统提示词
    system_prompt_file: str = ""      # 系统提示词文件（长提示词）；相对路径以应用根为基准
    profile: str = "default"          # 绑定的 API 配置档名
    model: str = ""                   # 模型名；空 = 用 profile 的 default_model
    temperature: float | None = None  # 生成参数；None = 不下发，用厂商默认
    max_tokens: int | None = None
    params: dict[str, Any] = field(default_factory=dict)  # 其它生成参数透传
    skills: list[str] = field(default_factory=list)       # 可用 skills 名
    # 注意：Agent 不声明自己负责哪些步骤——「哪一步派哪个 Agent」是工作流
    # 包单方面的绑定（见 core/workflows.py），Agent 对工作流零认知。
    input_contract: str = ""          # 输入契约：它吃什么（协作交接时写给上游看）
    output_contract: str = ""         # 输出契约：它吐什么
    enabled: bool = True              # 启用开关；禁用后注册表保留、运行器拒绝执行

    def resolved_system_prompt(self) -> str:
        """生效的 system prompt：文件优先，其次内联，最后兜底用 role。"""
        if self.system_prompt_file:
            path = Path(self.system_prompt_file)
            if not path.is_absolute():
                path = APP_ROOT / path
            return path.read_text(encoding="utf-8").strip()
        return self.system_prompt or self.role

    def generation_params(self) -> dict[str, Any]:
        """组装要下发给 API 的生成参数（只含有值的项）。"""
        out: dict[str, Any] = {}
        if self.temperature is not None:
            out["temperature"] = self.temperature
        if self.max_tokens is not None:
            out["max_tokens"] = self.max_tokens
        for k, v in (self.params or {}).items():
            out.setdefault(k, v)
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any], label: str = "agent",
                  base_dir: Path | None = None) -> "AgentDef":
        """从原始 dict 构造定义；先做字段级校验，有错抛 AgentConfigError 汇总全部错误。"""
        errors = validate_agent_dict(d, label=label)
        if isinstance(d, dict) and d.get("system_prompt_file"):
            path = Path(str(d["system_prompt_file"]))
            if not path.is_absolute():
                path = (base_dir or APP_ROOT) / path
            if not path.exists():
                errors.append(f"{label}.system_prompt_file: 文件不存在: {path}")
        if errors:
            raise AgentConfigError("；".join(errors))
        return cls(
            id=d["id"], name=d.get("name") or d["id"], role=d.get("role", ""),
            system_prompt=d.get("system_prompt", ""),
            system_prompt_file=d.get("system_prompt_file", ""),
            profile=d.get("profile", "default"), model=d.get("model", "") or "",
            temperature=d.get("temperature"), max_tokens=d.get("max_tokens"),
            params=dict(d.get("params") or {}),
            skills=list(d.get("skills") or []),
            input_contract=d.get("input_contract", ""),
            output_contract=d.get("output_contract", ""),
            enabled=bool(d.get("enabled", True)),
        )


# ================= 注册表 =================

class AgentRegistry:
    """Agent 注册表：增删改查、完整度检查。重复 id 默认拦截。"""

    def __init__(self) -> None:
        self._agents: dict[str, AgentDef] = {}

    @classmethod
    def from_config(cls, agents_raw: list[dict[str, Any]],
                    base_dir: Path | None = None,
                    known_profiles: set[str] | None = None,
                    known_skills: set[str] | None = None) -> "AgentRegistry":
        """从配置原始列表加载：先逐条字段级校验，全部错误汇总后一次抛出。"""
        errors: list[str] = []
        for i, d in enumerate(agents_raw):
            errors.extend(validate_agent_dict(
                d, label=f"agents[{i}]",
                known_profiles=known_profiles, known_skills=known_skills))
        if errors:
            raise AgentConfigError("Agent 定义校验未通过：\n" + "\n".join(errors))
        reg = cls()
        for i, d in enumerate(agents_raw):
            reg.add(AgentDef.from_dict(d, label=f"agents[{i}]", base_dir=base_dir))
        return reg

    def add(self, agent: AgentDef, replace: bool = False) -> None:
        if agent.id in self._agents and not replace:
            raise ValueError(f"Agent id 重复: {agent.id}（如需覆盖请显式 replace=True）")
        self._agents[agent.id] = agent

    def update(self, agent: AgentDef) -> None:
        """更新已有 Agent 的定义；不存在时报错，避免拼写错误悄悄新增。"""
        if agent.id not in self._agents:
            raise KeyError(f"要更新的 Agent 不存在: {agent.id}")
        self._agents[agent.id] = agent

    def remove(self, agent_id: str) -> bool:
        return self._agents.pop(agent_id, None) is not None

    def get(self, agent_id: str) -> AgentDef | None:
        return self._agents.get(agent_id)

    def ids(self) -> list[str]:
        return list(self._agents.keys())

    def list(self, enabled_only: bool = False) -> list[AgentDef]:
        out = list(self._agents.values())
        return [a for a in out if a.enabled] if enabled_only else out

    def validate(self, known_profiles: set[str] | None = None,
                 known_skills: set[str] | None = None
                 ) -> dict[str, dict[str, list[str]]]:
        """完整度检查（不抛错），返回 {agent_id: {"errors": [...], "notes": [...]}}。

        errors 是会影响运行的问题（profile 不存在、skill 未注册、没有任何提示词来源）；
        notes 是提示（model 为空将用 profile 默认、已禁用等）。供 doctor 标注使用。
        """
        report: dict[str, dict[str, list[str]]] = {}
        for a in self._agents.values():
            errors: list[str] = []
            notes: list[str] = []
            if known_profiles is not None and a.profile not in known_profiles:
                errors.append(f"绑定的 API 配置档不存在: {a.profile}")
            if known_skills is not None:
                for s in a.skills:
                    if s not in known_skills:
                        errors.append(f"引用的 skill 未注册: {s}")
            if not a.system_prompt_file and not a.system_prompt and not a.role:
                errors.append("无任何提示词来源（system_prompt / system_prompt_file / role 全空）")
            if a.system_prompt_file:
                path = Path(a.system_prompt_file)
                if not path.is_absolute():
                    path = APP_ROOT / path
                if not path.exists():
                    errors.append(f"system_prompt_file 不存在: {a.system_prompt_file}")
            if not a.model:
                notes.append("model 未指定，运行时用 profile 的默认模型")
            if not a.enabled:
                notes.append("已禁用（enabled=false），运行器会拒绝执行")
            report[a.id] = {"errors": errors, "notes": notes}
        return report


# ================= 运行层 =================

def _summarize(text: str, limit: int = 200) -> dict[str, Any]:
    return {"chars": len(text), "head": text[:limit]}


class AgentRunner:
    """统一执行入口：给一个 Agent + 一步活儿，返回文本产物与执行记录。

    组装顺序固定：system prompt（文件/内联/role）→ 上下文注入块 → 步骤提示词。
    上下文注入是声明式的：调用方用 context={标题: 内容} 声明要注入什么
    （如连续性锁定书、资产注册表摘要），运行器只负责按统一格式拼装，不猜内容。

    skills 调用规则（既有口径，保持不变）：步骤指定 ∩ Agent 可用 ∩ 注册表已启用。
    每次执行都生成轨迹（见模块 docstring）；trace_dir 传入时落盘到该目录。
    """

    def __init__(self, agents: AgentRegistry,
                 clients: dict[str, OpenAICompatibleClient],
                 skills: SkillRegistry | None = None):
        self.agents = agents
        self.clients = clients
        self.skills = skills
        self.traces: list[dict[str, Any]] = []
        self._seq = 0

    # ---------- 轨迹 ----------
    def _record_trace(self, trace: dict[str, Any],
                      trace_dir: Path | None) -> dict[str, Any]:
        self.traces.append(trace)
        if trace_dir is not None:
            trace_dir = Path(trace_dir)
            trace_dir.mkdir(parents=True, exist_ok=True)
            fname = f"run_{trace['run_id']}.json"
            (trace_dir / fname).write_text(
                json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
            with (trace_dir / "runs.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(trace, ensure_ascii=False) + "\n")
            trace["trace_file"] = fname
        return trace

    # ---------- 主入口 ----------
    def run_step(self, agent_id: str, step_id: str, prompt: str,
                 skill_names: list[str] | None = None,
                 context: dict[str, str] | None = None,
                 trace_dir: Path | None = None) -> dict[str, Any]:
        agent = self.agents.get(agent_id)
        if agent is None:
            raise KeyError(f"未注册的 Agent: {agent_id}")
        if not agent.enabled:
            raise ValueError(f"Agent 已禁用（enabled=false）: {agent_id}")
        client = self.clients.get(agent.profile)
        if client is None:
            raise KeyError(f"Agent {agent_id} 绑定的 API 配置档不存在: {agent.profile}")

        self._seq += 1
        run_id = f"{time.strftime('%Y%m%d%H%M%S')}_{self._seq:03d}_{agent.id}_{step_id}"
        trace: dict[str, Any] = {
            "run_id": run_id, "agent_id": agent.id, "agent_name": agent.name,
            "step_id": step_id, "profile": agent.profile,
            "model": agent.model or client.profile.default_model,
            "generation_params": agent.generation_params(),
            "context_keys": list((context or {}).keys()),
            "input_summary": _summarize(prompt),
            "started_at": int(time.time()), "status": "running",
        }
        t0 = time.perf_counter()
        try:
            user_parts: list[str] = []
            for title, body in (context or {}).items():
                user_parts.append(f"【上下文：{title}】\n{body}")
            user_parts.append(prompt)
            messages = [
                {"role": "system", "content": agent.resolved_system_prompt()},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ]
            text = client.chat_text(messages, model=agent.model or None, stream=True,
                                    params=agent.generation_params() or None)

            # skills：步骤指定 ∩ Agent 可用，且已在注册表启用，才真正调用
            wanted = skill_names if skill_names is not None else list(agent.skills)
            skill_results: list[dict[str, Any]] = []
            if self.skills is not None:
                for name in wanted:
                    if agent.skills and name not in agent.skills:
                        continue
                    skill = self.skills.get(name)
                    if skill is None or not skill.enabled:
                        continue
                    res = self.skills.call(name, {"step_id": step_id, "text": text})
                    skill_results.append(res)
                    if res.get("ok") and isinstance(res.get("result"), dict):
                        summary = res["result"].get("summary")
                        if summary:
                            text += f"\n\n[skill:{name}] {summary}"
            trace.update({
                "status": "ok",
                "output_summary": _summarize(text),
                "skills_used": [r["skill"] for r in skill_results if r.get("ok")],
            })
            result = {
                "agent_id": agent.id, "agent_name": agent.name, "step_id": step_id,
                "text": text,
                "skills_used": trace["skills_used"],
                "skill_results": skill_results,
                "run_id": run_id, "profile": agent.profile,
                "model": trace["model"],
            }
        except Exception as e:
            trace.update({"status": "failed", "error": str(e)})
            raise
        finally:
            trace["duration_ms"] = int((time.perf_counter() - t0) * 1000)
            trace["finished_at"] = int(time.time())
            self._record_trace(trace, trace_dir)
        return result


# ================= 协作层（只做机制，不含具体 Agent） =================

def run_sequence(runner: AgentRunner,
                 chain: list[dict[str, Any]],
                 initial_input: str,
                 trace_dir: Path | None = None) -> dict[str, Any]:
    """顺序交接：一串 Agent 依次干活，上一个的输出按契约交给下一个。

    chain 每项：{"agent_id": ..., "step_id": ..., "instruction": 可选的本棒指令}
    交接格式固定（机制约定）：下一棒的提示词 = 本棒指令 +「【上游交付】」块，
    块内写明上游 Agent、其 output_contract 与产出全文。第一棒直接用 initial_input
    （有 instruction 时拼在前面）。返回 {"steps": [每棒 run_step 结果], "final_text": 末棒产出}。
    """
    if not chain:
        raise ValueError("chain 不能为空")
    results: list[dict[str, Any]] = []
    prev_text = ""
    prev_agent: AgentDef | None = None
    for i, item in enumerate(chain):
        agent = runner.agents.get(item["agent_id"])
        if agent is None:
            raise KeyError(f"未注册的 Agent: {item['agent_id']}")
        instruction = item.get("instruction", "")
        if i == 0:
            prompt = f"{instruction}\n\n{initial_input}" if instruction else initial_input
        else:
            assert prev_agent is not None
            handover = (
                f"【上游交付】来自 Agent「{prev_agent.name}」（{prev_agent.id}）\n"
                f"上游输出契约：{prev_agent.output_contract or '（未声明）'}\n"
                f"---\n{prev_text}\n---\n"
                f"请按你的职责继续处理，你的输出契约：{agent.output_contract or '（未声明）'}")
            prompt = f"{instruction}\n\n{handover}" if instruction else handover
        res = runner.run_step(agent_id=item["agent_id"],
                              step_id=item.get("step_id", f"seq_{i + 1}"),
                              prompt=prompt,
                              skill_names=item.get("skills"),
                              trace_dir=trace_dir)
        results.append(res)
        prev_text = res["text"]
        prev_agent = agent
    return {"steps": results, "final_text": prev_text}


_REVIEW_MARK = "【复核任务】"


def _parse_review(text: str) -> dict[str, Any]:
    """从复核 Agent 的文本里提取结构化意见 JSON；提取不到则 verdict=unknown 并保留原文。"""
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, dict):
                verdict = str(data.get("verdict", "unknown")).lower()
                if verdict not in ("pass", "needs_fix"):
                    verdict = "unknown"
                issues = data.get("issues") or []
                return {"verdict": verdict,
                        "issues": issues if isinstance(issues, list) else [str(issues)],
                        "summary": str(data.get("summary", "")),
                        "raw": text}
        except Exception:
            pass
    return {"verdict": "unknown", "issues": [], "summary": "", "raw": text}


def run_with_review(runner: AgentRunner,
                    executor_id: str, reviewer_id: str,
                    task_prompt: str, criteria: str,
                    step_id: str = "review",
                    trace_dir: Path | None = None) -> dict[str, Any]:
    """主从复核：执行 Agent 先产出，复核 Agent 按给定标准出结构化意见。

    复核意见的约定格式（JSON）：{"verdict": "pass" | "needs_fix",
    "issues": ["问题1", ...], "summary": "一句话结论"}；解析不了时 verdict=unknown、
    原文保留在 review.raw，交调用方处理。机制骨架只跑一轮复核——「按意见修正后
    再复核」的循环轮数由调用方（管线/业务层）决定，本函数不替它做主。
    返回 {"output": 执行产出文本, "execution": run_step 结果, "review": 结构化意见,
          "review_run": 复核的 run_step 结果}。
    """
    execution = runner.run_step(agent_id=executor_id, step_id=step_id,
                                prompt=task_prompt, trace_dir=trace_dir)
    reviewer = runner.agents.get(reviewer_id)
    review_prompt = (
        f"{_REVIEW_MARK}请按下面的复核标准，复核一份产出。\n\n"
        f"【原始任务】\n{task_prompt}\n\n"
        f"【待复核产出】（来自 Agent「{execution['agent_name']}」）\n{execution['text']}\n\n"
        f"【复核标准】\n{criteria}\n\n"
        "只输出一个 JSON 对象，不要输出其它文字，格式："
        '{"verdict": "pass 或 needs_fix", "issues": ["发现的问题，没有则空数组"], '
        '"summary": "一句话结论"}')
    review_run = runner.run_step(
        agent_id=reviewer_id, step_id=f"{step_id}_review",
        prompt=review_prompt,
        context={"复核方输出契约": reviewer.output_contract} if reviewer
        and reviewer.output_contract else None,
        trace_dir=trace_dir)
    return {"output": execution["text"], "execution": execution,
            "review": _parse_review(review_run["text"]), "review_run": review_run}
