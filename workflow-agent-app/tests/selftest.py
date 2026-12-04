#!/usr/bin/env python3
"""框架自检（全程 mock，不发真实请求、不需要真实密钥）。

覆盖：
  1 配置加载（profiles / agents / pipeline 结构）
  2 Agent 注册表增删
  3 Skill 扫描、启停与脚本调用
  4 插件加载、钩子分发与坏插件隔离（故意抛错，主流程不受影响）
  5 API 客户端：假响应验证流式解析、流式失败降级非流式、模型列表
  6 管线：状态与产物落盘、断点续跑骨架（已 done 步骤跳过）
  7 Agent 模块完善：定义字段级校验、注册表（重复拦截/更新/按步骤筛选/完整度）、
    system_prompt_file 加载、上下文注入、生成参数透传、运行轨迹落盘、
    顺序交接与主从复核两种协作机制（中性占位 Agent + mock）
  8 引擎阶段：字字动画工程模块（编号/骨架/生图接口/组装校验打包）
  9 审片关口：导演审片员定义、六道关加载、needs_fix 停关口、复审轮数升级
    待用户裁决、Step7 硬拦截（文案+留痕）、用户 override 与 pass 放行
  10 Step7 真实生图（mock transport）：b64/url 两种响应落盘、尺寸映射、
    错误分类（auth/balance/model/size）且不重试、place_images 审计字段、
    app.yaml 选型 build_provider
 11 工作流包（引擎/工作流分离）：包扫描与逐包校验、九步包迁移等价
    （9 步/6 关/绑定/拦截关系）、坏包字段级报错、zip 导入、演示包
    端到端跑通（mock）、Agent 与步骤解耦（无 steps 字段）
 12 图形界面（GUI v1）：用户裁决退回修正状态机、GUI 配置解析（本地/
    部署）、口令与会话校验、对外无口令警告、页面冒烟（真实数据，含
    平台页）、真跑档案只读保护、平台页 Agent 启停文本变换
运行：python3 tests/selftest.py   （全部通过时退出码 0）
"""
from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import workflows as wf_lib                                 # noqa: E402
from core.agent import (AgentConfigError, AgentDef, AgentRegistry,   # noqa: E402
                        AgentRunner, run_sequence, run_with_review,
                        validate_agent_dict)
from core.api_client import (OpenAICompatibleClient, TransportResponse,  # noqa: E402
                             make_mock_transport)
from core.config_loader import ApiProfile, load_config               # noqa: E402
from core.pipeline import PipelineRunner                             # noqa: E402
from core.plugins import PluginManager                               # noqa: E402
from core.skills import SkillRegistry                                # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def main() -> int:
    cfg = load_config(ROOT)

    # 1 配置加载
    check("配置加载:profiles", len(cfg.profiles) >= 1, f"共 {len(cfg.profiles)} 个")
    check("配置加载:agents", len(cfg.agents_raw) == 5,
          f"共 {len(cfg.agents_raw)} 个（含本轮新增 director_reviewer）")
    # 管线定义已迁入工作流包：默认包 story_shortfilm_v61 应有 9 步
    _skills_pre = SkillRegistry.load(ROOT / "skills")
    wf_reg_pre = wf_lib.WorkflowRegistry.scan(
        cfg.workflows_dir,
        known_agents={a.get("id") for a in cfg.agents_raw},
        known_skills={s.name for s in _skills_pre.list()})
    story_pkg_pre = wf_reg_pre.get("story_shortfilm_v61")
    steps = story_pkg_pre.steps if story_pkg_pre else []
    check("配置加载:默认工作流包 9 步", len(steps) == 9, f"共 {len(steps)} 步")
    default_profile = cfg.profiles.get("default")
    check("配置加载:无密钥不崩溃", default_profile is not None
          and default_profile.key_configured in (True, False),
          f"key_configured={default_profile.key_configured if default_profile else 'n/a'}")

    # 2 Agent 注册表
    reg = AgentRegistry.from_config(cfg.agents_raw)
    reg.add(AgentDef(id="temp_agent", name="临时"))
    added = reg.get("temp_agent") is not None
    removed = reg.remove("temp_agent") and reg.get("temp_agent") is None
    check("Agent 注册表增删", added and removed and len(reg.list()) == 5)

    # 3 Skills
    skills = SkillRegistry.load(ROOT / "skills")
    sc = skills.get("storyboard_check")
    check("Skill 扫描加载", sc is not None and sc.enabled)
    res = skills.call("storyboard_check", {"text": "镜头 @纸灯 [Shot 1] 特写"})
    check("Skill 脚本调用", res.get("ok") and (res.get("result") or {}).get("ok") is True,
          f"result={res.get('result')}")
    skills.set_enabled("storyboard_check", False)
    disabled_blocks = skills.call("storyboard_check", {"text": "x"}).get("ok") is False
    skills.set_enabled("storyboard_check", True)
    check("Skill 启停", disabled_blocks and skills.get("storyboard_check").enabled)

    # 4 插件 + 坏插件隔离
    plugins = PluginManager.load(ROOT / "plugins")
    rs = plugins.get("run_stats")
    check("插件加载", rs is not None and "on_pipeline_end" in rs.hooks)
    with tempfile.TemporaryDirectory() as td:
        bad_dir = Path(td) / "bad_plugin"
        bad_dir.mkdir()
        (bad_dir / "plugin.yaml").write_text(
            "name: bad_plugin\nentry: plugin.py\nenabled: true\n", encoding="utf-8")
        (bad_dir / "plugin.py").write_text(
            "def register():\n"
            "    def boom(ctx):\n        raise RuntimeError('故意抛错')\n"
            "    return {'on_pipeline_start': boom}\n", encoding="utf-8")
        mgr = PluginManager.load(Path(td))
        before = len(mgr.errors)
        mgr.dispatch("on_pipeline_start", {})
        check("坏插件隔离", len(mgr.errors) == before + 1
              and "已隔离" in mgr.errors[-1], f"errors={mgr.errors}")

    # 5 API 客户端（假响应）
    profile = ApiProfile(name="mock", base_url="https://mock.invalid/v1",
                         default_model="mock-model-1")
    client = OpenAICompatibleClient(profile, transport=make_mock_transport())
    models = client.list_models()
    check("API 模型列表(mock)", models == ["mock-model-1", "mock-model-2"], f"{models}")
    text = client.chat_text([{"role": "user", "content": "hi"}], stream=True)
    check("API 流式解析(mock)", text.startswith("MOCK回复"), f"text={text[:20]}")
    client2 = OpenAICompatibleClient(
        profile, transport=make_mock_transport(stream_should_fail=True))
    text2 = client2.chat_text([{"role": "user", "content": "hi"}], stream=True)
    check("API 流式失败降级非流式", "非流式" in text2, f"text={text2[:24]}")

    # 6 管线落盘与续跑
    clients = {name: OpenAICompatibleClient(p, transport=make_mock_transport(
        reply_prefix="MOCK回复 @纸灯 [Shot 1]")) for name, p in cfg.profiles.items()}
    runner = AgentRunner(reg, clients, skills)
    plugins2 = PluginManager.load(ROOT / "plugins")
    mini = {"id": "t", "name": "自检管线", "steps": [
        {"id": "s1", "name": "一步", "agent": "project_analyst"},
        {"id": "s2", "name": "二步", "agent": "storyboard_artist",
         "skills": ["storyboard_check"]},
    ]}
    with tempfile.TemporaryDirectory() as td:
        project = Path(td) / "proj"
        pipe = PipelineRunner(mini, runner, plugins2)
        state = pipe.run(project, resume=False)
        ok_state = (project / "state.json").exists()
        ok_art = (project / "artifacts" / "s1.md").exists() and \
                 (project / "artifacts" / "s2.md").exists()
        ok_stats = (project / "plugin_run_stats.json").exists()
        check("管线落盘", ok_state and ok_art and ok_stats
              and state.get("finished") is True,
              f"state={ok_state} artifacts={ok_art} plugin_stats={ok_stats}")
        check("管线 skill 触发", state["steps"]["s2"].get("skills_used") == ["storyboard_check"],
              f"skills_used={state['steps']['s2'].get('skills_used')}")
        # 续跑：把 s1 产物改掉，resume 后不应被重跑覆盖
        marker = project / "artifacts" / "s1.md"
        marker.write_text("手工标记", encoding="utf-8")
        pipe.run(project, resume=True)
        check("管线断点续跑(跳过已完成)", marker.read_text(encoding="utf-8") == "手工标记")

    # 7 Agent 模块完善（本轮新增，单列）
    print("\n-- Agent 模块完善（新增自检组）--")
    known_profiles = set(cfg.profiles.keys())
    known_skills = {s.name for s in skills.list()}

    # 7.1 定义校验：缺 id
    errs = validate_agent_dict({"name": "无名氏"}, label="agents[0]")
    check("Agent 定义校验:缺 id 字段级报错",
          any(e.startswith("agents[0].id:") for e in errs), f"{errs}")
    # 7.2 定义校验：temperature 类型错 + 越界 + 未知字段，一次全报
    errs = validate_agent_dict({"id": "bad", "temperature": "hot", "temperatrue": 1},
                               label="agents[1]")
    ok_type = any(".temperature:" in e and "必须是数字" in e for e in errs)
    ok_unknown = any(".temperatrue:" in e and "未知字段" in e for e in errs)
    errs2 = validate_agent_dict({"id": "bad2", "temperature": 3.5}, label="agents[2]")
    ok_range = any(".temperature:" in e and "0~2" in e for e in errs2)
    check("Agent 定义校验:temperature 与未知字段", ok_type and ok_unknown and ok_range,
          f"{errs} | {errs2}")
    # 7.3 定义校验：profile 不存在 + skill 未注册（引用存在性）
    errs = validate_agent_dict(
        {"id": "ghost", "profile": "no_such", "skills": ["no_skill"]},
        label="agents[3]", known_profiles=known_profiles, known_skills=known_skills)
    check("Agent 定义校验:引用不存在报错",
          any(".profile:" in e for e in errs) and any(".skills:" in e for e in errs),
          f"{errs}")
    # 7.4 from_config 汇总抛错（而不是运行时才崩）
    try:
        AgentRegistry.from_config([{"name": "缺 id"}, {"id": "ok_one"}, {"id": "ok_one"}])
        dup_raised = False
    except (AgentConfigError, ValueError):
        dup_raised = True
    check("Agent 定义校验:from_config 汇总拦截", dup_raised)

    # 7.5 注册表：重复 id 拦截 + update 语义 + 按步骤筛选 + 完整度
    reg2 = AgentRegistry.from_config(cfg.agents_raw,
                                     known_profiles=known_profiles,
                                     known_skills=known_skills)
    try:
        reg2.add(AgentDef(id="screenwriter", name="冒名顶替"))
        dup_blocked = False
    except ValueError:
        dup_blocked = True
    reg2.update(dataclasses.replace(reg2.get("screenwriter"), name="编剧（改名）"))
    updated = reg2.get("screenwriter").name == "编剧（改名）"
    report = reg2.validate(known_profiles=known_profiles, known_skills=known_skills)
    complete_ok = all(not v["errors"] for v in report.values())
    check("Agent 注册表:重复拦截/更新/完整度",
          dup_blocked and updated and complete_ok,
          f"dup={dup_blocked} updated={updated} errors_ok={complete_ok}")
    # 完整度反例：无提示词来源 + profile 不存在要被标出来
    reg2.add(AgentDef(id="broken_agent", name="残缺", profile="no_such"))
    bad_report = reg2.validate(known_profiles=known_profiles,
                               known_skills=known_skills)["broken_agent"]
    check("Agent 注册表:完整度能标残缺",
          len(bad_report["errors"]) == 2, f"{bad_report['errors']}")
    reg2.remove("broken_agent")

    # 7.6 system_prompt_file 加载（长提示词走文件）
    with tempfile.TemporaryDirectory() as td:
        pf = Path(td) / "long_prompt.md"
        pf.write_text("你是一个从文件加载提示词的演示 Agent。", encoding="utf-8")
        file_agent = AgentDef.from_dict(
            {"id": "file_agent", "system_prompt_file": str(pf)})
        check("Agent 定义:system_prompt_file 加载",
              file_agent.resolved_system_prompt().startswith("你是一个从文件加载"),
              f"{file_agent.resolved_system_prompt()[:16]}")
        try:
            AgentDef.from_dict({"id": "x", "system_prompt_file": str(Path(td) / "无.md")})
            missing_raised = False
        except AgentConfigError:
            missing_raised = True
        check("Agent 定义:提示词文件不存在报错", missing_raised)

    # 7.7 运行层：上下文注入 + 生成参数透传 + 轨迹落盘（mock）
    captured: dict = {}

    def capturing_transport(method, url, headers, json_body, stream, timeout=60):
        if url.endswith("/chat/completions"):
            captured["body"] = json_body
            if stream:
                chunk = {"choices": [{"delta": {"content": "注入演示回复"}}]}
                return TransportResponse(status=200, stream_lines=[
                    f"data: {json.dumps(chunk, ensure_ascii=False)}", "data: [DONE]"])
            return TransportResponse(status=200, json_data={
                "choices": [{"message": {"content": "注入演示回复"}}]})
        return TransportResponse(status=404, json_data={})

    demo_reg = AgentRegistry()
    demo_reg.add(AgentDef(id="demo_writer", name="演示写手",
                          system_prompt="你是演示写手。", profile="mock",
                          temperature=0.3, max_tokens=256,
                          output_contract="输出一段纯文本"))
    demo_reg.add(AgentDef(id="demo_checker", name="演示复核员",
                          system_prompt="你是演示复核员。", profile="mock",
                          output_contract="只输出 JSON 复核意见"))
    mock_profile = ApiProfile(name="mock", base_url="https://mock.invalid/v1",
                              default_model="mock-model-1")
    demo_client = OpenAICompatibleClient(mock_profile, transport=capturing_transport)
    demo_runner = AgentRunner(demo_reg, {"mock": demo_client}, skills)
    with tempfile.TemporaryDirectory() as td:
        runs_dir = Path(td) / "proj" / "runs"
        res = demo_runner.run_step(
            "demo_writer", "demo_step", "请写一段话。",
            context={"连续性锁定书": "主角穿红雨衣，场景在雨夜邮局。"},
            trace_dir=runs_dir)
        body = captured.get("body") or {}
        user_content = (body.get("messages") or [{}, {}])[1].get("content", "")
        trace_files = list(runs_dir.glob("run_*.json"))
        trace = json.loads(trace_files[0].read_text(encoding="utf-8")) \
            if trace_files else {}
        check("Agent 运行:上下文注入+参数透传+轨迹落盘",
              "红雨衣" in user_content and "【上下文：连续性锁定书】" in user_content
              and body.get("temperature") == 0.3 and body.get("max_tokens") == 256
              and res["text"] == "注入演示回复"
              and trace.get("status") == "ok"
              and trace.get("agent_id") == "demo_writer"
              and trace.get("model") == "mock-model-1"
              and "duration_ms" in trace
              and (runs_dir / "runs.jsonl").exists(),
              f"temp={body.get('temperature')} trace_status={trace.get('status')}")

    # 7.8 协作机制：顺序交接（下游能收到上游产出与契约）
    seen_prompts: list[str] = []

    def seq_responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        seen_prompts.append(user)
        if "【上游交付】" in user:
            return "下游接续完成。"
        return "上游产出：第一棒文本。"

    seq_client = OpenAICompatibleClient(
        mock_profile, transport=make_mock_transport(responder=seq_responder))
    seq_runner = AgentRunner(demo_reg, {"mock": seq_client}, skills)
    seq = run_sequence(seq_runner, [
        {"agent_id": "demo_writer", "step_id": "seq_1"},
        {"agent_id": "demo_checker", "step_id": "seq_2", "instruction": "请接续处理。"},
    ], initial_input="最初的任务输入")
    check("Agent 协作:顺序交接",
          seq["final_text"] == "下游接续完成。"
          and len(seen_prompts) == 2
          and "上游产出：第一棒文本。" in seen_prompts[1]
          and "输出一段纯文本" in seen_prompts[1],
          f"final={seq['final_text']}")

    # 7.9 协作机制：主从复核（结构化意见被解析出来）
    def review_responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        if "【复核任务】" in user:
            return json.dumps({"verdict": "pass", "issues": [],
                               "summary": "符合全部标准"}, ensure_ascii=False)
        return "被复核的产出文本。"

    rev_client = OpenAICompatibleClient(
        mock_profile, transport=make_mock_transport(responder=review_responder))
    rev_runner = AgentRunner(demo_reg, {"mock": rev_client}, skills)
    reviewed = run_with_review(rev_runner, "demo_writer", "demo_checker",
                               task_prompt="写一段达标文本",
                               criteria="1) 是纯文本；2) 无错别字。")
    check("Agent 协作:主从复核",
          reviewed["output"] == "被复核的产出文本。"
          and reviewed["review"]["verdict"] == "pass"
          and reviewed["review"]["issues"] == []
          and reviewed["review"]["summary"] == "符合全部标准",
          f"review={reviewed['review']}")

    # 8 引擎阶段（本轮新增，单列）：Step6/7/9 本地模块 + Step9 出厂校验
    print("\n-- 引擎阶段：字字动画工程模块（新增自检组）--")
    from core import image_stage, zzdh
    from core.project_view import load_project as _load_zpj
    from core.prompts import render_sections as _render_sections

    # 8.1 资产编号：首次出现顺序 + 每类独立编号 + 道具筛选规则
    reg_demo = {"version": 1, "assets": [
        {"id": "character_1", "type": "character", "name": "甲",
         "description": "角色甲", "state_lock": "不变", "panels": ["S15-001"]},
        {"id": "location_1", "type": "location", "name": "乙地",
         "description": "场景乙", "state_lock": "不变", "panels": ["S15-001"]},
        {"id": "item_1", "type": "item", "name": "单次道具",
         "description": "只出现一组", "state_lock": "不变", "panels": ["S15-001"]},
        {"id": "item_2", "type": "item", "name": "高频道具",
         "description": "出现两组", "state_lock": "不变",
         "panels": ["S15-001", "S15-002"]},
    ]}
    numbered = zzdh.number_assets(reg_demo, ["S15-001", "S15-002"])
    by_name_demo = {a["name"]: a for a in numbered}
    check("引擎:资产编号与道具筛选",
          by_name_demo["甲"]["id"] == 1
          and by_name_demo["单次道具"]["generate_image"] is False
          and by_name_demo["高频道具"]["generate_image"] is True
          and by_name_demo["高频道具"]["id"] == 2
          and by_name_demo["单次道具"]["image"] == "item_images/item_1_1.png",
          f"{[(a['name'], a['id'], a['generate_image']) for a in numbered]}")

    # 8.2 骨架 + Step7 接口 + Step9 组装/校验/打包（临时目录迷你工程跑通）
    from PIL import Image as _PILImage
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        params_demo = {"project_name": "《自检小工程》", "video_model": "MiniMax-H3",
                       "aspect_ratio": "16:9", "shot_seconds": 15,
                       "visual_style": "演示画风",
                       "layout_character": "char-landscape-closeup-triview",
                       "layout_location": "loc-portrait-top-front-reverse",
                       "layout_item": "item-clean-single"}
        zd = base / "zzdh" / "自检小工程"
        bundle = zzdh.create_skeleton(zd, params_demo, numbered,
                                      ["S15-001", "S15-002"])
        vms = json.loads((zd / "video_model_setting.json").read_text(encoding="utf-8"))
        check("引擎:Step6 骨架落盘",
              (zd / "project.db").exists()
              and vms["zzdh_setting"]["model"] == "minimax-h3"
              and vms["zzdh_setting"]["duration"] == "__scene_duration__"
              and bundle["panels"] == ["S15-001", "S15-002"],
              f"model={vms['zzdh_setting']['model']}")

        jobs = image_stage.plan_jobs(numbered, params_demo,
                                     story_pkg_pre.templates_dir / "layouts")
        src = base / "src.png"
        _PILImage.new("RGB", (64, 48), (30, 40, 90)).save(src)
        manifest = image_stage.place_images(
            zd, jobs, image_stage.ReuseImageProvider(
                {"character_1": src, "location_1": src, "item_2": src}))
        check("引擎:Step7 任务排序与复用落位",
              [j["type_en"] for j in jobs] == ["character", "location", "item"]
              and all(m["status"] == "done" for m in manifest)
              and (zd / "character_images" / "character_1_1.png").exists(),
              f"jobs={[j['name'] for j in jobs]}")
        try:
            image_stage.ApiImageProvider().generate(jobs[0], base / "x.png")
            api_blocked, api_kind = False, ""
        except image_stage.ImageGenerationError as e:
            api_blocked, api_kind = True, e.kind
        check("引擎:Step7 生图未配置时分类抛错",
              api_blocked and api_kind == "config", f"kind={api_kind}")

        sections_demo = {
            "subject_definitions": "@甲：角色甲。@乙地：场景乙。@高频道具：出现两组。",
            "summary": "演示组。", "retention_analysis": "全部不变。",
            "detailed_description": "[Shot 1] 0.0-15.0秒： @甲 在 @乙地 拿起 @高频道具 。",
            "overall_soundscape": "无", "non_diegetic_music": "无"}
        sel_all = [by_name_demo[n] for n in ("甲", "乙地", "高频道具")]
        panels_demo = [{
            "gid": gid, "position": i, "inherit_prompt": "演示继承提示词。",
            "video_prompt": _render_sections(sections_demo), "selected": sel_all,
        } for i, gid in enumerate(("S15-001", "S15-002"))]
        written = zzdh.export_project(zd, bundle, panels_demo)
        results = zzdh.validate_project(zd, {
            "panel_count": 2,
            "asset_counts": {"character": 1, "location": 1, "item": 2},
            "selected": {"S15-001": ["甲", "乙地", "高频道具"],
                         "S15-002": ["甲", "乙地", "高频道具"]},
            "shot_seconds": 15.0, "model": "minimax-h3", "aspect_ratio": "16:9"})
        bad = [lbl for ok, lbl in results if not ok]
        view = _load_zpj(zd)
        zip_path = zzdh.package_zip(zd, base / "exports")
        check("引擎:Step9 组装+校验+打包",
              written == 2 and not bad and view.panel_count == 2
              and zip_path.exists(),
              f"written={written} 校验={len(results) - len(bad)}/{len(results)} bad={bad}")

    # 9 审片关口（本轮新增，单列）：导演审片员定义 + 生图前步步设审 + Step7 硬拦截
    print("\n-- 审片关口：导演审片员与生图前拦截（新增自检组）--")
    from core import review_gate
    from core.store import ProjectStore

    gates = review_gate.load_gates(story_pkg_pre.pipeline_def())
    main_gate = next((g for g in gates if g["id"] == "gate_step5_assets"), {})
    check("审片关口:定义加载(6 关/总关拦 Step7)",
          len(gates) == 6 and len(steps) == 9
          and main_gate.get("blocks") == ["step7_images"]
          and all(g.get("reviewer") == "director_reviewer" for g in gates),
          f"gates={[g['id'] for g in gates]}")
    rep_all = reg.validate(known_profiles=set(cfg.profiles.keys()),
                           known_skills={s.name for s in skills.list()})
    gate4_binding = next((g for g in gates
                          if g["id"] == "gate_step4_storyboard"), {})
    check("审片关口:审片员定义与完整度",
          reg.get("director_reviewer") is not None
          and not rep_all["director_reviewer"]["errors"]
          and gate4_binding.get("reviewer") == "director_reviewer",
          f"errors={rep_all['director_reviewer']['errors']}")

    gate4 = next(g for g in gates if g["id"] == "gate_step4_storyboard")
    gate5 = main_gate
    verdict_box = {"v": "needs_fix"}

    def gate_responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        if "【复核任务】" in user:
            if verdict_box["v"] == "pass":
                return json.dumps({"verdict": "pass", "issues": [],
                                   "summary": "自检复核通过"},
                                  ensure_ascii=False)
            return json.dumps(
                {"verdict": "needs_fix",
                 "issues": [{"item": "4.3", "reason": "自检问题",
                             "constraint_fix": "自检约束", "patch": "自检修正"}],
                 "summary": "自检复核不过"}, ensure_ascii=False)
        return "自检待审产物原文。"

    gate_client = OpenAICompatibleClient(
        mock_profile, transport=make_mock_transport(responder=gate_responder))
    gate_runner = AgentRunner(
        reg, {name: gate_client for name in cfg.profiles}, skills)
    with tempfile.TemporaryDirectory() as td:
        gstore = ProjectStore(Path(td) / "gproj")
        rec1 = review_gate.run_gate(gate_runner, gstore, gate4, "自检分镜产物")
        st1 = gstore.load_state()
        check("审片关口:needs_fix 停在关口(awaiting_fix+记录落盘)",
              rec1["verdict"] == "needs_fix"
              and rec1["status"] == "awaiting_fix"
              and st1["gates"]["gate_step4_storyboard"]["status"] == "awaiting_fix"
              and (Path(td) / "gproj" / rec1["review_file"]).exists(),
              f"status={rec1['status']} file={rec1['review_file']}")
        rec5 = review_gate.run_gate(gate_runner, gstore, gate5, "自检全套产物")
        try:
            review_gate.check_step_allowed(gstore, gates, "step7_images")
            blocked = False
        except review_gate.GateBlockedError as e:
            blocked = "审片未过，禁止生图" in str(e)
        st2 = gstore.load_state()
        check("审片关口:Step7 硬拦截(文案+留痕)",
              blocked and len(st2.get("gates_blocked_log") or []) == 1
              and rec5["status"] == "awaiting_fix",
              f"blocked={blocked} log={len(st2.get('gates_blocked_log') or [])}")
        review_gate.run_gate(gate_runner, gstore, gate5, "自检全套产物")
        rec5c = review_gate.run_gate(gate_runner, gstore, gate5, "自检全套产物")
        check("审片关口:复审 2 轮不过升级待用户裁决",
              rec5c["status"] == "pending_user" and rec5c["round"] == 3,
              f"status={rec5c['status']} round={rec5c['round']}")
        review_gate.set_override(gstore, "gate_step5_assets",
                                 by="自检用户", reason="自检 override 通道")
        try:
            review_gate.check_step_allowed(gstore, gates, "step7_images")
            override_ok = True
        except review_gate.GateBlockedError:
            override_ok = False
        check("审片关口:用户 override 放行", override_ok)
    with tempfile.TemporaryDirectory() as td:
        verdict_box["v"] = "pass"
        gstore2 = ProjectStore(Path(td) / "gproj2")
        recp = review_gate.run_gate(gate_runner, gstore2, gate5, "自检全套产物")
        try:
            review_gate.check_step_allowed(gstore2, gates, "step7_images")
            pass_ok = True
        except review_gate.GateBlockedError:
            pass_ok = False
        check("审片关口:pass 后 Step7 放行",
              recp["verdict"] == "pass" and recp["status"] == "passed" and pass_ok,
              f"status={recp['status']}")
    # 分级放行（用户 2026-12-04 裁决②新增）：与 override 必须可区分——
    # override 是带病绕行（status/verdict 冻结），分级放行是口径内正式
    # 流转（status→passed、verdict 原样保留、release.type=graded 留痕，
    # 细节问题转下游落实项待核验）。
    with tempfile.TemporaryDirectory() as td:
        verdict_box["v"] = "needs_fix"
        gstore3 = ProjectStore(Path(td) / "gproj3")
        for _ in range(3):
            recg = review_gate.run_gate(gate_runner, gstore3, gate5,
                                        "自检全套产物")
        entry = review_gate.set_graded_release(
            gstore3, "gate_step5_assets", by="自检用户",
            reason="核心类清零，细节转下游", basis="用户裁决②（自检）",
            transferred_items=["DI-T"])
        try:
            review_gate.check_step_allowed(gstore3, gates, "step7_images")
            graded_ok = True
        except review_gate.GateBlockedError:
            graded_ok = False
        check("审片关口:分级放行(状态转 passed/verdict 保留/与 override 可区分)",
              recg["status"] == "pending_user" and graded_ok
              and entry["status"] == "passed"
              and entry["verdict"] == "needs_fix"
              and (entry.get("release") or {}).get("type") == "graded"
              and (entry.get("release") or {}).get("transferred_items")
              == ["DI-T"]
              and not entry.get("override"),
              f"status={entry['status']} release={entry.get('release')}")
        try:
            review_gate.set_graded_release(
                gstore3, "gate_step5_assets", by="自检用户")
            repeat_blocked = False
        except ValueError:
            repeat_blocked = True
        check("审片关口:分级放行对已 passed 关口拒绝重复调用", repeat_blocked)

    # 9b 下游落实项核验回写（本轮新增）：审片结论自动回写 state.downstream_items
    print("\n-- 下游落实项核验回写（新增自检组）--")
    di_box = {"mode": "verified"}

    def di_responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        if "【复核任务】" in user:
            if di_box["mode"] == "verified":
                return json.dumps(
                    {"verdict": "pass", "issues": [],
                     "summary": "DI-T 已落实，核验通过"}, ensure_ascii=False)
            return json.dumps(
                {"verdict": "needs_fix",
                 "issues": [{"item": "1.1",
                             "reason": "DI-T 未落实：末态没交代清楚",
                             "constraint_fix": "自检约束", "patch": "自检修正"}],
                 "summary": "DI-T 未过，须先修正"}, ensure_ascii=False)
        return "自检待审产物原文。"

    di_client = OpenAICompatibleClient(
        mock_profile, transport=make_mock_transport(responder=di_responder))
    di_runner = AgentRunner(
        reg, {name: di_client for name in cfg.profiles}, skills)

    def _seed_di(store: ProjectStore) -> None:
        st = store.load_state()
        st["downstream_items"] = [{
            "id": "DI-T", "item": "1.1", "description": "自检下游落实项",
            "verify_at": ["gate_step4_storyboard"], "status": "open"}]
        store.save_state(st)

    with tempfile.TemporaryDirectory() as td:
        dstore = ProjectStore(Path(td) / "dproj")
        _seed_di(dstore)
        recd = review_gate.run_gate(di_runner, dstore, gate4, "自检分镜产物")
        di = dstore.load_state()["downstream_items"][0]
        check("落实项回写:正式核验关确认后关闭(verified+凭据)",
              di["status"] == "verified"
              and di.get("verified_by") == recd["review_file"]
              and di["checks"][-1]["result"] == "verified",
              f"status={di['status']} by={di.get('verified_by')}")
    with tempfile.TemporaryDirectory() as td:
        di_box["mode"] = "not_verified"
        dstore2 = ProjectStore(Path(td) / "dproj2")
        _seed_di(dstore2)
        review_gate.run_gate(di_runner, dstore2, gate4, "自检分镜产物")
        di2 = dstore2.load_state()["downstream_items"][0]
        check("落实项回写:判未落实保持 open 并留检查记录",
              di2["status"] == "open"
              and di2["checks"][-1]["result"] == "not_verified",
              f"status={di2['status']} checks={len(di2.get('checks') or [])}")

    # 10 Step7 真实生图（mock transport，不发真实请求、不需要真实密钥）
    print("\n-- Step7 真实生图：ApiImageProvider（mock transport）--")
    import base64 as _b64
    import io as _io
    import os as _os
    from PIL import Image as _Img

    _buf = _io.BytesIO()
    _Img.new("RGB", (24, 16), (200, 120, 40)).save(_buf, format="PNG")
    _png_bytes = _buf.getvalue()
    _png_b64 = _b64.b64encode(_png_bytes).decode()
    _os.environ["SELFTEST_IMG_KEY"] = "sk-selftest-fake"
    img_profile = ApiProfile(
        name="mock_img", base_url="https://img.example.test/v1",
        default_model="gpt-image-2.6",
        key_source={"type": "env", "name": "SELFTEST_IMG_KEY"},
        timeout_seconds=30)
    img_job = {"prompt": "自检生图提示词", "aspect": "16:9", "name": "自检资产"}

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        sent: list = []

        def transport_b64(method, url, headers, json_body, stream, timeout=60):
            sent.append((url, json_body))
            return TransportResponse(status=200, json_data={
                "data": [{"b64_json": _png_b64}]})

        prov = image_stage.ApiImageProvider(img_profile, transport=transport_b64)
        dest = base / "api_images" / "character_1_1.png"
        info = prov.generate(img_job, dest)
        body_sent = sent[0][1] if sent else {}
        check("生图API:b64 响应落盘+请求体口径",
              dest.exists() and info.get("response_form") == "b64_json"
              and info.get("model") == "gpt-image-2.6"
              and info.get("size") == "1536x864"
              and body_sent.get("size") == "1536x864"
              and body_sent.get("model") == "gpt-image-2.6"
              and isinstance(info.get("duration_ms"), int),
              f"model={info.get('model')} size={info.get('size')}")

        def transport_url(method, url, headers, json_body, stream, timeout=60):
            return TransportResponse(status=200, json_data={
                "data": [{"url": "https://img.example.test/pic.png"}]})

        prov_url = image_stage.ApiImageProvider(
            img_profile, transport=transport_url,
            downloader=lambda u, timeout=60: _png_bytes)
        dest2 = base / "api_images" / "location_1_1.png"
        info2 = prov_url.generate({**img_job, "aspect": "9:16"}, dest2)
        check("生图API:url 响应下载落盘",
              dest2.exists() and info2.get("response_form") == "url"
              and info2.get("size") == "864x1536",
              f"size={info2.get('size')} form={info2.get('response_form')}")

        check("生图API:尺寸映射",
              image_stage.size_for_aspect("16:9") == "1536x864"
              and image_stage.size_for_aspect("9:16") == "864x1536"
              and image_stage.size_for_aspect("1:1") == "1024x1024"
              and image_stage.size_for_aspect("4:3") == "1536x1152"
              and image_stage.size_for_aspect(
                  "16:9", {"16:9": "1280x720"}) == "1280x720")

        def err_transport(status, payload):
            def t(method, url, headers, json_body, stream, timeout=60):
                t.calls += 1
                return TransportResponse(status=status, json_data=payload)
            t.calls = 0
            return t

        err_cases = [
            (401, {"error": {"message": "invalid api key"}}, "auth"),
            (402, {"error": {"message": "insufficient balance"}}, "balance"),
            (404, {"error": {"message": "model gpt-image-9 not found"}}, "model"),
            (400, {"error": {"message": "size 9999x9999 is not supported"}}, "size"),
        ]
        kinds_ok, noretry_ok, raw_ok = True, True, True
        for status, payload, want in err_cases:
            t = err_transport(status, payload)
            p = image_stage.ApiImageProvider(img_profile, transport=t)
            try:
                p.generate(img_job, base / "err.png")
                kinds_ok = False
            except image_stage.ImageGenerationError as e:
                kinds_ok = kinds_ok and e.kind == want
                raw_ok = raw_ok and payload["error"]["message"] in str(e)
            noretry_ok = noretry_ok and t.calls == 1
        check("生图API:错误分类+服务端原文上报", kinds_ok and raw_ok,
              "auth/balance/model/size 四类")
        check("生图API:失败不重试(单次调用)", noretry_ok)

        zd = base / "zzdh"
        (zd / "character_images").mkdir(parents=True)
        man = image_stage.place_images(
            zd, [{**img_job, "framework_id": "character_1", "num_id": 1,
                  "type_en": "character", "layout_id": "x",
                  "target_rel": "character_images/character_1_1.png"}],
            image_stage.ApiImageProvider(img_profile, transport=transport_b64))
        m0 = man[0] if man else {}
        check("生图API:place_images 审计字段+缩略图",
              m0.get("status") == "done" and m0.get("provider") == "api"
              and m0.get("model") == "gpt-image-2.6"
              and m0.get("size") == "1536x864"
              and "duration_ms" in m0 and bool(m0.get("thumbnail")),
              f"status={m0.get('status')} model={m0.get('model')}")

    from core.config_loader import AppConfig as _AppConfig
    cfg_reuse = _AppConfig(root=ROOT, app={"app": {"image_provider": "reuse"}},
                           profiles=cfg.profiles, agents_raw=[])
    cfg_api = _AppConfig(root=ROOT, app={"app": {"image_provider": "api",
                                                 "image_profile": "xinnanz_image"}},
                         profiles=cfg.profiles, agents_raw=[])
    sel_ok = isinstance(image_stage.build_provider(cfg_reuse),
                        image_stage.ReuseImageProvider) \
        and isinstance(image_stage.build_provider(cfg_api),
                       image_stage.ApiImageProvider)
    summ = image_stage.image_config_summary(cfg)
    check("生图API:app.yaml 选型 build_provider",
          sel_ok and summ.get("profile") == "xinnanz_image"
          and summ.get("model") == "gpt-image-2.6",
          f"provider={summ.get('provider')} profile={summ.get('profile')}")
    del _os.environ["SELFTEST_IMG_KEY"]

    # 11 工作流包（本轮新增，单列）：引擎/工作流分离
    print("\n-- 工作流包：扫描/校验/导入/跑通（新增自检组）--")
    import zipfile as _zipfile

    known_agents_11 = {a.get("id") for a in cfg.agents_raw}
    known_skills_11 = {s.name for s in skills.list()}
    wf_reg = wf_lib.WorkflowRegistry.scan(
        cfg.workflows_dir, known_agents=known_agents_11,
        known_skills=known_skills_11)
    story_pkg = wf_reg.get("story_shortfilm_v61")
    demo_pkg = wf_reg.get("story_card_demo")
    check("工作流包:扫描到九步包与演示包且校验通过",
          story_pkg is not None and story_pkg.valid
          and demo_pkg is not None and demo_pkg.valid,
          f"ids={wf_reg.ids()} "
          f"errors={story_pkg.errors if story_pkg else 'n/a'}")

    # 九步包迁移等价：9 步 id/绑定、6 关、总关拦截关系与迁移前一致
    mig_steps = [(s["id"], s.get("agent")) for s in story_pkg.steps]
    mig_gates = {g["id"]: g for g in story_pkg.gates}
    check("工作流包:九步包迁移等价(步序/绑定/关口/拦截)",
          [sid for sid, _ in mig_steps] == [
              "step1_analysis", "step2_style", "step3_script",
              "step4_storyboard", "step5_assets", "step6_skeleton",
              "step7_images", "step8_prompts", "step9_package"]
          and dict(mig_steps)["step4_storyboard"] == "storyboard_artist"
          and len(mig_gates) == 6
          and mig_gates["gate_step5_assets"].get("blocks") == ["step7_images"]
          and "禁止生图" in str(
              mig_gates["gate_step5_assets"].get("block_message") or "")
          and story_pkg.template_path("step8_prompts").exists()
          and story_pkg.required_skills == [
              "storyboard_check", "progression_check",
              "registry_check", "prompt_check"],
          f"steps={len(mig_steps)} gates={len(mig_gates)}")

    # 解耦断言：Agent 定义里不再有 steps 字段（绑定只在工作流包侧）
    check("工作流包:Agent 与步骤解耦(无 steps 字段)",
          all(not hasattr(a, "steps") for a in reg.list())
          and all("steps" not in (raw or {}) for raw in cfg.agents_raw),
          "agents.yaml 与 AgentDef 均无 steps")

    # 坏包校验：缺模板 + 未知 Agent + 关口挂错步，三类问题逐项报出
    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "bad_pkg"
        (bad / "templates").mkdir(parents=True)
        (bad / "workflow.yaml").write_text(
            "id: bad_pkg\nname: 坏包\nversion: '1'\n"
            "steps:\n"
            "  - id: s1\n    agent: no_such_agent\n"
            "    template: templates/missing.md\n"
            "gates:\n"
            "  - id: g1\n    after: no_such_step\n"
            "    reviewer: director_reviewer\n    executor: no_such_agent\n",
            encoding="utf-8")
        bad_pkg = wf_lib.load_package(
            bad, known_agents=known_agents_11, known_skills=known_skills_11)
        joined = "\n".join(bad_pkg.errors)
        check("工作流包:坏包字段级报错(模板/Agent/关口引用)",
              not bad_pkg.valid
              and "templates/missing.md" in joined
              and "no_such_agent" in joined
              and "no_such_step" in joined,
              f"errors={len(bad_pkg.errors)}")

    # zip 导入 + 演示包端到端跑通（mock 通道，引擎零改动换包即跑）
    def card_responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        if "【复核任务】" in user:
            return json.dumps({"verdict": "pass", "issues": [],
                               "summary": "自检演示审片通过"},
                              ensure_ascii=False)
        if "润色定稿" in user:
            return "标题：《自检故事卡》\n一句话故事：定稿版。"
        return "标题：《自检故事卡》\n一句话故事：初稿版。"

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        zip_path = base / "story_card_demo.zip"
        src_pkg = ROOT / "workflows" / "story_card_demo"
        with _zipfile.ZipFile(zip_path, "w", _zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(src_pkg.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(src_pkg))
        imported = wf_lib.import_package(
            zip_path, base / "workflows",
            known_agents=known_agents_11, known_skills=known_skills_11)
        imp_clients = {name: OpenAICompatibleClient(
            p, transport=make_mock_transport(responder=card_responder))
            for name, p in cfg.profiles.items()}
        imp_runner = AgentRunner(reg, imp_clients, skills)
        prompts = {}
        for s in imported.steps:
            tp = imported.template_path(str(s["id"]))
            if tp is not None:
                prompts[str(s["id"])] = tp.read_text(encoding="utf-8")
        proj = base / "card_proj"
        state = PipelineRunner(imported.pipeline_def(), imp_runner).run(
            proj, prompts=prompts, resume=False)
        gate_st = (state.get("gates") or {}).get("gate_card_write") or {}
        check("工作流包:zip 导入+演示包跑通(2 步+1 关 pass)",
              imported.valid and imported.id == "story_card_demo"
              and state.get("finished") is True
              and gate_st.get("status") == "passed"
              and (proj / "artifacts" / "card_write.md").exists()
              and (proj / "artifacts" / "card_polish.md").exists(),
              f"finished={state.get('finished')} gate={gate_st.get('status')}")

    # 解析口径：不指定时落到 app.yaml 的默认包
    resolved = wf_lib.resolve_package(
        ROOT, known_agents=known_agents_11, known_skills=known_skills_11)
    check("工作流包:默认解析到 story_shortfilm_v61",
          resolved.id == "story_shortfilm_v61" and resolved.valid,
          f"resolved={resolved.id}")

    # 12 图形界面（GUI v1）：裁决状态机补强、配置/口令、页面冒烟、档案保护
    import os
    import threading
    import urllib.request

    from core import review_gate as rg12
    from core.store import ProjectStore as Store12
    from gui import actions as gui_actions
    from gui import web as gui_web

    with tempfile.TemporaryDirectory() as td12:
        store12 = Store12(Path(td12) / "proj")
        st12 = store12.load_state()
        st12["gates"] = {"g1": {"status": "pending_user",
                                "verdict": "needs_fix", "review_count": 3}}
        store12.save_state(st12)
        entry12 = rg12.set_fix_decision(store12, "g1", by="自检",
                                        note="必须改")
        ok12 = entry12["status"] == "awaiting_fix" \
            and entry12["fix_decision"]["note"] == "必须改" \
            and entry12["verdict"] == "needs_fix"
        try:
            rg12.set_fix_decision(store12, "g1", by="自检")
            ok12 = False
        except ValueError:
            pass
        check("GUI:用户裁决退回修正(pending_user→awaiting_fix+留痕)",
              ok12)

    cfg12 = gui_actions.gui_config(ROOT)
    check("GUI:配置解析默认本地模式",
          cfg12["host"] == "127.0.0.1" and cfg12["port"] == 8765
          and not cfg12["public_bind"] and not cfg12["warn_no_password"],
          f"host={cfg12['host']} port={cfg12['port']}")

    tok12 = gui_actions.session_token("pw-abc")
    check("GUI:口令与会话校验",
          gui_actions.check_password("pw-abc", "pw-abc")
          and not gui_actions.check_password("pw-abc", "nope")
          and gui_actions.verify_session("pw-abc", tok12)
          and not gui_actions.verify_session("pw-abc", "bad-token"))

    with tempfile.TemporaryDirectory() as td12b:
        root12 = Path(td12b)
        (root12 / "config").mkdir(parents=True)
        old_env = os.environ.get("WORKFLOW_GUI_HOST")
        os.environ["WORKFLOW_GUI_HOST"] = "0.0.0.0"
        try:
            c_pub = gui_actions.gui_config(root12)
            (root12 / "config" / "gui_password.txt").write_text(
                "pw-file\n", encoding="utf-8")
            c_pw = gui_actions.gui_config(root12)
        finally:
            if old_env is None:
                os.environ.pop("WORKFLOW_GUI_HOST", None)
            else:
                os.environ["WORKFLOW_GUI_HOST"] = old_env
        check("GUI:对外监听无口令警告/口令文件生效",
              c_pub["public_bind"] and c_pub["warn_no_password"]
              and c_pw["password"] == "pw-file"
              and c_pw["password_source"] == "file"
              and not c_pw["warn_no_password"])

    srv12, _h12, _p12 = gui_web.make_server(ROOT, "127.0.0.1", 0)
    port12 = srv12.server_address[1]
    th12 = threading.Thread(target=srv12.serve_forever, daemon=True)
    th12.start()
    try:
        def _get12(path):
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port12}" + path,
                    timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")

        s1, b1 = _get12("/projects")
        s2, b2 = _get12("/workflows")
        s3, b3 = _get12("/settings")
        s4, b4 = _get12("/platform")
        ok12b = s1 == 200 and "把星星放回去-真跑测试" in b1 \
            and s2 == 200 and "story_card_demo" in b2 \
            and s3 == 200 and "密钥" in b3 \
            and "<h2>API 配置档</h2>" not in b3 \
            and s4 == 200 and "导演审片员" in b4 and "分镜师" in b4 \
            and "xinnanz" in b4
    finally:
        srv12.shutdown()
        srv12.server_close()
    check("GUI:页面冒烟(项目/工作流包/设置/平台 200 且含真实数据)", ok12b)

    # 平台页 Agent 启停：纯文本变换（不落盘真文件）——停用插入 enabled 行、
    # 启用删行、一轮往返与原文逐字一致；变换后整表过字段级校验且值落位。
    import yaml as _yaml12

    _agents_text12 = (ROOT / "config" / "agents.yaml").read_text(
        encoding="utf-8")
    try:
        _off12 = gui_actions._set_enabled_in_yaml(
            _agents_text12, "screenwriter", False)
        _raw12 = (_yaml12.safe_load(_off12) or {}).get("agents") or []
        _rec12 = next(a for a in _raw12 if a.get("id") == "screenwriter")
        _errs12: list = []
        for _i, _d in enumerate(_raw12):
            _errs12.extend(validate_agent_dict(_d, label=f"agents[{_i}]"))
        _back12 = gui_actions._set_enabled_in_yaml(
            _off12, "screenwriter", True)
        ok12c = _rec12.get("enabled") is False and not _errs12 \
            and _back12 == _agents_text12
    except Exception as _e12:  # 变换异常如实记失败，不吞
        ok12c = False
        print("   启停变换异常：", _e12)
    check("GUI:平台页Agent启停变换(停用落位/启用字节还原/整表校验)", ok12c)

    ok_run, msg_run = gui_actions.RUNS.start(
        ROOT, "把星星放回去-真跑测试", mock=True)
    ok_gate, msg_gate = gui_actions.gate_action(
        ROOT, "把星星放回去-真跑测试", "gate_step1_analysis",
        "override", {"by": "自检", "reason": "x"})
    check("GUI:真跑档案只读保护(运行与裁决被拒)",
          not ok_run and "只读" in msg_run
          and not ok_gate and "只读" in msg_gate)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n自检完成：{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
