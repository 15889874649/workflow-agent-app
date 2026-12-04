#!/usr/bin/env python3
"""引擎阶段运行器：Step6 骨架 / Step7 生图落位 / Step8 全量提示词 / Step9 导出。

这四步里 Step6/7/9 是纯本地代码步（旧应用同款定位），Step8 是推理步：
走框架 AgentRunner 通道执行（留轨迹），产物经 core/prompts.py 装配器组装后
逐组过 prompt_check。无真实 API 密钥时，推理本体由项目目录下的
step8_model_outputs.json 提供原始回复（mock transport 按组号回放），
组装与过闸逻辑与接真实 API 时完全一致。

用法：
    python3 business/run_engine.py <项目目录> <step6|step7|step8|step9|all>

注意：按 6→7→8→9 顺序执行；step6 会按骨架重置工程目录（project.db 回到空库），
重跑 step6 后必须重跑 step7（图片落位）与 step9（入库）。
每步结果都会写回项目 state.json 并在 audit/audit_log.md 追加一段记录。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import image_stage, prompts as prompt_lib, review_gate, zzdh  # noqa: E402
from core import workflows as wf_lib                               # noqa: E402
from core.agent import AgentRegistry, AgentRunner                  # noqa: E402
from core.api_client import OpenAICompatibleClient, make_mock_transport  # noqa: E402
from core.config_loader import load_config                         # noqa: E402
from core.skills import SkillRegistry                              # noqa: E402
from core.store import ProjectStore                                # noqa: E402

ZZDH_SUBDIR = "zzdh"
BUNDLE_FILE = "zzdh_bundle.json"


def package_of(project_dir: Path):
    """本项目所属的工作流包（项目 state 记录 > app.yaml 默认包）。"""
    cfg = load_config(ROOT)
    skills = SkillRegistry.load(ROOT / "skills")
    return wf_lib.resolve_package(
        ROOT, project_dir=project_dir,
        known_agents={a.get("id") for a in cfg.agents_raw},
        known_skills={s.name for s in skills.list()})


# ---------- 通用小工具 ----------

def load_project(project_dir: Path) -> tuple[ProjectStore, dict, dict, list]:
    store = ProjectStore(project_dir)
    state = store.load_state()
    params = state.get("params") or store.read_json("params.json") or {}
    registry = store.load_registry()
    if registry is None:
        raise SystemExit("缺 asset_registry.json（Step5 未定稿）")
    sb = store.read_json("artifacts/step4_storyboard.json") or {}
    groups = sb.get("groups") or []
    if not groups:
        raise SystemExit("缺 artifacts/step4_storyboard.json（Step4 未完成）")
    return store, params, registry, groups


def zzdh_dir_of(store: ProjectStore, params: dict) -> Path:
    return store.project_dir / ZZDH_SUBDIR / zzdh.project_folder_name(
        params.get("project_name", ""))


def load_bundle(store: ProjectStore) -> dict:
    bundle = store.read_json(BUNDLE_FILE)
    if bundle is None:
        raise SystemExit(f"缺 {BUNDLE_FILE}（Step6 未运行）")
    return bundle


def mark_step(store: ProjectStore, step_id: str, entry: dict) -> None:
    state = store.load_state()
    state.setdefault("steps", {})[step_id] = entry
    store.save_state(state)


def audit(store: ProjectStore, text: str) -> None:
    log = store.project_dir / "audit" / "audit_log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(text.rstrip() + "\n")


# ---------- Step6：工程骨架 ----------

def run_step6(project_dir: Path) -> dict:
    store, params, registry, groups = load_project(project_dir)
    group_ids = [g["gid"] for g in groups]
    numbered = zzdh.number_assets(registry, group_ids)
    target = zzdh_dir_of(store, params)
    bundle = zzdh.create_skeleton(target, params, numbered, group_ids)
    store.write_json(BUNDLE_FILE, bundle)
    store.write_artifact("step6_skeleton", zzdh.render_bundle_md(bundle))
    mark_step(store, "step6_skeleton", {
        "status": "done", "version": 1,
        "note": f"骨架落盘于 {ZZDH_SUBDIR}/{target.name}/（骨架源：框架 resources/工程骨架）",
        "assets_numbered": len(numbered), "finished_at": int(time.time()),
    })
    audit(store, f"\n## Step6 工程骨架（引擎轮）\n"
                 f"- 资产编号 {len(numbered)} 条（按首次出现顺序、每类独立编号），"
                 f"工程目录 {ZZDH_SUBDIR}/{target.name}/，video_model_setting 已按参数写入"
                 f"（model={bundle['video_model']}、aspect={bundle['aspect_ratio']}）。")
    print(f"[step6] 骨架完成：{target}，资产编号 {len(numbered)} 条")
    return bundle


# ---------- Step7：生图接口 + 既有图落位 ----------

def run_step7(project_dir: Path) -> list:
    store, params, _registry, _groups = load_project(project_dir)
    # 审片关口硬拦截（用户 2026-12-04 定）：生图要花真钱，生图前总关
    # （gate_step5_assets）未 pass 且无用户 override 时，Step7 拒绝运行。
    # 拦截事件由 check_step_allowed 留痕到 state.gates_blocked_log 与
    # audit/audit_log.md；从未审过片的项目同样拦下（先审后生图）。
    pkg = package_of(project_dir)
    gates = review_gate.load_gates(pkg.pipeline_def())
    try:
        review_gate.check_step_allowed(store, gates, "step7_images")
    except review_gate.GateBlockedError as e:
        print(f"[step7] 被审片关口拦截：{e}")
        raise SystemExit(str(e))
    bundle = load_bundle(store)
    target = zzdh_dir_of(store, params)
    jobs = image_stage.plan_jobs(bundle["assets"], params,
                                 pkg.templates_dir / "layouts")

    # 生图来源由 app.yaml 的 image_provider 选型：reuse=复用既有图片（默认）；
    # api=真实生图 API（image_profile 指定配置档，按张计费）。
    app_cfg = load_config(ROOT)
    if image_stage.provider_kind(app_cfg) == "api":
        provider = image_stage.build_provider(app_cfg)
        mode_label = "api（真实生图 API）"
        src_note = ("真实生图 API 生成，逐张模型/尺寸/耗时/响应形态"
                    "见 artifacts/step7_images.json")
    else:
        src_cfg_path = store.project_dir / "step7_sources.json"
        if not src_cfg_path.exists():
            raise SystemExit("缺 step7_sources.json：当前 image_provider=reuse，"
                             "请提供复用映射；或把 app.yaml 的 image_provider "
                             "改为 api 走真实生图")
        src_cfg = json.loads(src_cfg_path.read_text(encoding="utf-8"))
        mapping = {k: (store.project_dir / v if not Path(v).is_absolute() else Path(v))
                   for k, v in (src_cfg.get("mapping") or {}).items()}
        provider = image_stage.ReuseImageProvider(mapping)
        mode_label = "reuse（既有图片复用）"
        src_note = src_cfg.get("note", "")
    manifest = image_stage.place_images(target, jobs, provider)

    by_fw = {m["framework_id"]: m for m in manifest}
    for a in bundle["assets"]:
        m = by_fw.get(a.get("framework_id"))
        if m and m["status"] == "done":
            a["image_status"] = f"已落位（{m.get('note') or m.get('source', '')}）"
    store.write_json(BUNDLE_FILE, bundle)
    store.write_json("artifacts/step7_images.json",
                     {"jobs": manifest, "source_note": src_note})
    failed = [m for m in manifest if m["status"] != "done"]
    mark_step(store, "step7_images", {
        "status": "done" if not failed else "failed", "version": 1,
        "mode": mode_label,
        "placed": sum(1 for m in manifest if m["status"] == "done"),
        "failed": [m["name"] for m in failed],
        "note": src_note, "finished_at": int(time.time()),
    })
    audit(store, f"\n## Step7 生图落位\n"
                 f"- 接口：core/image_stage.plan_jobs 按 角色→场景→道具 排出 "
                 f"{len(jobs)} 个任务（版式取自项目参数）；落位 "
                 f"{sum(1 for m in manifest if m['status'] == 'done')}/{len(manifest)}"
                 f"（模式：{mode_label}）。\n"
                 f"- 来源如实标注：{src_note}")
    print(f"[step7] 落位 {sum(1 for m in manifest if m['status'] == 'done')}"
          f"/{len(manifest)}（模式：{mode_label}）")
    if failed:
        raise SystemExit(f"Step7 有落位失败：{failed}")
    return manifest


# ---------- Step8：全量提示词 ----------

def _selected_for_group(registry: dict, group: dict) -> tuple[list[str], list[str]]:
    """按组分镜名单定 selected：顺序 角色（组内序）→ 场景 → 道具（与试装配样例一致）。"""
    by_name = {a["name"]: a for a in registry.get("assets", [])}
    names: list[str] = []
    names += [str(x) for x in (group.get("characters") or [])]
    if group.get("location"):
        names.append(str(group["location"]))
    names += [str(x) for x in (group.get("items") or [])]
    ids = []
    for n in names:
        a = by_name.get(n)
        if a is None:
            raise SystemExit(f"分镜组 {group.get('gid')} 的资产「{n}」不在注册表里")
        ids.append(a["id"])
    return ids, names


def _parse_model_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型回复里找不到 JSON 对象")
    return json.loads(text[start:end + 1])


def run_step8(project_dir: Path) -> dict:
    store, params, registry, groups = load_project(project_dir)
    outputs_path = store.project_dir / "step8_model_outputs.json"
    if not outputs_path.exists():
        raise SystemExit("缺 step8_model_outputs.json（离线运行的模型原始回复）")
    outputs = json.loads(outputs_path.read_text(encoding="utf-8"))
    globals_ = outputs.get("globals") or {}
    replies: dict[str, str] = {
        gid: json.dumps(g, ensure_ascii=False)
        for gid, g in (outputs.get("groups") or {}).items()}

    def responder(messages):
        user = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user"), "")
        for gid, reply in replies.items():
            if gid in user:
                return reply
        return None

    cfg = load_config(ROOT)
    skills = SkillRegistry.load(ROOT / "skills")
    agents = AgentRegistry.from_config(
        cfg.agents_raw, known_profiles=set(cfg.profiles.keys()),
        known_skills={s.name for s in skills.list()})
    transport = make_mock_transport(responder=responder)
    clients = {name: OpenAICompatibleClient(p, transport=transport)
               for name, p in cfg.profiles.items()}
    runner = AgentRunner(agents, clients, skills)

    template = package_of(project_dir).template_path(
        "step8_prompts").read_text(encoding="utf-8")
    bible = store.project_dir / "continuity_bible.md"
    bible_text = bible.read_text(encoding="utf-8") if bible.exists() else ""

    out_groups: list[dict] = []
    gate_results: dict[str, Any] = {}
    for group in groups:
        gid = group["gid"]
        selected_ids, selected_names = _selected_for_group(registry, group)
        prompt = (
            f"{template}\n\n【本组分镜（Step4 定稿）】\n"
            f"{json.dumps(group, ensure_ascii=False, indent=2)}\n\n"
            "请只输出一个 JSON 对象（不要输出其它文字），字段：summary、"
            "retention_analysis、detailed_description、overall_soundscape、"
            "non_diegetic_music、state_start、state_end。"
            "subject_definitions 与参考提示词由程序从注册表回填，你不要写。")
        # skill_names=[]：prompt_check 需要 {text, sections, selected} 专用
        # payload，AgentRunner 的通用 skill 通道给不了，下面的显式过闸才是正口径
        # （试装配样例同此口径）。轨迹仍由 run_step 落盘。
        result = runner.run_step(
            agent_id="storyboard_artist", step_id="step8_prompts", prompt=prompt,
            skill_names=[],
            context={"连续性锁定书": bible_text,
                     "资产注册表": json.dumps(registry, ensure_ascii=False)},
            trace_dir=store.runs_dir)
        model = _parse_model_json(result["text"])
        sections = {
            "subject_definitions": prompt_lib.build_subject_definitions(
                registry, selected_ids),
            "summary": model["summary"],
            "retention_analysis": model["retention_analysis"],
            "detailed_description": model["detailed_description"],
            "overall_soundscape": model["overall_soundscape"],
            "non_diegetic_music": model["non_diegetic_music"],
        }
        inherit = (f"{globals_.get('lock_text', '')}"
                   f"本组起始状态：{model['state_start']}；"
                   f"本组结束状态：{model['state_end']}。")
        text = prompt_lib.assemble_prompt(
            reference_prompt=prompt_lib.build_reference_prompt(
                registry, selected_ids),
            prefix=globals_.get("prefix", ""), inherit_prompt=inherit,
            sections=sections, suffix=globals_.get("suffix", ""))
        gate = skills.call("prompt_check", {
            "text": text, "sections": sections, "selected": selected_names})
        gate_result = gate.get("result") or {}
        gate_results[gid] = gate_result
        out_groups.append({
            "gid": gid, "selected_ids": selected_ids, "selected": selected_names,
            "sections": sections, "inherit_prompt": inherit, "text": text,
            "gate": {"ok": bool(gate_result.get("ok")),
                     "summary": gate_result.get("summary", ""),
                     "stats": gate_result.get("stats", {})},
        })
        print(f"[step8] {gid} prompt_check ok={gate_result.get('ok')} :: "
              f"{gate_result.get('summary', '')}")

    payload = {"globals": globals_, "groups": out_groups}
    store.write_json("artifacts/step8_prompts.json", payload)
    md_lines = ["# Step8 全量提示词", ""]
    for g in out_groups:
        md_lines += [f"## {g['gid']}（selected：{'、'.join(g['selected'])}）", "",
                     "```", g["text"], "```", ""]
    store.write_artifact("step8_prompts", "\n".join(md_lines))
    gate_dir = store.project_dir / "audit" / "gate_results"
    gate_dir.mkdir(parents=True, exist_ok=True)
    (gate_dir / "step8_full.json").write_text(json.dumps(
        {"tag": "step8_full", "gates": {"prompt_check": gate_results}},
        ensure_ascii=False, indent=2), encoding="utf-8")

    all_ok = all(g["gate"]["ok"] for g in out_groups)
    # 与试装配样例的一致性核对（S15-001 应逐字一致：同 globals、同四节内容）
    sample_note = ""
    sample_path = store.artifacts_dir / "step8_sample_prompt.json"
    if sample_path.exists():
        sample = json.loads(sample_path.read_text(encoding="utf-8"))
        mine = next((g for g in out_groups if g["gid"] == sample.get("group")), None)
        if mine is not None:
            same = mine["text"] == sample.get("text")
            sample_note = ("S15-001 与试装配样例逐字一致" if same
                           else "S15-001 与试装配样例文本不一致（见产物比对）")
            print(f"[step8] {sample_note}")
    mark_step(store, "step8_prompts", {
        "status": "done" if all_ok else "failed", "version": 1,
        "groups": [g["gid"] for g in out_groups],
        "gates": {"prompt_check":
                  {g["gid"]: ("pass" if g["gate"]["ok"] else "fail")
                   for g in out_groups}},
        "note": sample_note, "finished_at": int(time.time()),
    })
    audit(store, f"\n## Step8 全量提示词（引擎轮）\n"
                 f"- 全部 {len(out_groups)} 组经 AgentRunner 通道生成（轨迹在 runs/），"
                 f"装配器组装后逐组过 prompt_check："
                 f"{'全过' if all_ok else '有未过组，见 audit/gate_results/step8_full.json'}。\n"
                 f"- {sample_note}")
    if not all_ok:
        raise SystemExit("Step8 有组未过 prompt_check，见 audit/gate_results/step8_full.json")
    return payload


# ---------- Step9：组装导出 + 校验 + 打包 ----------

def run_step9(project_dir: Path) -> dict:
    store, params, _registry, _groups = load_project(project_dir)
    bundle = load_bundle(store)
    target = zzdh_dir_of(store, params)
    step8 = store.read_json("artifacts/step8_prompts.json")
    if step8 is None:
        raise SystemExit("缺 artifacts/step8_prompts.json（Step8 未完成）")
    globals_ = step8.get("globals") or {}
    by_fw = {a.get("framework_id"): a for a in bundle["assets"]}
    by_gid = {g["gid"]: g for g in step8.get("groups") or []}

    panels = []
    for pos, gid in enumerate(bundle["panels"]):
        g = by_gid.get(gid)
        if g is None:
            raise SystemExit(f"Step8 产物缺组 {gid}")
        selected = [by_fw[fid] for fid in g["selected_ids"]]
        # 映射口径见 core/zzdh.py 模块说明：video_prompt 只装六节主体；
        # inherit_prompt 头部带画风前缀与避雷后缀，再接连续性继承段。
        inherit_export = (f"{globals_.get('prefix', '')}，"
                          f"{globals_.get('suffix', '')}\n\n{g['inherit_prompt']}")
        panels.append({
            "gid": gid, "position": pos,
            "inherit_prompt": inherit_export,
            "video_prompt": prompt_lib.render_sections(g["sections"]),
            "selected": selected,
        })
    written = zzdh.export_project(target, bundle, panels)

    expected = {
        "panel_count": len(bundle["panels"]),
        "asset_counts": {t: sum(1 for a in bundle["assets"] if a["type_en"] == t)
                         for t in ("character", "location", "item")},
        "selected": {g["gid"]: g["selected"] for g in step8.get("groups") or []},
        "shot_seconds": float(params.get("shot_seconds") or 15),
        "model": zzdh.normalize_model(params.get("video_model", "")),
        "aspect_ratio": params.get("aspect_ratio", "16:9"),
    }
    results = zzdh.validate_project(target, expected)
    failed = [label for ok, label in results if not ok]

    gate_dir = store.project_dir / "audit" / "gate_results"
    gate_dir.mkdir(parents=True, exist_ok=True)
    (gate_dir / "step9_validation.json").write_text(json.dumps(
        {"tag": "step9_validation",
         "checks": [{"ok": ok, "label": label} for ok, label in results],
         "passed": len(results) - len(failed), "total": len(results)},
        ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"# Step9 出厂校验清单 · {bundle['project_name']}", "",
             f"- 入库分镜：{written}/{len(bundle['panels'])}",
             f"- 校验：{len(results) - len(failed)}/{len(results)} 项通过", ""]
    lines += [f"- {'✓' if ok else '✗'} {label}" for ok, label in results]
    (store.project_dir / "audit" / "step9_validation.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    for ok, label in results:
        print(f"  {'✓' if ok else '✗'} {label}")

    zip_path = None
    if not failed:
        zip_path = zzdh.package_zip(target, store.project_dir / "exports")
        print(f"[step9] 工程包：{zip_path}")
    mark_step(store, "step9_package", {
        "status": "done" if not failed else "failed", "version": 1,
        "panels_written": written,
        "validation": f"{len(results) - len(failed)}/{len(results)} 通过",
        "zip": str(zip_path) if zip_path else None,
        "finished_at": int(time.time()),
    })
    audit(store, f"\n## Step9 导出（引擎轮）\n"
                 f"- 组装逻辑移植自 zizi-convert 已验证路径（core/zzdh.py）；"
                 f"入库 {written} 组，校验 {len(results) - len(failed)}/{len(results)} 通过"
                 f"（明细 audit/step9_validation.md）。\n"
                 f"- 工程包：{zip_path}")
    if failed:
        raise SystemExit(f"Step9 校验未全过：{failed}")
    return {"written": written, "results": results, "zip": zip_path}


STEPS = {"step6": run_step6, "step7": run_step7,
         "step8": run_step8, "step9": run_step9}


def main() -> int:
    project_dir = Path(sys.argv[1])
    which = sys.argv[2] if len(sys.argv) > 2 else "all"
    todo = list(STEPS) if which == "all" else [which]
    for name in todo:
        STEPS[name](project_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
