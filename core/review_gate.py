"""审片关口（引擎层通用机制）。

为什么有这个模块：审片绝不能等全部完成才审——某些步骤要花真钱（如生图），
审片不过就不许开跑。于是管线里可以在任意步骤之后设审片关，并让某道关
硬拦截后续的付费/关键步骤。本模块只提供机制：关口的执行、状态流转、
拦截与放行；「设哪些关、审什么、拦哪一步」全部由工作流包清单声明，
引擎对具体关口零认知。

关口定义在工作流包 workflow.yaml 的 `gates` 段（与 steps 并列），字段：
    id / name / after（在哪一步之后）/ reviewer（审片员 Agent id）/
    executor（被审步骤的执行方 Agent id）/ checklist（清单文件，包内路径，
    加载包时已解析为绝对路径）/ focus（本关审查重点）/
    blocks（可选：本关不过时硬拦截的步骤 id 列表）/
    block_message（可选：拦截时给用户的定制文案，支持
    {gate_name}/{gate_id}/{status}/{verdict} 占位；不给时用通用文案）

执行机制：走 core/agent.py 的主从复核 run_with_review——执行方原样提交
被审步骤的定稿产物，复核方（审片员 Agent）按清单出结构化意见
{verdict, issues[{item, reason, constraint_fix, patch}], summary}。
本模块负责：把意见落盘成审片记录（audit/reviews/<gate>_r<轮>.json/.md）、
把关口状态写进项目 state.json 的 gates 段、执行状态流转、给被拦截步骤
提供入口检查。

状态流转（state.gates[<gate_id>].status）：
    （未审）─审片→ passed（verdict=pass）
                  └→ awaiting_fix（verdict=needs_fix，等改约束/定向修正后复审）
    awaiting_fix ─复审→ passed / awaiting_fix（复审第 1 轮仍不过）
                      └→ pending_user（复审第 2 轮仍不过：待用户裁决，
                          不许自动放行；MAX_REVIEWS = 初审 1 + 复审 2 = 3）
    任一状态下用户显式 override（set_override，留痕）→ 被拦截步骤放行。
    另有「分级放行」（set_graded_release，用户 2026-12-04 裁决②）：某关的
    核心类问题清零后，剩余细节类问题按出品标准分级登记为下游落实项、
    移交下游关口正式核验，本关按口径正式放行（status→passed）——与
    override 的区别见 set_graded_release 的 docstring。

拦截：check_step_allowed(store, gates, step_id) 检查所有 blocks 含
step_id 的关口；未 passed 且无 override 时，先把拦截事件写入
state.gates_blocked_log 与 audit/audit_log.md，再抛 GateBlockedError。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .agent import AgentRunner, run_with_review
from .store import ProjectStore

APP_ROOT = Path(__file__).resolve().parent.parent

STATUS_PASSED = "passed"
STATUS_AWAITING_FIX = "awaiting_fix"
STATUS_PENDING_USER = "pending_user"
MAX_REVIEWS = 3  # 初审 1 次 + 复审最多 2 次；第 2 轮复审仍不过 → 待用户裁决


class GateBlockedError(RuntimeError):
    """审片关口未通过，被拦截步骤拒绝运行。消息即给用户看的明确原因。"""


# ================= 关口定义 =================

def load_gates(pipeline_def: dict[str, Any]) -> list[dict[str, Any]]:
    """从管线定义（工作流包清单转出的 pipeline_def）取关口列表。"""
    return list(pipeline_def.get("gates") or [])


def gates_after(gates: list[dict[str, Any]], step_id: str) -> list[dict[str, Any]]:
    return [g for g in gates if g.get("after") == step_id]


def gates_blocking(gates: list[dict[str, Any]], step_id: str) -> list[dict[str, Any]]:
    return [g for g in gates if step_id in (g.get("blocks") or [])]


def build_criteria(gate: dict[str, Any]) -> str:
    """组装给复核方的审查标准：本关 focus + 清单全文（清单是唯一标准口径）。"""
    parts: list[str] = []
    focus = str(gate.get("focus") or "").strip()
    if focus:
        parts.append(focus)
    checklist = str(gate.get("checklist") or "")
    if checklist:
        path = Path(checklist)
        if not path.is_absolute():
            path = APP_ROOT / path
        if path.exists():
            parts.append("【审片清单（全文，逐条判定以此为准）】\n"
                         + path.read_text(encoding="utf-8"))
    parts.append(
        "意见格式补充：issues 每条必须是对象，含 item（清单条目号）、"
        "reason（导演理由：为什么不合理、对成片的影响）、"
        "constraint_fix（约束修改建议：改哪个文件哪条、改成什么）、"
        "patch（定向修正点：原稿哪一处怎么改）；没有问题时 issues 为空数组。")
    return "\n\n".join(parts)


# ================= 落盘小工具 =================

def _audit(store: ProjectStore, text: str) -> None:
    log = store.project_dir / "audit" / "audit_log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(text.rstrip() + "\n")


def _render_record_md(record: dict[str, Any]) -> str:
    lines = [f"# 审片记录 · {record.get('gate_name') or record['gate_id']}"
             f"（第 {record['round']} 次审片）", "",
             f"- 关口：{record['gate_id']}（在 {record.get('after')} 之后）",
             f"- 结论：verdict={record['verdict']} → 状态 {record['status']}",
             f"- 总判断：{record.get('summary') or '（无）'}",
             f"- 执行方提交 run：{record.get('execution_run_id') or '—'}；"
             f"审片 run：{record.get('review_run_id') or '—'}", ""]
    issues = record.get("issues") or []
    if issues:
        lines.append(f"## 问题清单（{len(issues)} 条）")
        for i, it in enumerate(issues, 1):
            if isinstance(it, dict):
                lines += [f"\n### {i}. 清单条目 {it.get('item', '—')}",
                          f"- 导演理由：{it.get('reason', '')}",
                          f"- 约束修改建议：{it.get('constraint_fix', '')}",
                          f"- 定向修正点：{it.get('patch', '')}"]
            else:
                lines.append(f"\n### {i}. {it}")
    else:
        lines.append("## 问题清单\n\n（无，逐条勾验成立）")
    return "\n".join(lines) + "\n"


# ================= 下游落实项核验回写 =================

_DI_POSITIVE_MARKS = ("已落实", "核验通过", "确认落实", "落实到位",
                      "先行确认", "已核验")
_DI_NEGATIVE_MARKS = ("未过", "未落实", "尚未落实", "没有落实", "没交代",
                      "未交代", "未写清")


def _di_chunks(record: dict[str, Any]) -> list[str]:
    """把一轮审片记录拆成可检索的文本块：总判断一块、每条 issue 一块。"""
    chunks = [str(record.get("summary") or "")]
    for it in record.get("issues") or []:
        if isinstance(it, dict):
            chunks.append(" ".join(str(it.get(k) or "") for k in
                                   ("item", "reason", "constraint_fix",
                                    "patch")))
        else:
            chunks.append(str(it))
    return chunks


def apply_downstream_writeback(state: dict[str, Any], gate_id: str,
                               record: dict[str, Any]) -> list[dict[str, Any]]:
    """把一轮审片对「下游落实项」的核验结论回写 state.downstream_items。

    出品标准分级（用户 2026-12-04 定）：规划层关口记下的成像细节类问题
    记为下游落实项随产物传递，在 verify_at 列明的关口逐个核验。核验凭据
    就是审片记录本身——送审材料会附带落实项清单（含 id，见业务层
    downstream_note），审片员的核验结论会在总判断/问题里点名该 id：
      - 点名 id 的文本块含未落实措辞（未过/没交代…）、且无任何点名块含
        落实确认措辞 → 记一次 not_verified 检查，落实项回到 open（若此前
        已被确认关闭，本轮起重新打开——产物在修正轮里会变，核验结论以
        最新一轮为准）；
      - 点名 id 且含落实确认措辞（已落实/核验通过/先行确认…）、且无
        未落实措辞 → 记一次 confirmed 检查；只有在 verify_at 的**最后
        一道关** confirmed 才把 status 置 verified 并关闭（前面的关是
        先行确认，只记检查、不关闭）；
      - 正负措辞并存 → 记 ambiguous，状态不变，保守处理。
    返回本轮发生的回写动作清单（供调用方留痕）。
    """
    items = state.get("downstream_items") or []
    if not items:
        return []
    chunks = _di_chunks(record)
    actions: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("status") not in ("open", "verified"):
            continue
        verify_at = list(it.get("verify_at") or [])
        if gate_id not in verify_at:
            continue
        iid = str(it.get("id") or "")
        if not iid:
            continue
        named = [c for c in chunks if iid in c]
        if not named:
            continue
        negative = any(any(m in c for m in _DI_NEGATIVE_MARKS) for c in named)
        positive = any(any(m in c for m in _DI_POSITIVE_MARKS) for c in named)
        check = {"gate": gate_id, "round": record.get("round"),
                 "review_file": record.get("review_file"),
                 "at": record.get("at")}
        if negative and not positive:
            it["status"] = "open"
            for k in ("verified_by", "verified_gate", "verified_round",
                      "verified_at"):
                it.pop(k, None)
            it.setdefault("checks", []).append(
                {**check, "result": "not_verified"})
            actions.append({"id": iid, "action": "not_verified", **check})
        elif positive and not negative:
            if gate_id == verify_at[-1]:
                it["status"] = "verified"
                it["verified_by"] = record.get("review_file")
                it["verified_gate"] = gate_id
                it["verified_round"] = record.get("round")
                it["verified_at"] = record.get("at")
                it.setdefault("checks", []).append(
                    {**check, "result": "verified"})
                actions.append({"id": iid, "action": "verified", **check})
            else:
                it.setdefault("checks", []).append(
                    {**check, "result": "confirmed"})
                actions.append({"id": iid, "action": "confirmed", **check})
        else:
            it.setdefault("checks", []).append(
                {**check, "result": "ambiguous"})
            actions.append({"id": iid, "action": "ambiguous", **check})
    return actions


# ================= 审片执行 =================

def run_gate(runner: AgentRunner, store: ProjectStore, gate: dict[str, Any],
             submission_text: str,
             trace_dir: Path | None = None) -> dict[str, Any]:
    """执行一道审片关：执行方提交定稿产物 → 审片员按清单复核 → 落盘 + 更新状态。

    返回本轮审片记录 dict（同时写入 audit/reviews/ 与 state.gates）。
    状态流转见模块 docstring；本函数不抛「不过关」异常——verdict 不是 pass
    是正常流转结果，由调用方（管线/驱动）决定停在哪。
    """
    gate_id = str(gate["id"])
    state = store.load_state()
    gates_state: dict[str, Any] = state.setdefault("gates", {})
    prev = gates_state.get(gate_id) or {}
    review_count = int(prev.get("review_count", 0)) + 1

    task_prompt = (
        "请提交本步已定稿的产物，供审片员按审片清单审查。\n"
        "要求：原样提交，不要改写、不要增删、不要附带任何解释。\n\n"
        f"【待审产物】\n{submission_text}")
    result = run_with_review(
        runner,
        executor_id=str(gate.get("executor") or ""),
        reviewer_id=str(gate.get("reviewer") or ""),
        task_prompt=task_prompt,
        criteria=build_criteria(gate),
        step_id=gate_id,
        trace_dir=trace_dir if trace_dir is not None else store.runs_dir)
    review = result["review"]
    verdict = str(review.get("verdict") or "unknown")
    if verdict == "pass":
        status = STATUS_PASSED
    elif review_count >= MAX_REVIEWS:
        status = STATUS_PENDING_USER
    else:
        status = STATUS_AWAITING_FIX

    record: dict[str, Any] = {
        "gate_id": gate_id, "gate_name": gate.get("name", gate_id),
        "after": gate.get("after"), "round": review_count,
        "verdict": verdict, "status": status,
        "issues": review.get("issues") or [],
        "summary": review.get("summary", ""),
        "review_raw": review.get("raw", ""),
        "execution_run_id": (result.get("execution") or {}).get("run_id"),
        "review_run_id": (result.get("review_run") or {}).get("run_id"),
        "at": int(time.time()),
    }
    reviews_dir = store.project_dir / "audit" / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    rel = f"audit/reviews/{gate_id}_r{review_count}.json"
    record["review_file"] = rel
    # 下游落实项核验回写：本轮审片若点名核验了 verify_at 含本关的落实项，
    # 把结论写回 state（与 gates 状态同一次 save 落盘）。
    di_actions = apply_downstream_writeback(state, gate_id, record)
    if di_actions:
        record["downstream_writeback"] = di_actions
    (store.project_dir / rel).write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    (reviews_dir / f"{gate_id}_r{review_count}.md").write_text(
        _render_record_md(record), encoding="utf-8")

    rounds = list(prev.get("rounds") or [])
    rounds.append({"round": review_count, "verdict": verdict, "status": status,
                   "review_file": rel, "summary": record["summary"],
                   "at": record["at"]})
    gates_state[gate_id] = {
        "status": status, "verdict": verdict, "review_count": review_count,
        "review_file": rel, "summary": record["summary"], "rounds": rounds,
        "override": prev.get("override"),
    }
    store.save_state(state)
    _audit(store, f"\n## 审片关口 {gate_id}（{record['gate_name']}）"
                  f"第 {review_count} 次审片\n"
                  f"- verdict={verdict} → 状态 {status}；"
                  f"问题 {len(record['issues'])} 条；记录 {rel}。\n"
                  f"- 总判断：{record['summary']}")
    for act in di_actions:
        if act["action"] == "verified":
            _audit(store, f"\n## 下游落实项核验关闭（{act['id']}）\n"
                          f"- {gate_id} 第 {act['round']} 轮审片确认已落实，"
                          f"凭据 {act['review_file']}；state.downstream_items "
                          "已回写 status=verified。")
    return record


# ================= 拦截与 override =================

def gate_status(state: dict[str, Any], gate_id: str) -> dict[str, Any]:
    return dict((state.get("gates") or {}).get(gate_id) or {})


def record_block(store: ProjectStore, gate: dict[str, Any], step_id: str,
                 message: str) -> None:
    """把一次拦截事件留痕：state.gates_blocked_log + audit/audit_log.md。"""
    state = store.load_state()
    log = state.setdefault("gates_blocked_log", [])
    log.append({"gate_id": gate["id"], "step_id": step_id,
                "at": int(time.time()), "message": message})
    store.save_state(state)
    _audit(store, f"\n## 审片关口拦截（{gate['id']} → {step_id}）\n- {message}")


def check_step_allowed(store: ProjectStore, gates: list[dict[str, Any]],
                       step_id: str) -> None:
    """被拦截步骤的入口检查：所有 blocks 含 step_id 的关口都必须已放行。

    放行条件：该关 status=passed，或用户已显式 override（留痕）。
    否则记录拦截事件并抛 GateBlockedError（消息即明确原因）。
    没有任何关口 blocks 本步时直接通过。
    """
    state = store.load_state()
    for gate in gates_blocking(gates, step_id):
        gs = gate_status(state, str(gate["id"]))
        if gs.get("status") == STATUS_PASSED:
            continue
        if gs.get("override"):
            continue
        status_desc = gs.get("status") or "未审片"
        verdict_desc = gs.get("verdict") or "无"
        custom = str(gate.get("block_message") or "").strip()
        if custom:
            # 工作流包为本关定制的拦截文案（如生图总关的「禁止生图」口径），
            # 占位符在此处填充；文案本身属于包，引擎不写死任何步骤语义。
            message = custom.format(
                gate_name=gate.get("name", gate["id"]), gate_id=gate["id"],
                status=status_desc, verdict=verdict_desc)
        else:
            message = (
                f"审片未过，禁止进入 {step_id}：关口「{gate.get('name', gate['id'])}」"
                f"（{gate['id']}）当前状态 {status_desc}、verdict={verdict_desc}。"
                "请先完成审片修正与复审，或由用户显式 override（留痕）。")
        record_block(store, gate, step_id, message)
        raise GateBlockedError(message)


def set_override(store: ProjectStore, gate_id: str, by: str,
                 reason: str = "") -> dict[str, Any]:
    """用户显式 override 某道关口：写入 state.gates[gate_id].override 并留痕。

    override 只放行被拦截步骤，不改变 verdict 与 status 本身——审片意见
    依然成立、记录依然在案，只是用户知情后决定带病放行。
    """
    state = store.load_state()
    gates_state: dict[str, Any] = state.setdefault("gates", {})
    entry = gates_state.setdefault(gate_id, {})
    entry["override"] = {"by": by, "reason": reason, "at": int(time.time())}
    store.save_state(state)
    _audit(store, f"\n## 审片关口 override（{gate_id}）\n"
                  f"- 由 {by} 显式放行，理由：{reason or '（未填）'}。"
                  f"原状态 {entry.get('status') or '未审片'}、"
                  f"verdict={entry.get('verdict') or '无'} 不变，仅放行被拦截步骤。")
    return entry


def set_fix_decision(store: ProjectStore, gate_id: str, by: str,
                     note: str = "") -> dict[str, Any]:
    """用户裁决「退回修正」：关口从 pending_user 回到 awaiting_fix，留痕。

    适用情形：一道关审片轮次用尽（pending_user）后，用户看过全部意见，
    裁决不放行、必须按意见改约束/定向修正后重新送审。本函数把用户裁决
    记入 state.gates[gate_id].fix_decision 并写审计日志，状态回到
    awaiting_fix——后续的「修正 → run_gate 复审」仍走既有通道：复审
    verdict=pass 即 passed，仍 needs_fix 时因 review_count 已达上限会
    再次置 pending_user，等用户下一次裁决。裁决本身不改 verdict、不删
    任何一轮审片记录。

    只许对 status 为 pending_user 的关口调用（awaiting_fix 本来就在等
    修正，不需要裁决；passed/未审的关口调用即报错）。
    """
    state = store.load_state()
    gates_state: dict[str, Any] = state.setdefault("gates", {})
    entry = gates_state.get(gate_id) or {}
    status = entry.get("status")
    if status != STATUS_PENDING_USER:
        raise ValueError(
            f"退回修正裁决只适用于待用户裁决的关口（pending_user），"
            f"{gate_id} 当前状态为 {status or '未审片'}，拒绝调用")
    entry["fix_decision"] = {
        "by": by, "note": note, "at": int(time.time()),
        "from_status": status,
    }
    entry["status"] = STATUS_AWAITING_FIX
    store.save_state(state)
    _audit(store, f"\n## 审片关口退回修正（{gate_id}）\n"
                  f"- 由 {by} 裁决退回修正（非放行）：状态 "
                  f"{status} → {STATUS_AWAITING_FIX}，verdict="
                  f"{entry.get('verdict') or '无'} 不变，审片记录不改写。\n"
                  f"- 裁决说明：{note or '（未填）'}。修正完成后重新送审复核。")
    return entry


def set_graded_release(store: ProjectStore, gate_id: str, by: str,
                       reason: str = "", basis: str = "",
                       transferred_items: list[str] | None = None
                       ) -> dict[str, Any]:
    """分级放行（用户 2026-12-04 裁决②）：核心类清零后按分级口径正式放行。

    适用情形：某道关口的核心类问题已清零，最后一轮审片剩下的只是细节类
    问题（镜头内部构图/落点/表演细节的正文落实类），且这些问题已逐条
    登记为下游落实项（state.downstream_items，verify_at 指向下游关口）。
    本函数把关口 status 置 passed，管线可继续；同时在
    state.gates[gate_id].release 里留痕 {type: "graded", ...}。

    与 override（set_override）的区别（state 与 audit 里必须可区分）：
      - override 是用户知情后「带病放行」：status/verdict 原样冻结，
        只在 check_step_allowed 处绕过拦截，审片意见里的问题没有改判，
        也没有任何下游核验安排；
      - 分级放行是审片口径内的**正式流转**：问题已按出品标准分级改判
        为下游落实项并登记在案，下游关口会逐项正式核验、回写状态，
        未核验关闭不许进其后的出厂步骤。verdict 保持最后一轮审片原样
        （needs_fix 不改写，审片记录不篡改），放行的依据是分级口径
        本身（basis 写明裁决出处），不是绕过审片。
    只许对 status 为 awaiting_fix / pending_user 的关口调用（即已有
    needs_fix 审片记录在案）；已 passed 或未审的关口调用即报错。
    """
    state = store.load_state()
    gates_state: dict[str, Any] = state.setdefault("gates", {})
    entry = gates_state.get(gate_id) or {}
    status = entry.get("status")
    if status not in (STATUS_AWAITING_FIX, STATUS_PENDING_USER):
        raise ValueError(
            f"分级放行只适用于已有 needs_fix 记录待处理的关口"
            f"（awaiting_fix / pending_user），{gate_id} 当前状态为 "
            f"{status or '未审片'}，拒绝调用")
    items = list(transferred_items or [])
    entry["release"] = {
        "type": "graded", "by": by, "reason": reason, "basis": basis,
        "transferred_items": items, "at": int(time.time()),
        "from_status": status,
        "verdict_kept": entry.get("verdict"),
    }
    entry["status"] = STATUS_PASSED
    store.save_state(state)
    _audit(store, f"\n## 审片关口分级放行（{gate_id}）\n"
                  f"- 由 {by} 按分级口径正式放行（非 override）。"
                  f"原状态 {status}、verdict={entry.get('verdict') or '无'} "
                  f"原样保留，审片记录不改写。\n"
                  f"- 依据：{basis or '（未填）'}。理由：{reason or '（未填）'}。\n"
                  f"- 细节类问题已转下游落实项："
                  f"{('、'.join(items)) if items else '（无）'}，"
                  f"由下游关口逐项正式核验、回写状态，未关闭不许出厂。")
    return entry
