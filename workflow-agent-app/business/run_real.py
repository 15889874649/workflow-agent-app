#!/usr/bin/env python3
"""真跑驱动：用真实 API 端到端跑一遍完整九步（推理 + 生图都走真实通道）。

与离线驱动（run_engine.py / run_review.py 的回放口径）的区别：本驱动构造
的是**真实 transport**（core.api_client.default_transport），所有 Agent 调用
都真实打到配置档的 API 上；Step8 不读 step8_model_outputs.json，Step7 走
ApiImageProvider 真出图（运行前把 app.yaml 的 image_provider 临时切到 api，
跑完恢复）。

成本纪律（余额敏感）：
- 自带 usage 捕获 transport：每次 HTTP 调用都把 API 返回的 usage
  （prompt/completion tokens）连同当前阶段标签记进 <项目>/usage_log.jsonl，
  并累计内存清单，结束时写 usage_summary.json。
- 余额熔断：响应 HTTP 402 或响应体含余额不足类关键词时抛 BalanceError，
  整轮立即停在当前步，不用任何离线内容补完。
- 审片关 fix 轮上限：与框架 review_gate.MAX_REVIEWS 对齐（初审 1 + 复审 2），
  每轮复审前先按上一轮意见定向修正；第 3 次仍不过升级 pending_user 并停轮
  上报，不 override（override 是用户动作，本驱动无权执行）。

用法：
    python3 business/run_real.py <项目目录>
已 done 的步会跳过（断点续跑口径与 PipelineRunner 一致），便于熔断后排查。
"""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import image_stage, prompts as prompt_lib, review_gate  # noqa: E402
from core import store as store_mod                               # noqa: E402
from core import workflows as wf_lib                              # noqa: E402
from core import zzdh                                             # noqa: E402
from core.agent import AgentRegistry, AgentRunner                 # noqa: E402
from core.api_client import OpenAICompatibleClient, default_transport  # noqa: E402
from core.config_loader import load_config                        # noqa: E402
from core.pipeline import write_project_params                    # noqa: E402
from core.skills import SkillRegistry                             # noqa: E402
from core.store import ProjectStore                               # noqa: E402

import run_engine as engine  # noqa: E402  （同目录脚本：Step6/7/9 本地步 + 工具函数）


# ================= 余额熔断 + usage 捕获 =================

class BalanceError(RuntimeError):
    """余额不足类错误：整轮立即停，不许用离线内容补完。"""


_BALANCE_WORDS = ("insufficient", "balance", "余额", "欠费", "额度不足",
                  "arrears", "no_available_balance", "billing")


class UsageTracker:
    """捕获每次真实 HTTP 调用的 usage，并按阶段标签累计。"""

    def __init__(self, project_dir: Path):
        self.records: list[dict[str, Any]] = []
        self.label = "init"
        self.log_path = project_dir / "usage_log.jsonl"

    def add(self, rec: dict[str, Any]) -> None:
        rec = {"label": self.label, "at": int(time.time()), **rec}
        self.records.append(rec)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def totals(self) -> dict[str, Any]:
        per_label: dict[str, dict[str, int]] = {}
        tot = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
               "total_tokens": 0, "calls_without_usage": 0}
        for r in self.records:
            lab = per_label.setdefault(r["label"], {
                "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "calls_without_usage": 0})
            for bucket in (lab, tot):
                bucket["calls"] += 1
                if r.get("usage"):
                    bucket["prompt_tokens"] += r["usage"].get("prompt_tokens", 0)
                    bucket["completion_tokens"] += r["usage"].get(
                        "completion_tokens", 0)
                    bucket["total_tokens"] += r["usage"].get("total_tokens", 0)
                else:
                    bucket["calls_without_usage"] += 1
        return {"per_label": per_label, "total": tot}


def make_tracked_transport(tracker: UsageTracker):
    """包装 default_transport：注入 include_usage、提取 usage、余额熔断。"""

    def _scan_body_for_balance(text: str) -> bool:
        low = text.lower()
        return any(w in low for w in _BALANCE_WORDS)

    def transport(method, url, headers, json_body, stream, timeout=60):
        # 真跑实测：该中转对 Python-urllib 默认 UA 直接回 502（curl UA 正常），
        # 框架默认通道（urllib 降级）会被全灭，故在 transport 层补 UA。
        headers = dict(headers or {})
        headers.setdefault("User-Agent", "curl/8.5.0")
        body = json_body
        if stream and isinstance(body, dict) and url.endswith("/chat/completions"):
            body = dict(body)
            body.setdefault("stream_options", {"include_usage": True})
        t0 = time.perf_counter()
        resp = default_transport(method, url, headers, body, stream,
                                 timeout=timeout)
        ms = int((time.perf_counter() - t0) * 1000)
        usage = None
        raw_text = ""
        if resp.json_data is not None:
            raw_text = json.dumps(resp.json_data, ensure_ascii=False)
            u = resp.json_data.get("usage")
            if isinstance(u, dict):
                usage = {k: int(u.get(k, 0) or 0) for k in
                         ("prompt_tokens", "completion_tokens", "total_tokens")}
        if resp.stream_lines:
            raw_text = "\n".join(resp.stream_lines)
            for line in resp.stream_lines:
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    continue
                try:
                    chunk = json.loads(payload)
                except Exception:
                    continue
                u = chunk.get("usage")
                if isinstance(u, dict) and u:
                    usage = {k: int(u.get(k, 0) or 0) for k in
                             ("prompt_tokens", "completion_tokens",
                              "total_tokens")}
        is_chat = url.endswith("/chat/completions")
        if is_chat:
            tracker.add({"kind": "chat", "stream": bool(stream),
                         "status": resp.status, "usage": usage,
                         "duration_ms": ms})
        if resp.status == 402 or (resp.status >= 400
                                  and _scan_body_for_balance(raw_text)):
            raise BalanceError(
                f"疑似余额不足（HTTP {resp.status}）：{raw_text[:300]}")
        return resp

    return transport


# ================= 通用小工具 =================

def audit(store: ProjectStore, text: str) -> None:
    log = store.project_dir / "audit" / "audit_log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(text.rstrip() + "\n")


def mark_step(store: ProjectStore, step_id: str, name: str, agent: str,
              status: str, **extra: Any) -> None:
    state = store.load_state()
    entry = {"name": name, "agent": agent, "status": status,
             "finished_at": int(time.time()), **extra}
    state.setdefault("steps", {})[step_id] = entry
    store.save_state(state)


def step_done(store: ProjectStore, step_id: str) -> bool:
    return (store.load_state().get("steps", {}).get(step_id) or {}
            ).get("status") == "done"


def parse_json_obj(text: str) -> dict:
    return engine._parse_model_json(text)


def load_run_review_module():
    spec = importlib.util.spec_from_file_location(
        "run_review", ROOT / "business" / "run_review.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class StopRun(RuntimeError):
    """非余额类停轮（如审片两轮不过、机械闸修正后仍不过）：停在当前步如实上报。"""


# ================= 主驱动 =================

class RealRun:
    def __init__(self, project_dir: Path):
        self.project_dir = project_dir
        self.store = ProjectStore(project_dir)
        self.tracker = UsageTracker(project_dir)
        cfg = load_config(ROOT)
        self.cfg = cfg
        self.skills = SkillRegistry.load(ROOT / "skills")
        self.agents = AgentRegistry.from_config(
            cfg.agents_raw, known_profiles=set(cfg.profiles.keys()),
            known_skills={s.name for s in self.skills.list()})
        transport = make_tracked_transport(self.tracker)
        clients = {}
        for name, p in cfg.profiles.items():
            prof = p
            if name == "xinnanz":
                # 驱动层单独放宽超时（共享配置不动）：长产物生成慢，
                # 60 秒容易触发流式失败→非流式重打的双倍计费。
                prof = dataclasses.replace(p, timeout_seconds=300.0)
            clients[name] = OpenAICompatibleClient(prof, transport=transport)
        self.runner = AgentRunner(self.agents, clients, self.skills)
        # 工作流包：步骤顺序、关口、模板全部从包里解析（项目 state 记录的
        # workflow_id 优先，其次 app.yaml 默认包）。本驱动实现的是该包的
        # 步骤逻辑，流程结构本身以包清单为准。
        self.pkg = wf_lib.resolve_package(
            ROOT, project_dir=project_dir,
            known_agents=set(self.agents.ids()),
            known_skills={s.name for s in self.skills.list()})
        self.gates = review_gate.load_gates(self.pkg.pipeline_def())
        self.run_review = load_run_review_module()
        self.timings: dict[str, int] = {}

    # ---------- 工作流包资源 ----------
    def template(self, step_id: str) -> str:
        """某步的生成模板全文（从工作流包内解析）。"""
        path = self.pkg.template_path(step_id)
        if path is None:
            raise StopRun(f"工作流包 {self.pkg.id} 的步骤 {step_id} 未声明模板")
        return path.read_text(encoding="utf-8")

    def package_file(self, rel: str) -> str:
        """工作流包内任意资源文件的全文（如画风、分镜模板）。"""
        return self.pkg.path(rel).read_text(encoding="utf-8")

    def style_text(self) -> str:
        params = self.store.load_state().get("params") or {}
        style = params.get("visual_style") or "日系动画电影风"
        return self.package_file(f"templates/styles/{style}.md")

    # ---------- 基础设施 ----------
    def timed(self, label: str, fn):
        self.tracker.label = label
        t0 = time.perf_counter()
        try:
            return fn()
        finally:
            self.timings[label] = int((time.perf_counter() - t0) * 1000)

    def call(self, agent_id: str, step_id: str, prompt: str,
             context: dict[str, str] | None = None,
             min_chars: int = 20) -> str:
        """真实调用 + 产物非空校验。

        真跑实测教训：中转的流式响应偶发只回空白（HTTP 200、内容 ~1 字符），
        框架不校验产物非空，空产物会一路流进审片关造成误判链。故在驱动层
        校验：正文短于 min_chars 视为本次生成失败，重试（最多 3 次）。
        """
        last = ""
        for attempt in range(3):
            result = self.runner.run_step(
                agent_id=agent_id, step_id=step_id, prompt=prompt,
                skill_names=[], context=context,
                trace_dir=self.store.runs_dir)
            last = result["text"] or ""
            if len(last.strip()) >= min_chars:
                return last
            print(f"[call] {agent_id}/{step_id} 第 {attempt + 1} 次返回过短"
                  f"（{len(last.strip())} 字符），重试")
        raise StopRun(f"{agent_id}/{step_id} 连续 3 次返回过短产物"
                      f"（最后一次 {len(last.strip())} 字符），停轮上报")

    def gate_by_id(self, gate_id: str) -> dict:
        for g in self.gates:
            if g["id"] == gate_id:
                return g
        raise KeyError(gate_id)

    def gate_passed(self, gate_id: str) -> bool:
        gs = (self.store.load_state().get("gates") or {}).get(gate_id) or {}
        return gs.get("status") == review_gate.STATUS_PASSED

    # ---------- 审片关（修正-复审循环，与 review_gate.MAX_REVIEWS 对齐） ----------
    def _last_review_issues(self, gate_id: str) -> list:
        gs = (self.store.load_state().get("gates") or {}).get(gate_id) or {}
        rel = gs.get("review_file")
        if rel:
            rec = self.store.read_json(rel)
            if isinstance(rec, dict):
                return rec.get("issues") or []
        return []

    def run_gate_guarded(self, gate_id: str, fix_fn=None) -> dict:
        """跑一道审片关：needs_fix → 定向修正 → 复审，循环至 pass 或达上限。

        上限与框架 review_gate.MAX_REVIEWS 对齐：初审 1 + 复审 2 = 3 次审片，
        每轮复审前先按上一轮意见做一轮定向修正（fix_fn，真实调用）；第 3 次
        仍不过，关口状态由 review_gate 置 pending_user，本驱动停轮上报，
        不自动放行、不 override。断点续跑时若关口已处于 awaiting_fix，
        先按最近一轮意见补一轮修正再复审（与正常流转同口径）。
        """
        gate = self.gate_by_id(gate_id)
        if self.gate_passed(gate_id):
            print(f"[{gate_id}] 已 passed，跳过")
            return {"verdict": "pass", "skipped": True}
        gs = (self.store.load_state().get("gates") or {}).get(gate_id) or {}
        if gs.get("status") == review_gate.STATUS_AWAITING_FIX:
            issues = self._last_review_issues(gate_id)
            if issues and fix_fn is not None:
                print(f"[{gate_id}] 续跑：先按最近一轮审片意见补定向修正…")
                if not fix_fn(issues):
                    raise StopRun(f"{gate_id} 定向修正未能执行，停轮上报")
        while True:
            params = self.store.load_state().get("params") or {}
            submission = self.run_review.build_submission(
                self.store, gate_id, params, pkg=self.pkg)
            if len(submission.strip()) < 200:
                raise StopRun(f"{gate_id} 待审产物过短"
                              f"（{len(submission.strip())} 字符），属上游"
                              "生成失败而非审片问题，停轮上报")
            record = self.timed(gate_id, lambda: review_gate.run_gate(
                self.runner, self.store, gate, submission_text=submission,
                trace_dir=self.store.runs_dir))
            print(f"[{gate_id}] 第 {record['round']} 次审片 "
                  f"verdict={record['verdict']}"
                  f"（问题 {len(record['issues'])} 条）：{record['summary']}")
            if record["verdict"] == "pass":
                return record
            if record["round"] >= review_gate.MAX_REVIEWS:
                raise StopRun(f"{gate_id} 第 {record['round']} 次审片仍未过，"
                              "关口已升级 pending_user（待用户裁决），停轮上报")
            if fix_fn is None:
                raise StopRun(f"{gate_id} 审片未过（verdict={record['verdict']}）"
                              "且本步未定义修正路径，停轮上报")
            print(f"[{gate_id}] 按审片意见做定向修正…")
            if not fix_fn(record["issues"]):
                raise StopRun(f"{gate_id} 定向修正未能执行，停轮上报")

    # ---------- Step1 立项 ----------
    def step1(self) -> None:
        if step_done(self.store, "step1_analysis"):
            print("[step1] 已 done，跳过")
            return
        tpl = self.template("step1_analysis")
        story = (self.project_dir / "story.txt").read_text("utf-8")
        params = self.store.load_state()["params"]
        prompt = (f"{tpl}\n\n【项目参数】总时长 {params['total_seconds']} 秒、"
                  f"单镜 {params['shot_seconds']} 秒、组数由程序算定为 "
                  f"{params['expected_groups']} 组、画幅 {params['aspect_ratio']}、"
                  f"视频模型 {params['video_model']}。\n\n【故事原文】\n{story}")
        text = self.timed("step1_analysis", lambda: self.call(
            "project_analyst", "step1_analysis", prompt))
        self.store.write_artifact("step1_analysis", text)
        mark_step(self.store, "step1_analysis", "故事分析-立项",
                  "project_analyst", "done")
        audit(self.store, "\n## Step1 立项（真跑）\n- 真实 API 生成，产物 "
                          "artifacts/step1_analysis.md。")
        print("[step1] 完成")

    def fix_step1(self, issues: list) -> bool:
        return self._revise_md("project_analyst", "step1_analysis",
                               "step1_analysis", issues)

    # ---------- Step2 画风（预置确认） ----------
    def step2(self) -> None:
        if step_done(self.store, "step2_style"):
            print("[step2] 已 done，跳过")
            return
        tpl = self.template("step2_style")
        style = self.style_text()
        step1 = self.store.read_artifact("step1_analysis") or ""
        prompt = (f"{tpl}\n\n【情形】画风已由用户预选并确认：日系动画电影风。"
                  "本步只做确认记录（选定画风、贴合点 ≥2 条、风险点与规避 ≥1 条），"
                  "不另行推荐、不生成对比图。\n\n【画风模板：日系动画电影风】\n"
                  f"{style}\n\n【Step1 立项】\n{step1}")
        text = self.timed("step2_style", lambda: self.call(
            "project_analyst", "step2_style", prompt))
        self.store.write_artifact("step2_style", text)
        mark_step(self.store, "step2_style", "画风推荐与确认",
                  "project_analyst", "done")
        audit(self.store, "\n## Step2 画风（真跑）\n- 预置「日系动画电影风」"
                          "确认记录（用户既选，未生成对比图）。")
        print("[step2] 完成")

    def fix_step2(self, issues: list) -> bool:
        return self._revise_md("project_analyst", "step2_style",
                               "step2_style", issues)

    # ---------- Step3 剧本 + 锁定书 ----------
    BIBLE_MARK = "===LOCKING_BOOK==="

    def _step3_prompt(self) -> str:
        tpl = self.template("step3_script")
        step1 = self.store.read_artifact("step1_analysis") or ""
        story = (self.project_dir / "story.txt").read_text("utf-8")
        return (f"{tpl}\n\n【输出格式（必须严格遵守）】先输出分场剧本正文"
                "（Markdown，按模板结构，场数=2 场，与分镜组一一对应）；"
                f"然后单独一行输出 {self.BIBLE_MARK}；之后输出连续性锁定书"
                "（Markdown），小节标题固定为：## 一、人物外观锁定 / "
                "## 二、场景版式锁定 / ## 三、光色基调锁定 / "
                "## 四、状态推进表骨架 / ## 五、声音锁定。"
                "不要输出其它解释文字。\n\n"
                f"【Step1 立项（含节拍表）】\n{step1}\n\n【故事原文】\n{story}")

    def _split_bible(self, text: str) -> tuple[str, str]:
        if self.BIBLE_MARK not in text:
            raise StopRun("Step3 回复缺少锁定书分隔标记，无法拆分剧本与锁定书")
        script, bible = text.split(self.BIBLE_MARK, 1)
        return script.strip(), bible.strip()

    def _write_bible(self, bible_md: str) -> None:
        (self.project_dir / "continuity_bible.md").write_text(
            bible_md if bible_md.startswith("#") else
            "# 连续性锁定书（Step3 后冻结）\n\n" + bible_md, encoding="utf-8")
        sections: dict[str, str] = {}
        cur = None
        for line in bible_md.splitlines():
            if line.startswith("## "):
                cur = line[3:].strip()
                sections[cur] = ""
            elif cur:
                sections[cur] += line + "\n"
        self.store.write_json("continuity_bible.json",
                              {"source": "step3_script（真跑）",
                               "sections": {k: v.strip()
                                            for k, v in sections.items()}})

    def step3(self) -> None:
        if step_done(self.store, "step3_script"):
            print("[step3] 已 done，跳过")
            return
        script = bible = ""
        for attempt in range(3):
            text = self.timed("step3_script", lambda: self.call(
                "screenwriter", "step3_script", self._step3_prompt()))
            try:
                script, bible = self._split_bible(text)
            except StopRun:
                print(f"[step3] 第 {attempt + 1} 次回复缺锁定书标记，重试")
                continue
            if len(script) >= 200 and len(bible) >= 200:
                break
            print(f"[step3] 第 {attempt + 1} 次剧本/锁定书过短，重试")
            script = bible = ""
        if not script:
            raise StopRun("Step3 连续 3 次未产出合格剧本+锁定书，停轮上报")
        self.store.write_artifact("step3_script", script)
        self._write_bible(bible)
        mark_step(self.store, "step3_script", "剧本改编", "screenwriter", "done")
        audit(self.store, "\n## Step3 剧本（真跑）\n- 真实 API 生成分场剧本；"
                          "连续性锁定书已拆分落盘并冻结"
                          "（continuity_bible.md/.json）。")
        print("[step3] 完成")

    def fix_step3(self, issues: list) -> bool:
        script = self.store.read_artifact("step3_script") or ""
        bible = (self.project_dir / "continuity_bible.md").read_text("utf-8")
        prompt = ("【定向修正任务】导演审片员对 Step3 剧本与连续性锁定书提出"
                  "以下问题，请只按问题做定向修正（只动受影响处，不整步重写、"
                  "不新增人物/冲突/结局），输出格式与原生成一致：先剧本正文，"
                  f"单独一行 {self.BIBLE_MARK}，再锁定书全文。\n\n"
                  f"【审片问题】\n{json.dumps(issues, ensure_ascii=False, indent=2)}"
                  f"\n\n【原剧本】\n{script}\n\n【原锁定书】\n{bible}")
        text = self.timed("step3_script", lambda: self.call(
            "screenwriter", "step3_script", prompt))
        script2, bible2 = self._split_bible(text)
        if len(script2) < 200 or len(bible2) < 200:
            raise StopRun("Step3 定向修正产出过短，停轮上报")
        self.store.write_artifact("step3_script", script2)
        self._write_bible(bible2)
        audit(self.store, "\n## Step3 定向修正（真跑）\n- 按审片意见修正剧本/"
                          "锁定书并重新冻结。")
        return True

    # ---------- 通用 md 定向修正 ----------
    def _revise_md(self, agent_id: str, step_id: str, artifact: str,
                   issues: list) -> bool:
        old = self.store.read_artifact(artifact) or ""
        if len(old.strip()) < 200:
            # 原产物本身是空/残缺时「定向修正」只会越修越歪（真跑首轮实测：
            # 模型对着空稿编出「材料缺失」说明顶替了正文），停轮上报。
            raise StopRun(f"{artifact} 原产物过短（{len(old.strip())} 字符），"
                          "不适合定向修正，停轮上报")
            return False
        prompt = ("【定向修正任务】导演审片员对本步产物提出以下问题，请只按"
                  "问题做定向修正（只动受影响处，不整步重写），只输出修正后的"
                  f"产物全文，不要解释。\n\n【审片问题】\n"
                  f"{json.dumps(issues, ensure_ascii=False, indent=2)}"
                  f"\n\n【原产物】\n{old}")
        text = self.timed(step_id, lambda: self.call(agent_id, step_id, prompt))
        self.store.write_artifact(artifact, text)
        audit(self.store, f"\n## {step_id} 定向修正（真跑）\n"
                          "- 按审片意见定向修正产物全文。")
        return True

    # ---------- Step4 分镜 ----------
    def _step4_prompt(self, feedback: str = "") -> str:
        tpl = self.template("step4_storyboard")
        params0 = self.store.load_state()["params"]
        sb_name = params0.get("storyboard_template") or "H3 慢节奏 · 强情绪电影感"
        sb_tpl = self.package_file(f"templates/storyboard/{sb_name}.md")
        script = self.store.read_artifact("step3_script") or ""
        bible = (self.project_dir / "continuity_bible.md").read_text("utf-8")
        params = params0
        prompt = (f"{tpl}\n\n【分镜模板：H3 慢节奏 · 强情绪电影感】\n{sb_tpl}\n\n"
                  f"【项目参数】expected_groups={params['expected_groups']}、"
                  f"shot_seconds={params['shot_seconds']}。\n\n"
                  f"【Step3 剧本】\n{script}\n\n【连续性锁定书】\n{bible}\n\n"
                  "只输出一个 JSON 对象（不要输出其它文字）："
                  '{"groups": [按模板格式的每组对象]}')
        if feedback:
            prompt += (f"\n\n【上一次产出未过机械校验闸，错误如下，请逐条修正后"
                       f"重新输出完整 JSON】\n{feedback}")
        return prompt

    def _step4_gates(self, groups: list) -> dict:
        params = self.store.load_state()["params"]
        payload = {"groups": groups,
                   "expected_groups": params.get("expected_groups"),
                   "shot_seconds": params.get("shot_seconds")}
        out = {}
        for gate in ("storyboard_check", "progression_check"):
            res = self.skills.call(gate, payload)
            out[gate] = res.get("result") or {}
        return out

    def step4(self) -> None:
        if step_done(self.store, "step4_storyboard"):
            print("[step4] 已 done，跳过")
            return
        feedback = ""
        groups = None
        for attempt in range(3):  # 初版 + 最多 2 次带错重生成
            text = self.timed("step4_storyboard", lambda: self.call(
                "storyboard_artist", "step4_storyboard",
                self._step4_prompt(feedback)))
            data = parse_json_obj(text)
            groups = data.get("groups") or []
            gates = self._step4_gates(groups)
            ok = all(g.get("ok") for g in gates.values())
            tag = f"real_step4_try{attempt + 1}"
            gd = self.project_dir / "audit" / "gate_results"
            gd.mkdir(parents=True, exist_ok=True)
            (gd / f"{tag}.json").write_text(json.dumps(
                {"tag": tag, "gates": gates}, ensure_ascii=False, indent=2),
                encoding="utf-8")
            for name, g in gates.items():
                print(f"[step4] {name} ok={g.get('ok')} :: {g.get('summary', '')}")
            if ok:
                break
            feedback = json.dumps(
                {k: (v.get("errors") or v.get("summary", ""))
                 for k, v in gates.items()}, ensure_ascii=False, indent=2)
            groups = None
        if groups is None:
            raise StopRun("Step4 分镜 3 次生成仍未过机械校验闸，停轮上报")
        self.store.write_json("artifacts/step4_storyboard.json",
                              {"groups": groups})
        mark_step(self.store, "step4_storyboard", "分镜设计",
                  "storyboard_artist", "done")
        audit(self.store, "\n## Step4 分镜（真跑）\n- 真实 API 生成 "
                          f"{len(groups)} 组分镜，storyboard_check + "
                          "progression_check 两闸通过（明细 audit/gate_results/）。")
        print("[step4] 完成")

    def fix_step4(self, issues: list) -> bool:
        sb = self.store.read_json("artifacts/step4_storyboard.json") or {}
        groups = sb.get("groups") or []
        prompt = ("【定向修正任务】导演审片员对 Step4 分镜提出以下问题，请只按"
                  "问题做定向修正（只动受影响的组/shot，不整步重拆；组数、gid、"
                  "资产候选标准名、状态逐字承接口径不许破坏），只输出一个 JSON "
                  "对象 {\"groups\": [...]}，不要其它文字。\n\n【审片问题】\n"
                  f"{json.dumps(issues, ensure_ascii=False, indent=2)}\n\n"
                  f"【原分镜】\n{json.dumps({'groups': groups}, ensure_ascii=False, indent=2)}")
        text = self.timed("step4_storyboard", lambda: self.call(
            "storyboard_artist", "step4_storyboard", prompt))
        new_groups = parse_json_obj(text).get("groups") or []
        gates = self._step4_gates(new_groups)
        if not all(g.get("ok") for g in gates.values()):
            raise StopRun("Step4 定向修正后机械校验闸未过，停轮上报："
                          + json.dumps({k: v.get("summary", "") for k, v in
                                        gates.items()}, ensure_ascii=False))
        self.store.write_json("artifacts/step4_storyboard.json",
                              {"groups": new_groups})
        audit(self.store, "\n## Step4 定向修正（真跑）\n- 按审片意见定向修正"
                          "分镜，机械两闸复验通过。")
        return True

    # ---------- Step5 资产注册表 ----------
    def _step5_prompt(self, feedback: str = "") -> str:
        tpl = self.template("step5_assets")
        sb = self.store.read_json("artifacts/step4_storyboard.json") or {}
        bible = (self.project_dir / "continuity_bible.md").read_text("utf-8")
        prompt = (f"{tpl}\n\n【Step4 分镜组】\n"
                  f"{json.dumps(sb, ensure_ascii=False, indent=2)}\n\n"
                  f"【连续性锁定书】\n{bible}\n\n"
                  "只输出一个 JSON 对象（不要输出其它文字）："
                  '{"assets": [{"type": "character|location|item", '
                  '"name": "标准名", "description": "外观描述", '
                  '"state_lock": "状态锁定"}]}。'
                  "注意：id 与 panels 由程序分配/反查，你不要输出这两项。")
        if feedback:
            prompt += f"\n\n【上一次产出未过校验，问题如下，请修正】\n{feedback}"
        return prompt

    def _build_registry(self, entries: list) -> dict:
        registry = store_mod.empty_registry()
        sb = self.store.read_json("artifacts/step4_storyboard.json") or {}
        panels_map = store_mod.derive_panels_from_groups(sb.get("groups") or [])
        for e in entries:
            atype = str(e.get("type", ""))
            asset = {
                "id": store_mod.next_asset_id(registry, atype),
                "type": atype,
                "name": str(e.get("name", "")),
                "description": str(e.get("description", "")),
                "state_lock": str(e.get("state_lock", "")),
                "panels": panels_map.get(str(e.get("name", "")), []),
            }
            registry["assets"].append(asset)
        return registry

    def _registry_gate(self, registry: dict) -> dict:
        sb = self.store.read_json("artifacts/step4_storyboard.json") or {}
        res = self.skills.call("registry_check", {
            "registry": registry, "groups": sb.get("groups") or []})
        return res.get("result") or {}

    def step5(self) -> None:
        if step_done(self.store, "step5_assets"):
            print("[step5] 已 done，跳过")
            return
        feedback = ""
        for attempt in range(3):
            text = self.timed("step5_assets", lambda: self.call(
                "asset_manager", "step5_assets", self._step5_prompt(feedback)))
            entries = parse_json_obj(text).get("assets") or []
            registry = self._build_registry(entries)
            gate = self._registry_gate(registry)
            print(f"[step5] registry_check ok={gate.get('ok')} :: "
                  f"{gate.get('summary', '')}")
            if gate.get("ok"):
                self.store.save_registry(registry)
                mark_step(self.store, "step5_assets", "资产梳理",
                          "asset_manager", "done")
                audit(self.store, "\n## Step5 资产（真跑）\n- 真实 API 梳理 "
                                  f"{len(registry['assets'])} 条资产，id/panels "
                                  "由程序分配/反查，registry_check 通过。")
                print("[step5] 完成")
                return
            feedback = json.dumps(gate.get("errors") or gate.get("summary", ""),
                                  ensure_ascii=False)
        raise StopRun("Step5 注册表 3 次生成仍未过 registry_check，停轮上报")

    def fix_step5(self, issues: list) -> bool:
        registry = self.store.load_registry() or {}
        entries = [{k: a.get(k, "") for k in
                    ("type", "name", "description", "state_lock")}
                   for a in registry.get("assets", [])]
        prompt = ("【定向修正任务】导演审片员（生图前总关）对资产注册表提出"
                  "以下问题，请只按问题定向修正资产条目（description/state_lock "
                  "的颗粒度等问题；不许改标准名、不许增删资产），只输出一个 "
                  'JSON 对象 {"assets": [{"type","name","description",'
                  '"state_lock"}]}，不要其它文字。\n\n【审片问题】\n'
                  f"{json.dumps(issues, ensure_ascii=False, indent=2)}\n\n"
                  f"【原资产条目】\n{json.dumps({'assets': entries}, ensure_ascii=False, indent=2)}")
        text = self.timed("step5_assets", lambda: self.call(
            "asset_manager", "step5_assets", prompt))
        new_entries = parse_json_obj(text).get("assets") or []
        if len(new_entries) != len(entries):
            raise StopRun("Step5 定向修正改变了资产条数，停轮上报")
        new_registry = self._build_registry(new_entries)
        gate = self._registry_gate(new_registry)
        if not gate.get("ok"):
            raise StopRun("Step5 定向修正后 registry_check 未过，停轮上报")
        self.store.save_registry(new_registry)
        audit(self.store, "\n## Step5 定向修正（真跑）\n- 按总关审片意见修正"
                          "资产条目，registry_check 复验通过。")
        return True

    # ---------- Step6 骨架（本地步，复用 run_engine） ----------
    def step6(self) -> None:
        if step_done(self.store, "step6_skeleton"):
            print("[step6] 已 done，跳过")
            return
        self.timed("step6_skeleton",
                   lambda: engine.run_step6(self.project_dir))
        print("[step6] 完成")

    # ---------- Step7 生图（真实 API，临时切换 provider） ----------
    def step7(self) -> None:
        if step_done(self.store, "step7_images"):
            print("[step7] 已 done，跳过")
            return
        app_path = ROOT / "config" / "app.yaml"
        original = app_path.read_text(encoding="utf-8")
        if "image_provider: reuse" not in original:
            raise StopRun("app.yaml 的 image_provider 不是 reuse，"
                          "与预期基线不符，停轮确认")
        try:
            app_path.write_text(original.replace(
                "image_provider: reuse", "image_provider: api"),
                encoding="utf-8")
            audit(self.store, "\n## Step7 配置切换（真跑）\n- app.yaml 的 "
                              "image_provider 临时切到 api（仅本轮测试），"
                              "跑完恢复 reuse。")
            self.timed("step7_images",
                       lambda: engine.run_step7(self.project_dir))
        finally:
            app_path.write_text(original, encoding="utf-8")
        audit(self.store, "\n## Step7 配置恢复\n- app.yaml 的 image_provider "
                          "已恢复 reuse。")
        print("[step7] 完成")

    # ---------- Step8 全量提示词（真跑版：与 run_engine 同组装口径） ----------
    def _step8_globals(self) -> dict:
        style_text = self.style_text()
        first_para = next((ln.strip() for ln in style_text.splitlines()
                           if ln.strip() and not ln.startswith("#")), "")
        avoid = ""
        for ln in style_text.splitlines():
            if "避免" in ln:
                avoid = ln.split("：", 1)[-1].strip().rstrip("。")
        prefix = f"日系动画电影风，{first_para}，16:9画幅"
        suffix = f"避免：{avoid}、文字、水印、多余人物" if avoid else ""
        bible = (self.project_dir / "continuity_bible.md").read_text("utf-8")
        lock_lines: list[str] = []
        in_lock = False
        for ln in bible.splitlines():
            if ln.startswith("## "):
                in_lock = any(k in ln for k in ("人物外观", "场景版式", "光色"))
                continue
            if in_lock and ln.strip().startswith("- "):
                lock_lines.append(re.sub(r"\*\*", "", ln.strip()[2:]).strip())
        if len("；".join(lock_lines)) >= 50:
            lock_text = "全片连续性锁定：" + "；".join(lock_lines) + "。"
        else:
            lock_text = ("全片连续性锁定：" + re.sub(
                r"\s+", " ", bible)[:600])
        return {"prefix": prefix, "suffix": suffix, "lock_text": lock_text}

    def _step8_one_group(self, group: dict, registry: dict, globals_: dict,
                         template: str, bible_text: str,
                         extra_feedback: str = "") -> dict | None:
        """生成一组 Step8 内容并过 prompt_check；不过返回 None 并置 feedback。"""
        gid = group["gid"]
        selected_ids, selected_names = engine._selected_for_group(
            registry, group)
        prompt = (
            f"{template}\n\n【本组分镜（Step4 定稿）】\n"
            f"{json.dumps(group, ensure_ascii=False, indent=2)}\n\n"
            "请只输出一个 JSON 对象（不要输出其它文字），字段：summary、"
            "retention_analysis、detailed_description、overall_soundscape、"
            "non_diegetic_music、state_start、state_end。"
            "subject_definitions 与参考提示词由程序从注册表回填，你不要写。")
        if extra_feedback:
            prompt += f"\n\n【附加修正要求（必须逐条落实）】\n{extra_feedback}"
        text = self.timed(f"step8_prompts:{gid}", lambda: self.call(
            "storyboard_artist", "step8_prompts", prompt,
            context={"连续性锁定书": bible_text,
                     "资产注册表": json.dumps(registry, ensure_ascii=False)}))
        model = parse_json_obj(text)
        sections = {
            "subject_definitions": prompt_lib.build_subject_definitions(
                registry, selected_ids),
            "summary": model["summary"],
            "retention_analysis": model["retention_analysis"],
            "detailed_description": model["detailed_description"],
            "overall_soundscape": model["overall_soundscape"],
            "non_diegetic_music": model["non_diegetic_music"],
        }
        inherit = (f"{globals_['lock_text']}"
                   f"本组起始状态：{model['state_start']}；"
                   f"本组结束状态：{model['state_end']}。")
        full = prompt_lib.assemble_prompt(
            reference_prompt=prompt_lib.build_reference_prompt(
                registry, selected_ids),
            prefix=globals_["prefix"], inherit_prompt=inherit,
            sections=sections, suffix=globals_["suffix"])
        gate = self.skills.call("prompt_check", {
            "text": full, "sections": sections, "selected": selected_names})
        gr = gate.get("result") or {}
        print(f"[step8] {gid} prompt_check ok={gr.get('ok')} :: "
              f"{gr.get('summary', '')}")
        if not gr.get("ok"):
            self._step8_feedback = json.dumps(
                gr.get("errors") or gr.get("summary", ""), ensure_ascii=False)
            return None
        return {"gid": gid, "selected_ids": selected_ids,
                "selected": selected_names, "sections": sections,
                "inherit_prompt": inherit, "text": full,
                "gate": {"ok": True, "summary": gr.get("summary", ""),
                         "stats": gr.get("stats", {})}}

    def _step8_write(self, payload: dict, note: str) -> None:
        self.store.write_json("artifacts/step8_prompts.json", payload)
        md_lines = ["# Step8 全量提示词", ""]
        for g in payload["groups"]:
            md_lines += [f"## {g['gid']}（selected：{'、'.join(g['selected'])}）",
                         "", "```", g["text"], "```", ""]
        self.store.write_artifact("step8_prompts", "\n".join(md_lines))
        mark_step(self.store, "step8_prompts", "提示词", "storyboard_artist",
                  "done", groups=[g["gid"] for g in payload["groups"]])
        audit(self.store, f"\n## Step8 全量提示词（真跑）\n- {note}")

    def step8(self) -> None:
        if step_done(self.store, "step8_prompts"):
            print("[step8] 已 done，跳过")
            return
        _store, _params, registry, groups = engine.load_project(self.project_dir)
        globals_ = self._step8_globals()
        template = self.template("step8_prompts")
        bible_text = (self.project_dir / "continuity_bible.md").read_text("utf-8")
        out_groups: list[dict] = []
        gate_results: dict[str, Any] = {}
        # 下游落实项（用户裁决②：Step4 关转下的镜头内部细节，最终载体就是
        # 本步逐 shot 的 detailed_description）——首次生成即按组注入为强制
        # 落实要求，不等审片关打回再补；verify_at 含 gate_step8_prompts
        # 且描述点名本组 gid 的才注入本组。
        di_state = self.store.load_state()
        di_open = [d for d in (di_state.get("downstream_items") or [])
                   if d.get("status") == "open"
                   and "gate_step8_prompts" in (d.get("verify_at") or [])]
        for group in groups:
            done_group = None
            di_reqs = [d for d in di_open
                       if str(group.get("gid")) in str(d.get("description") or "")]
            di_feedback = ""
            if di_reqs:
                di_feedback = ("【下游落实项（必须在本组对应 shot 的 "
                               "detailed_description 里逐项落实，Step8 关将逐项"
                               "正式核验）】\n" + "\n".join(
                                   f"- [{d.get('id')}] {d.get('description')}"
                                   for d in di_reqs))
                print(f"[step8] {group['gid']} 注入下游落实项 "
                      f"{[d.get('id') for d in di_reqs]}")
            feedback = di_feedback
            for attempt in range(3):
                done_group = self._step8_one_group(
                    group, registry, globals_, template, bible_text,
                    extra_feedback=feedback)
                if done_group is not None:
                    gate_results[group["gid"]] = done_group["gate"]
                    break
                # 机械闸打回重生成时，DI 落实要求与闸口错误一并带上，不许丢
                feedback = "\n\n".join(x for x in (
                    di_feedback, getattr(self, "_step8_feedback", "")) if x)
            if done_group is None:
                raise StopRun(f"Step8 {group['gid']} 3 次生成仍未过 "
                              "prompt_check，停轮上报")
            out_groups.append(done_group)
        payload = {"globals": globals_, "groups": out_groups}
        self._step8_write(payload, f"全部 {len(out_groups)} 组真实 API 生成"
                                   "（AgentRunner 通道），装配器组装后逐组过 "
                                   "prompt_check：全过。")
        gd = self.project_dir / "audit" / "gate_results"
        gd.mkdir(parents=True, exist_ok=True)
        (gd / "step8_full.json").write_text(json.dumps(
            {"tag": "step8_full_real",
             "gates": {"prompt_check":
                       {g["gid"]: g["gate"] for g in out_groups}}},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print("[step8] 完成")

    def fix_step8(self, issues: list) -> bool:
        # 次关口定向修正：把审片问题作为附加反馈，逐组带反馈重生成一轮，
        # 再由 run_gate_guarded 复审。
        _store, _params, registry, groups = engine.load_project(self.project_dir)
        old = self.store.read_json("artifacts/step8_prompts.json") or {}
        globals_ = old.get("globals") or self._step8_globals()
        template = self.template("step8_prompts")
        bible_text = (self.project_dir / "continuity_bible.md").read_text("utf-8")
        issue_text = ("导演审片员对上一版提示词的问题（必须逐条修正）：\n"
                      + json.dumps(issues, ensure_ascii=False, indent=2))
        out_groups = []
        for group in groups:
            done_group = self._step8_one_group(
                group, registry, globals_, template, bible_text,
                extra_feedback=issue_text)
            if done_group is None:
                raise StopRun(f"Step8 定向修正后 {group['gid']} 未过 "
                              "prompt_check，停轮上报")
            out_groups.append(done_group)
        self._step8_write({"globals": globals_, "groups": out_groups},
                          "按提示词审片关意见逐组定向修正，prompt_check 复验通过。")
        return True

    # ---------- Step9 导出（本地步，复用 run_engine） ----------
    def step9(self) -> None:
        if step_done(self.store, "step9_package"):
            print("[step9] 已 done，跳过")
            return
        self.timed("step9_package",
                   lambda: engine.run_step9(self.project_dir))
        print("[step9] 完成")

    # ---------- 全程 ----------
    def run_all(self) -> None:
        """按工作流包清单的步骤顺序全程驱动：每步跑完，紧接着跑包里声明
        挂在本步之后（after == 本步）的全部关口。本驱动只提供每步的实现
        （handlers），流程结构（步序、关口位置）以包清单为准——包里多一步
        而本驱动没实现，会明确停轮上报，不静默跳过。"""
        handlers = {
            "step1_analysis": (self.step1, self.fix_step1),
            "step2_style": (self.step2, self.fix_step2),
            "step3_script": (self.step3, self.fix_step3),
            "step4_storyboard": (self.step4, self.fix_step4),
            "step5_assets": (self.step5, self.fix_step5),
            "step6_skeleton": (self.step6, None),
            "step7_images": (self.step7, None),
            "step8_prompts": (self.step8, self.fix_step8),
            "step9_package": (self.step9, None),
        }
        gates_by_after: dict[str, list[dict]] = {}
        for g in self.gates:
            gates_by_after.setdefault(str(g.get("after")), []).append(g)
        for step in self.pkg.steps:
            sid = str(step["id"])
            pair = handlers.get(sid)
            if pair is None:
                raise StopRun(f"工作流包 {self.pkg.id} 的步骤 {sid} "
                              "在本驱动里没有实现，停轮上报")
            run_fn, fix_fn = pair
            run_fn()
            for gate in gates_by_after.get(sid, []):
                self.run_gate_guarded(str(gate["id"]), fix_fn)


def init_project(project_dir: Path) -> None:
    store = ProjectStore(project_dir)
    if (project_dir / "story.txt").exists():
        return
    src = json.loads((Path.home() / "workspace/your_files/"
                      "把星星放回去-工程导出/把星星放回去-原始数据.json"
                      ).read_text(encoding="utf-8"))
    story = src["project"]["story_text"]
    (project_dir / "story.txt").write_text(story, encoding="utf-8")
    state = store.load_state()
    state["workflow_id"] = load_config(ROOT).default_workflow or "story_shortfilm_v61"
    store.save_state(state)
    write_project_params(store, {
        "project_name": "《把星星放回去》",
        "total_seconds": 30, "shot_seconds": 15,
        "aspect_ratio": "16:9", "video_model": "MiniMax-H3",
        "storyboard_template": "H3 慢节奏 · 强情绪电影感",
        "visual_style": "日系动画电影风",
        "layout_character": "char-landscape-closeup-triview",
        "layout_location": "loc-portrait-top-front-reverse",
        "layout_item": "item-clean-single",
    })
    audit(store, "\n## 项目初始化（真跑测试）\n- 参数：30 秒 / 单镜 15 秒 / "
                 "2 组（代码算定）/ 16:9 / MiniMax-H3 / 模板「H3 慢节奏 · "
                 "强情绪电影感」/ 画风预置「日系动画电影风」。\n"
                 "- 推理走 xinnanz（gpt-6.2-sol），生图走 xinnanz_image"
                 "（gpt-image-2.6，¥0.02/张，固定 3 张）。")


def main() -> int:
    project_dir = Path(sys.argv[1])
    init_project(project_dir)
    run = RealRun(project_dir)
    status, stop_reason = "completed", ""
    try:
        run.run_all()
    except BalanceError as e:
        status, stop_reason = "stopped_balance", str(e)
        print(f"[熔断] 余额不足，整轮停下：{e}")
    except StopRun as e:
        status, stop_reason = "stopped_gate", str(e)
        print(f"[停轮] {e}")
    except Exception as e:  # 其它真实错误同样如实停轮上报
        status, stop_reason = "stopped_error", f"{type(e).__name__}: {e}"
        print(f"[停轮] 未预期错误：{stop_reason}")
    summary = {
        "status": status, "stop_reason": stop_reason,
        "usage": run.tracker.totals(),
        "timings_ms": run.timings,
        "steps": run.store.load_state().get("steps", {}),
        "gates": run.store.load_state().get("gates", {}),
    }
    (project_dir / "run_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    t = summary["usage"]["total"]
    print(f"[usage] 调用 {t['calls']} 次，prompt {t['prompt_tokens']} / "
          f"completion {t['completion_tokens']} / total {t['total_tokens']} tokens"
          f"（无 usage 返回 {t['calls_without_usage']} 次）")
    print(f"[done] status={status}，摘要写入 run_summary.json")
    return 0 if status == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
