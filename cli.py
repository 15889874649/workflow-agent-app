#!/usr/bin/env python3
"""命令行入口：

  python3 cli.py doctor     体检：列出 API 配置档 / Agents / Skills / Plugins / 工作流包及状态
  python3 cli.py workflows  列出已扫描到的工作流包与逐包校验结果
  python3 cli.py run <工作流id> <项目目录> [--mock]
                            按选定工作流包跑一遍通用管线（步骤模板即提示词；
                            --mock 用离线回放通道，不发真实请求）
  python3 cli.py demo       演示：用 mock API 完整跑通演示工作流包 story_card_demo
  python3 cli.py gui [--host H] [--port P] [--no-browser]
                            图形界面（本地 Web 控制台）：默认 127.0.0.1:8765
                            本地模式；改 0.0.0.0 即部署模式（必须设口令，
                            见 config/app.yaml 的 gui_host 注释）
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core import image_stage                               # noqa: E402
from core import workflows as wf_lib                       # noqa: E402
from core.agent import AgentRegistry, AgentRunner          # noqa: E402
from core.api_client import OpenAICompatibleClient, make_mock_transport  # noqa: E402
from core.config_loader import load_config                 # noqa: E402
from core.pipeline import PipelineRunner                   # noqa: E402
from core.plugins import PluginManager                     # noqa: E402
from core.skills import SkillRegistry                      # noqa: E402


def _registries():
    """doctor / workflows / run 共用：加载配置、skills、agents、工作流注册表。"""
    cfg = load_config(ROOT)
    skills = SkillRegistry.load(ROOT / "skills")
    agents = AgentRegistry.from_config(
        cfg.agents_raw, known_profiles=set(cfg.profiles.keys()),
        known_skills={s.name for s in skills.list()})
    wf_reg = wf_lib.WorkflowRegistry.scan(
        cfg.workflows_dir, known_agents=set(agents.ids()),
        known_skills={s.name for s in skills.list()})
    return cfg, skills, agents, wf_reg


def cmd_doctor(_args) -> int:
    cfg = load_config(ROOT)
    print(f"应用：{cfg.app.get('app', {}).get('name', 'workflow-agent-app')}")
    print(f"工作区：{cfg.workspace_dir}")

    print("\n[API 配置档]")
    if not cfg.profiles:
        print("  （无）")
    for p in cfg.profiles.values():
        key_state = "已配置密钥" if p.key_configured else "未配置密钥"
        src = p.key_source or {}
        src_desc = f"env:{src.get('name')}" if src.get("type") == "env" else \
            f"file:{src.get('path')}#{src.get('key')}" if src.get("type") == "file" else "无"
        print(f"  - {p.name}: {p.protocol} {p.base_url} 默认模型={p.default_model or '（未设）'}"
              f" 密钥来源={src_desc} 状态={key_state}")
        if not p.key_configured:
            print(f"    提示：{p.name} 尚未配置密钥（不会崩溃）；配置后可用 "
                  f"client.list_models() 拉取模型列表，失败时手动填写模型名。")

    print("\n[Step7 生图]")
    summ = image_stage.image_config_summary(cfg)
    print(f"  当前 provider={summ['provider']}（app.yaml 的 image_provider，"
          f"reuse=复用既有图片 / api=真实生图）")
    if summ["profile"]:
        print(f"  生图配置档={summ['profile']}: {summ['base_url']} "
              f"默认模型={summ['model'] or '（未设）'} "
              f"密钥={'已配置' if summ['key_configured'] else '未配置'}")
    else:
        print("  生图配置档：未指定（app.yaml 的 image_profile 为空）")

    skills = SkillRegistry.load(ROOT / "skills")
    agents = AgentRegistry.from_config(
        cfg.agents_raw, known_profiles=set(cfg.profiles.keys()),
        known_skills={s.name for s in skills.list()})
    completeness = agents.validate(known_profiles=set(cfg.profiles.keys()),
                                   known_skills={s.name for s in skills.list()})
    print("\n[Agents]")
    for a in agents.list():
        print(f"  - {a.id}（{a.name}）：{'启用' if a.enabled else '已禁用'} "
              f"角色={a.role or '（未填）'}")
        print(f"      profile={a.profile} model={a.model or '（profile 默认）'} "
              f"temperature={a.temperature} "
              f"skills={a.skills or '[]'}")
        info = completeness.get(a.id) or {}
        for e in info.get("errors", []):
            print(f"      ! 完整度问题：{e}")
        for n in info.get("notes", []):
            print(f"      · 提示：{n}")

    print("\n[Skills]")
    for s in skills.list():
        print(f"  - {s.name}（{s.display_name}）：{'启用' if s.enabled else '禁用'} "
              f"适用步骤={s.steps or '全部'}")
    for e in skills.load_errors:
        print(f"  ! {e}")

    plugins = PluginManager.load(ROOT / "plugins")
    print("\n[Plugins]")
    for pl in plugins.list():
        print(f"  - {pl.name}（{pl.display_name}）：{'启用' if pl.enabled else '禁用'} "
              f"钩子={sorted(pl.hooks.keys())}")
    for e in plugins.load_errors:
        print(f"  ! {e}")

    _cfg, _skills, _agents, wf_reg = _registries()
    print(f"\n[工作流包]（扫描 {cfg.workflows_dir}，默认包="
          f"{cfg.default_workflow or '（未配置）'}）")
    if not wf_reg.list():
        print("  （无：把工作流包目录放进 workflows/ 即可导入）")
    for pkg in wf_reg.list():
        state = "校验通过" if pkg.valid else "校验未通过"
        print(f"  - {pkg.id}（{pkg.name}）v{pkg.version}：{state} "
              f"步骤 {len(pkg.steps)} / 关口 {len(pkg.gates)} "
              f"目录={pkg.dir.name}/")
        for e in pkg.errors:
            print(f"      ! {e}")
    print("\ndoctor 完成。")
    return 0


def cmd_workflows(_args) -> int:
    _cfg, _skills, _agents, wf_reg = _registries()
    pkgs = wf_reg.list()
    print(f"工作流包共 {len(pkgs)} 个（目录：{_cfg.workflows_dir}）：")
    for pkg in pkgs:
        print(f"\n- {pkg.id}（{pkg.name}）v{pkg.version}")
        if pkg.description:
            print(f"  说明：{pkg.description}")
        print(f"  校验：{'通过' if pkg.valid else '未通过'}")
        for e in pkg.errors:
            print(f"    ! {e}")
        for s in pkg.steps:
            print(f"  步骤 {s.get('id')}（{s.get('name', '')}）→ Agent "
                  f"{s.get('agent')} 模板={s.get('template') or '（无）'} "
                  f"skills={s.get('skills') or '[]'}")
        for g in pkg.gates:
            print(f"  关口 {g.get('id')}（{g.get('name', '')}）在 "
                  f"{g.get('after')} 之后，审片={g.get('reviewer')} "
                  f"blocks={g.get('blocks') or '[]'}")
    return 0 if all(p.valid for p in pkgs) else 1


def _default_mock_responder(messages):
    """CLI --mock 的默认回复策略：复核任务回 pass 的结构化意见（否则关口
    会因解析不到 JSON 停住，离线演示就跑不完整）；其余返回 None 走默认回复。"""
    user = next((m["content"] for m in reversed(messages)
                 if m["role"] == "user"), "")
    if "【复核任务】" in user:
        return json.dumps({"verdict": "pass", "issues": [],
                           "summary": "mock 审片通过"}, ensure_ascii=False)
    return None


def _build_runner(cfg, agents, skills, mock: bool,
                  responder=None) -> AgentRunner:
    if mock:
        transport = make_mock_transport(
            responder=responder or _default_mock_responder)
        clients = {name: OpenAICompatibleClient(p, transport=transport)
                   for name, p in cfg.profiles.items()}
    else:
        clients = {name: OpenAICompatibleClient(p)
                   for name, p in cfg.profiles.items()}
    return AgentRunner(agents, clients, skills)


def _run_package(pkg, project_dir: Path, runner, plugins) -> dict:
    """通用管线跑一个工作流包：每步提示词 = 包内该步模板全文（无模板用占位）。"""
    prompts: dict[str, str] = {}
    for s in pkg.steps:
        tp = pkg.template_path(str(s["id"]))
        if tp is not None:
            prompts[str(s["id"])] = tp.read_text(encoding="utf-8")
    pipe = PipelineRunner(pkg.pipeline_def(), runner, plugins)
    return pipe.run(project_dir, prompts=prompts, resume=False)


def cmd_run(args) -> int:
    cfg, skills, agents, wf_reg = _registries()
    try:
        pkg = wf_reg.require(args.workflow)
    except wf_lib.WorkflowError as e:
        print(str(e))
        return 1
    plugins = PluginManager.load(ROOT / "plugins")
    runner = _build_runner(cfg, agents, skills, mock=args.mock)
    project_dir = Path(args.project_dir)
    state = _run_package(pkg, project_dir, runner, plugins)
    print(f"工作流 {pkg.id} 运行结束：finished={state.get('finished')}"
          f"（项目目录 {project_dir}）")
    for step_id, entry in (state.get("steps") or {}).items():
        print(f"  - {step_id}: {entry.get('status')} agent={entry.get('agent')}")
    if state.get("stopped_at_gate"):
        print(f"  停在审片关口：{state['stopped_at_gate']}（verdict 不是 pass）")
    return 0 if state.get("finished") else 1


def cmd_demo(_args) -> int:
    """演示：完整跑通演示工作流包 story_card_demo（mock 通道，不发真实请求）。

    这同时是「工作流可导入」的活证据：包放进 workflows/ 后，引擎扫描、
    校验、按包内步骤与关口跑通全程，引擎代码零改动。
    """
    cfg, skills, agents, wf_reg = _registries()
    try:
        pkg = wf_reg.require("story_card_demo")
    except wf_lib.WorkflowError as e:
        print(str(e))
        return 1

    def responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        if "【复核任务】" in user:
            return json.dumps({"verdict": "pass", "issues": [],
                               "summary": "演示审片通过"}, ensure_ascii=False)
        if "润色定稿" in user:
            return ("标题：《演示故事卡》\n"
                    "一句话故事：守夜人把最后一盏灯留给迟归的船。\n"
                    "核心意象：雾海里一盏不肯熄的灯。\n"
                    "结尾落点：灯还亮着，人就找得到家。")
        return ("标题：《演示故事卡》\n"
                "一句话故事：守夜人把最后一盏灯留给迟归的船。\n"
                "核心意象：雾海里的灯塔。\n"
                "结尾落点：船回来了。")

    plugins = PluginManager.load(ROOT / "plugins")
    runner = _build_runner(cfg, agents, skills, mock=True, responder=responder)
    project_dir = cfg.workspace_dir / "demo_project"
    if project_dir.exists():
        shutil.rmtree(project_dir)
    state = _run_package(pkg, project_dir, runner, plugins)
    print(f"演示工作流 {pkg.id} 完成：finished={state.get('finished')}")
    for step_id, entry in state["steps"].items():
        print(f"  - {step_id}: {entry['status']} agent={entry['agent']} "
              f"产物={entry.get('artifact')}")
    for gate_id, g in (state.get("gates") or {}).items():
        print(f"  - 关口 {gate_id}: {g.get('status')}（verdict={g.get('verdict')}）")
    stats = project_dir / "plugin_run_stats.json"
    print(f"插件统计文件：{stats}（存在={stats.exists()}）")
    if plugins.errors:
        print("插件错误（已隔离）：", plugins.errors)
    return 0 if state.get("finished") else 1


def cmd_gui(args) -> int:
    """图形界面：标准库本地 Web 服务（gui/ 包），浏览器打开。

    监听/口令解析在 gui.actions.gui_config：参数 > 环境变量 > app.yaml。
    对外监听未设口令时，启动日志与每页顶部都会红字警告。
    """
    from gui.web import serve

    return serve(ROOT, host=args.host, port=args.port,
                 open_browser=not args.no_browser)


def main() -> int:
    parser = argparse.ArgumentParser(description="workflow-agent-app 框架 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="体检：列出配置档/Agent/Skill/插件/工作流包状态")
    sub.add_parser("workflows", help="列出工作流包与逐包校验结果")
    run_p = sub.add_parser("run", help="按选定工作流包跑通用管线")
    run_p.add_argument("workflow", help="工作流包 id")
    run_p.add_argument("project_dir", help="项目目录")
    run_p.add_argument("--mock", action="store_true",
                       help="用 mock 通道离线跑（不发真实请求）")
    sub.add_parser("demo", help="用 mock API 完整跑通演示工作流包 story_card_demo")
    gui_p = sub.add_parser("gui", help="图形界面（本地 Web 控制台）")
    gui_p.add_argument("--host", default=None,
                       help="监听地址（默认读 app.yaml gui_host，缺省 127.0.0.1）")
    gui_p.add_argument("--port", type=int, default=None,
                       help="监听端口（默认读 app.yaml gui_port，缺省 8765，占用顺延）")
    gui_p.add_argument("--no-browser", action="store_true",
                       help="不自动打开浏览器（服务器部署时用）")
    args = parser.parse_args()
    return {"doctor": cmd_doctor, "workflows": cmd_workflows,
            "run": cmd_run, "demo": cmd_demo, "gui": cmd_gui}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
