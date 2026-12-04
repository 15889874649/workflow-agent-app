#!/usr/bin/env python3
"""导演审片关口驱动：对项目某一步的定稿产物跑一道（或全部）审片关。

审片走框架通道：core/review_gate.run_gate → core/agent.run_with_review
（执行方原样提交定稿产物，复核方 = 工作流包清单里该关绑定的审片员 Agent，
标准 = 工作流包内的审片清单 + 该关 focus）。审片记录落盘到
<项目>/audit/reviews/，关口状态写回 state.json 的 gates 段。
关口与模板一律从项目所属工作流包解析（core/workflows.resolve_package）。

无真实 API 密钥时（离线模式，与 run_engine 的 Step8 同口径）：推理本体由
<项目>/audit/review_replies.json 提供回复回放——执行方请求回放待审产物原文，
复核请求按「<gate_id>」或「<gate_id>@<variant>」键回放审片员的 JSON 意见。
接真实 API 后删掉该文件即可，关口逻辑不变。

用法：
    python3 business/run_review.py <项目目录> <gate_id|all> [--variant v2]
                                   [--submission <文件>]
    python3 business/run_review.py <项目目录> --override <gate_id>
                                   --by 用户 --reason <理由>

退出码：所跑关口全部 verdict=pass 为 0，否则 1（override 模式恒 0）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import review_gate                                       # noqa: E402
from core import workflows as wf_lib                               # noqa: E402
from core.agent import AgentRegistry, AgentRunner                  # noqa: E402
from core.api_client import OpenAICompatibleClient, make_mock_transport  # noqa: E402
from core.config_loader import load_config                         # noqa: E402
from core.skills import SkillRegistry                              # noqa: E402
from core.store import ProjectStore                                # noqa: E402


def downstream_note(store: ProjectStore, gate_id: str = "") -> str:
    """组装「下游落实项」附带材料（出品标准分级，2026-12-04 用户定）。

    各关口记下的细节类问题随项目 state.downstream_items 传递，在
    verify_at 列明的关口核验——送审时必须附带，审片员才看得见。
    只附带 verify_at 含本关的 open 项（与本关无关的落实项不掺进来）；
    gate_id 为空时附带全部 open 项（兼容旧调用）。
    """
    state = store.load_state()
    items = [it for it in (state.get("downstream_items") or [])
             if it.get("status") == "open"
             and (not gate_id or gate_id in (it.get("verify_at") or []))]
    if not items:
        return ""
    lines = ["", "", "【下游落实项（出品标准分级：上游关口传递至本关核验）】"]
    for it in items:
        lines.append(f"- [{it.get('id')}]（来自 {it.get('from_gate')}，"
                     f"条目 {it.get('item')}）{it.get('description')}")
    if gate_id == "gate_step8_prompts":
        lines.append(
            "核验口径：本关是上述落实项的正式核验点——它们要落实的细节"
            "最终载体就是本步逐 shot 的 detailed_description。请逐项核验，"
            "并在总判断（summary）中逐项点名编号、逐项给结论，每项只用"
            "「DI-x 已落实」或「DI-x 未落实」两种表述（不要用「无未落实项」"
            "这类合并表述）；任一项未落实，按核心问题判 needs_fix 并在 "
            "issues 里点名该编号。")
    else:
        lines.append("核验口径：本步产物应已落实上述事项；Step4 关为正式核验点，"
                     "未落实按核心问题判定。")
    return "\n".join(lines)


def build_submission(store: ProjectStore, gate_id: str,
                     params: dict[str, Any], pkg=None) -> str:
    """按关口组装待审产物（业务层职责：每道关审什么，在这里写明）。

    pkg 为项目所属工作流包（包内资源如画风模板从包里取）；不传时按项目
    state / 默认包解析。
    """
    if pkg is None:
        cfg0 = load_config(ROOT)
        skills0 = SkillRegistry.load(ROOT / "skills")
        pkg = wf_lib.resolve_package(
            ROOT, project_dir=store.project_dir,
            known_agents={a.get("id") for a in cfg0.agents_raw},
            known_skills={s.name for s in skills0.list()})
    art = store.artifacts_dir

    def read(path: Path) -> str:
        return path.read_text(encoding="utf-8") if path.exists() else ""

    if gate_id == "gate_step1_analysis":
        return read(art / "step1_analysis.md")
    if gate_id == "gate_step2_style":
        style = params.get("visual_style", "")
        tpl = pkg.templates_dir / "styles" / f"{style}.md"
        return (read(art / "step2_style.md")
                + f"\n\n【画风模板：{style}】\n" + read(tpl))
    if gate_id == "gate_step3_script":
        return (read(art / "step3_script.md")
                + "\n\n【连续性锁定书（Step3 后冻结）】\n"
                + read(store.project_dir / "continuity_bible.md")
                + downstream_note(store, gate_id))
    if gate_id == "gate_step4_storyboard":
        # 送审材料必须附 Step3 剧本与锁定书（2026-12-04 第 4 轮审片意见
        # 「与剧本对位」为提醒项，根源在流程侧）：没有剧本，审片员无法
        # 逐项核验分镜对上游的继承（节拍、表演细节、终态承诺）。
        return ("【Step4 分镜组（定稿）】\n"
                + read(art / "step4_storyboard.json")
                + "\n\n【Step3 剧本（定稿，含分场与表演细节，供逐项对位核验）】\n"
                + read(art / "step3_script.md")
                + "\n\n【连续性锁定书（Step3 后冻结）】\n"
                + read(store.project_dir / "continuity_bible.md")
                + downstream_note(store, gate_id))
    if gate_id == "gate_step5_assets":
        # 生图前总关：复核全套将要生图的东西（分镜 + 注册表 + 锁定书）。
        # 另附「已转下游落实项」知悉段：Step4 关按裁决②转 Step8 关核验的
        # 细节（如高潮落幅的见证者反应）不在本关的否决范围——总关若不知情，
        # 会把已在案待核验的事项当成本关新问题重复否决（真跑实测教训，
        # 与 Step4 关送审补剧本同属材料完整性修复）。
        state = store.load_state()
        transferred = [it for it in (state.get("downstream_items") or [])
                       if it.get("status") == "open"
                       and gate_id not in (it.get("verify_at") or [])]
        note = ""
        if transferred:
            lines = ["\n\n【已转下游落实项（总关知悉，不在本关否决范围）】"]
            for it in transferred:
                lines.append(
                    f"- [{it.get('id')}]（来自 {it.get('from_gate')}，"
                    f"条目 {it.get('item')}）已按用户裁决②登记为下游落实项，"
                    f"将于 {'/'.join(it.get('verify_at') or [])} 正式核验："
                    f"{it.get('description')}")
            lines.append("上述事项已在案待下游核验，本关如涉及，只作知悉，"
                         "不重复计为本关否决理由。")
            note = "\n".join(lines)
        return ("【Step4 分镜组】\n" + read(art / "step4_storyboard.json")
                + "\n\n【Step5 资产注册表】\n"
                + read(store.project_dir / "asset_registry.json")
                + "\n\n【连续性锁定书】\n"
                + read(store.project_dir / "continuity_bible.md")
                + note)
    if gate_id == "gate_step8_prompts":
        # Step8 关是 DI-2/3/4（用户裁决②自 Step4 关转下）的正式核验点：
        # 送审必须附带下游落实项清单，否则审片员无从逐项核验、回写无据。
        return (read(art / "step8_prompts.md")
                + downstream_note(store, gate_id))
    raise SystemExit(f"未知关口或未定义待审产物组装：{gate_id}")


def main() -> int:
    ap = argparse.ArgumentParser(description="导演审片关口驱动")
    ap.add_argument("project_dir")
    ap.add_argument("gate", nargs="?", default="all",
                    help="gate_id 或 all")
    ap.add_argument("--variant", default="",
                    help="审片回复变体（如 v2 表示审修正前存档，回复键 <gate_id>@v2）")
    ap.add_argument("--submission", default="",
                    help="待审产物文件（覆盖默认组装，如 audit/ 里的修正前存档）")
    ap.add_argument("--override", default="", help="对该 gate 执行用户 override 后退出")
    ap.add_argument("--by", default="用户")
    ap.add_argument("--reason", default="")
    args = ap.parse_args()

    project_dir = Path(args.project_dir)
    store = ProjectStore(project_dir)

    if args.override:
        entry = review_gate.set_override(store, args.override,
                                         by=args.by, reason=args.reason)
        print(f"[override] {args.override} 已由 {args.by} 显式放行"
              f"（原状态 {entry.get('status') or '未审片'}、"
              f"verdict={entry.get('verdict') or '无'} 不变，仅放行被拦截步骤）")
        return 0

    cfg = load_config(ROOT)
    skills_pre = SkillRegistry.load(ROOT / "skills")
    pkg = wf_lib.resolve_package(
        ROOT, project_dir=project_dir,
        known_agents={a.get("id") for a in cfg.agents_raw},
        known_skills={s.name for s in skills_pre.list()})
    gates = review_gate.load_gates(pkg.pipeline_def())
    todo = gates if args.gate == "all" else \
        [g for g in gates if g["id"] == args.gate]
    if not todo:
        raise SystemExit(f"工作流包 {pkg.id} 里没有关口：{args.gate}")

    state = store.load_state()
    params = state.get("params") or store.read_json("params.json") or {}

    replies_path = project_dir / "audit" / "review_replies.json"
    replies: dict[str, Any] = {}
    if replies_path.exists():
        replies = json.loads(replies_path.read_text(encoding="utf-8"))
    current: dict[str, str] = {"submission": "", "key": ""}

    def responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        if "【复核任务】" in user:
            raw = replies.get(current["key"])
            if raw is None:
                return None
            return raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        return current["submission"] or None

    skills = SkillRegistry.load(ROOT / "skills")
    agents = AgentRegistry.from_config(
        cfg.agents_raw, known_profiles=set(cfg.profiles.keys()),
        known_skills={s.name for s in skills.list()})
    transport = make_mock_transport(responder=responder)
    clients = {name: OpenAICompatibleClient(p, transport=transport)
               for name, p in cfg.profiles.items()}
    runner = AgentRunner(agents, clients, skills)

    all_pass = True
    for gate in todo:
        gid = str(gate["id"])
        if args.submission:
            submission = Path(args.submission).read_text(encoding="utf-8")
        else:
            submission = build_submission(store, gid, params, pkg=pkg)
        if not submission.strip():
            raise SystemExit(f"{gid} 的待审产物为空（项目产物缺失？）")
        current["submission"] = submission
        current["key"] = f"{gid}@{args.variant}" if args.variant else gid
        if current["key"] not in replies and gid not in replies:
            raise SystemExit(
                f"离线模式缺审片回复：{replies_path} 里没有键 {current['key']!r}"
                "（接真实 API 时不需要本文件）")
        if current["key"] not in replies:
            current["key"] = gid
        record = review_gate.run_gate(runner, store, gate,
                                      submission_text=submission,
                                      trace_dir=store.runs_dir)
        all_pass = all_pass and record["verdict"] == "pass"
        print(f"[{gid}] verdict={record['verdict']} → 状态 {record['status']}"
              f"（第 {record['round']} 次审片，问题 {len(record['issues'])} 条）")
        print(f"    总判断：{record['summary']}")
        print(f"    记录：{record['review_file']}")
    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
