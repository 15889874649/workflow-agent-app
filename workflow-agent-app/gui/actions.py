"""GUI 数据与动作层：所有读写只经引擎既有 API / 审片状态机。

- 项目/工作流/配置的读：load_config / WorkflowRegistry / ProjectStore；
- 运行：PipelineRunner（与 cli.py run 同路径，resume=True 断点续跑）；
- 裁决：core/review_gate 的 set_graded_release / set_fix_decision /
  set_override / run_gate，GUI 绝不直接改 state.json；
- 设置落盘：secrets.json（JSON 合并写）、app.yaml（逐行改值，保留注释）、
  gui_password.txt（口令文件，已 gitignore、打包排除）。

受保护项目：真跑档案《把星星放回去-真跑测试》在 GUI 里只读——运行与
一切裁决动作在服务端拒绝（返回错误），防止误触改写档案 state。
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent

PROTECTED_PROJECTS = {"把星星放回去-真跑测试"}

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


# ================= 基础装配 =================

def load_registries(root: Path):
    """与 cli._registries 同口径：配置 + skills + agents + 工作流注册表。"""
    from core.agent import AgentRegistry
    from core.config_loader import load_config
    from core.skills import SkillRegistry
    from core import workflows as wf_lib

    cfg = load_config(root)
    skills = SkillRegistry.load(root / "skills")
    agents = AgentRegistry.from_config(
        cfg.agents_raw, known_profiles=set(cfg.profiles.keys()),
        known_skills={s.name for s in skills.list()})
    wf_reg = wf_lib.WorkflowRegistry.scan(
        cfg.workflows_dir, known_agents=set(agents.ids()),
        known_skills={s.name for s in skills.list()})
    return cfg, skills, agents, wf_reg


# ================= GUI 自身配置（监听/口令） =================

PASSWORD_ENV = "WORKFLOW_GUI_PASSWORD"
PASSWORD_FILE = "gui_password.txt"  # 位于 config/ 下


def gui_config(root: Path) -> dict[str, Any]:
    """解析 GUI 监听与口令配置。

    host/port：环境变量 WORKFLOW_GUI_HOST / WORKFLOW_GUI_PORT >
    app.yaml 的 app.gui_host / app.gui_port > 默认 127.0.0.1:8765。
    口令：环境变量 WORKFLOW_GUI_PASSWORD > config/gui_password.txt
    第一行非空内容 > 未设。口令不进代码、不进 app.yaml。
    """
    from core.config_loader import load_config

    cfg = load_config(root)
    app = cfg.app.get("app") or {}
    host = os.environ.get("WORKFLOW_GUI_HOST") or str(
        app.get("gui_host") or "127.0.0.1")
    raw_port = os.environ.get("WORKFLOW_GUI_PORT") or app.get("gui_port") \
        or 8765
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        port = 8765
    password = os.environ.get(PASSWORD_ENV) or ""
    source = "env" if password else ""
    if not password:
        pf = root / "config" / PASSWORD_FILE
        if pf.exists():
            for line in pf.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    password = line.strip()
                    source = "file"
                    break
    public = host not in ("127.0.0.1", "::1", "localhost")
    return {"host": host, "port": port, "password": password,
            "password_source": source, "public_bind": public,
            "warn_no_password": bool(public and not password)}


def session_token(password: str) -> str:
    """口令 → 会话 cookie 值（HMAC，口令变了旧 cookie 自动失效）。"""
    key = hashlib.sha256(password.encode("utf-8")).digest()
    return hmac.new(key, b"workflow-agent-app-gui-session",
                    hashlib.sha256).hexdigest()


def check_password(password_cfg: str, submitted: str) -> bool:
    return hmac.compare_digest(password_cfg or "", submitted or "")


def verify_session(password_cfg: str, cookie_value: str | None) -> bool:
    if not password_cfg:
        return True
    if not cookie_value:
        return False
    return hmac.compare_digest(session_token(password_cfg), cookie_value)


# ================= 项目 =================

def _project_dirs(root: Path) -> list[Path]:
    from core.config_loader import load_config

    ws = load_config(root).workspace_dir
    if not ws.exists():
        return []
    return sorted((p for p in ws.iterdir() if p.is_dir()),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def find_cover(project_dir: Path) -> str | None:
    """项目封面图（相对项目目录）：优先字字动画工程的场景缩略图。"""
    candidates: list[Path] = []
    zzdh = project_dir / "zzdh"
    if zzdh.is_dir():
        for sub in sorted(zzdh.iterdir()):
            thumbs = sub / "thumbnails_500"
            if thumbs.is_dir():
                jpgs = sorted(thumbs.glob("*.jpg"))
                loc = [p for p in jpgs if "location" in p.name]
                candidates.extend(loc or jpgs)
            for kind in ("location_images", "character_images",
                         "item_images"):
                d = sub / kind
                if d.is_dir():
                    candidates.extend(sorted(
                        p for p in d.iterdir()
                        if p.suffix.lower() in _IMAGE_SUFFIXES))
    if not candidates:
        for p in sorted(project_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in _IMAGE_SUFFIXES:
                candidates.append(p)
                break
    for p in candidates:
        if p.exists():
            return str(p.relative_to(project_dir))
    return None


def _gate_summary(state: dict[str, Any]) -> dict[str, int]:
    out = {"passed": 0, "awaiting_fix": 0, "pending_user": 0, "other": 0}
    for g in (state.get("gates") or {}).values():
        s = (g or {}).get("status")
        if s in out:
            out[s] += 1
        else:
            out["other"] += 1
    return out


def list_projects(root: Path) -> list[dict[str, Any]]:
    from core.store import ProjectStore

    _, _, _, wf_reg = load_registries(root)
    wf_names = {p.id: p.name for p in wf_reg.list()}
    projects: list[dict[str, Any]] = []
    for d in _project_dirs(root):
        store = ProjectStore(d)
        state = store.load_state()
        if not state and not (d / "artifacts").exists():
            continue  # 空目录不是项目
        steps = state.get("steps") or {}
        wf_id = str(state.get("workflow_id")
                    or state.get("pipeline_id") or "")
        params = state.get("params") or {}
        done = sum(1 for v in steps.values()
                   if (v or {}).get("status") == "done")
        projects.append({
            "name": d.name, "dir": d,
            "workflow_id": wf_id,
            "workflow_name": wf_names.get(wf_id, wf_id),
            "project_name": params.get("project_name") or d.name,
            "params": params,
            "steps_total": len(steps), "steps_done": done,
            "gates": _gate_summary(state),
            "finished": bool(state.get("finished")),
            "stopped_at_gate": state.get("stopped_at_gate"),
            "cover": find_cover(d),
            "protected": d.name in PROTECTED_PROJECTS,
            "mtime": d.stat().st_mtime,
        })
    return projects


def resolve_project_package(root: Path, project_dir: Path):
    """项目所属工作流包（state 记录 > app.yaml 默认）；失败返回 (None, 错误)。"""
    from core import workflows as wf_lib
    from core.config_loader import load_config
    from core.skills import SkillRegistry

    cfg = load_config(root)
    skills = SkillRegistry.load(root / "skills")
    try:
        pkg = wf_lib.resolve_package(
            root, project_dir=project_dir,
            known_agents={a.get("id") for a in cfg.agents_raw},
            known_skills={s.name for s in skills.list()})
        return pkg, ""
    except Exception as e:  # 包缺失/校验不过时详情页降级展示 state 原始数据
        return None, str(e)


def project_detail(root: Path, name: str) -> dict[str, Any] | None:
    """详情页数据：state + 包步骤/关口定义 + 最新审片记录 + DI + 注册表。"""
    from core.store import ProjectStore

    pdir = _safe_project_dir(root, name)
    if pdir is None or not pdir.exists():
        return None
    store = ProjectStore(pdir)
    state = store.load_state()
    pkg, pkg_error = resolve_project_package(root, pdir)
    steps_def = pkg.steps if pkg else []
    gates_def = pkg.gates if pkg else []

    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for s in steps_def:
        sid = str(s.get("id"))
        seen.add(sid)
        entry = dict((state.get("steps") or {}).get(sid) or {})
        entry.update({"id": sid, "name": s.get("name", sid),
                      "agent": s.get("agent", entry.get("agent", ""))})
        steps.append(entry)
    for sid, entry in (state.get("steps") or {}).items():
        if sid not in seen:
            e = dict(entry or {})
            e.update({"id": sid, "name": e.get("name", sid)})
            steps.append(e)

    gates: list[dict[str, Any]] = []
    for g in gates_def:
        gid = str(g.get("id"))
        gs = dict((state.get("gates") or {}).get(gid) or {})
        record = None
        rel = gs.get("review_file")
        if rel:
            rp = pdir / rel
            if rp.exists():
                try:
                    record = json.loads(rp.read_text(encoding="utf-8"))
                except Exception:
                    record = None
        gates.append({"def": g, "state": gs, "record": record})
    known_gates = {str(g.get("id")) for g in gates_def}
    for gid, gs in (state.get("gates") or {}).items():
        if gid not in known_gates:
            gates.append({"def": {"id": gid, "name": gid},
                          "state": dict(gs or {}), "record": None})

    artifacts: list[dict[str, Any]] = []
    adir = pdir / "artifacts"
    if adir.is_dir():
        for p in sorted(adir.iterdir()):
            if p.is_file():
                artifacts.append({"rel": f"artifacts/{p.name}",
                                  "name": p.name, "size": p.stat().st_size})
    for extra in ("story.txt", "continuity_bible.md", "asset_registry.json",
                  "params.json", "run_summary.json"):
        p = pdir / extra
        if p.exists():
            artifacts.append({"rel": extra, "name": extra,
                              "size": p.stat().st_size})

    registry = store.load_registry()
    return {
        "name": name, "dir": pdir, "state": state, "pkg": pkg,
        "pkg_error": pkg_error, "steps": steps, "gates": gates,
        "artifacts": artifacts, "registry": registry,
        "downstream_items": state.get("downstream_items") or [],
        "params": state.get("params") or {},
        "cover": find_cover(pdir),
        "protected": name in PROTECTED_PROJECTS,
        "zzdh_view": _zzdh_view(pdir),
    }


def _zzdh_view(project_dir: Path):
    """项目内字字动画工程（Step9 产物）的只读预览数据；没有则 None。"""
    zzdh = project_dir / "zzdh"
    if not zzdh.is_dir():
        return None
    for sub in sorted(zzdh.iterdir()):
        if (sub / "project.db").exists():
            try:
                from core.project_view import load_project
                return {"dir": sub, "view": load_project(sub)}
            except Exception:
                return None
    return None


def _safe_project_dir(root: Path, name: str) -> Path | None:
    """项目名 → 目录，防路径穿越（名字不许带分隔符，必须落在工作区内）。"""
    from core.config_loader import load_config

    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    ws = load_config(root).workspace_dir.resolve()
    p = (ws / name).resolve()
    if p.parent != ws:
        return None
    return p


_NAME_RE = re.compile(r"^[^/\\:*?\"<>|]+$")


def create_project(root: Path, form: dict[str, str]) -> tuple[str, str]:
    """新建项目：落盘目录 + 初始 state（workflow_id + params，组数由代码算）。

    返回 (项目名, 错误)；成功时错误为空串。
    """
    from core.pipeline import write_project_params
    from core.store import ProjectStore

    name = (form.get("name") or "").strip()
    if not name or not _NAME_RE.match(name) or name in (".", ".."):
        return "", "项目名不合法（不能为空、不能含路径分隔符或 \\:*?\"<>| ）"
    pdir = _safe_project_dir(root, name)
    if pdir is None:
        return "", "项目名不合法"
    if pdir.exists() and any(pdir.iterdir()):
        return "", f"项目目录已存在且非空：{name}"
    _, _, _, wf_reg = load_registries(root)
    wf_id = (form.get("workflow") or "").strip()
    pkg = wf_reg.get(wf_id)
    if pkg is None or not pkg.valid:
        return "", f"工作流包不可用：{wf_id or '（未选）'}"
    try:
        total = float(form.get("total_seconds") or 30)
        shot = float(form.get("shot_seconds") or 15)
    except ValueError:
        return "", "时长必须是数字"
    store = ProjectStore(pdir)
    state = store.load_state()
    state.update({"workflow_id": pkg.id, "pipeline_id": pkg.id,
                  "project_name": (form.get("project_name") or name).strip(),
                  "created_at": int(time.time()), "steps": {},
                  "gates": {}})
    store.save_state(state)
    params = {"project_name": (form.get("project_name") or name).strip(),
              "total_seconds": total, "shot_seconds": shot,
              "aspect_ratio": (form.get("aspect_ratio") or "16:9").strip()}
    try:
        write_project_params(store, params)
    except ValueError as e:
        return "", str(e)
    story = (form.get("story") or "").strip()
    if story:
        (pdir / "story.txt").write_text(story, encoding="utf-8")
    return name, ""


# ================= 运行控制（PipelineRunner，断点续跑） =================

def _mock_responder(messages):
    """与 cli._default_mock_responder 同口径：复核任务回 pass 的结构化意见，
    其余返回 None 走 mock 默认回复。"""
    review_mark = chr(0x3010) + "复核任务" + chr(0x3011)
    user = next((m["content"] for m in reversed(messages)
                 if m["role"] == "user"), "")
    if review_mark in user:
        return json.dumps({"verdict": "pass", "issues": [],
                           "summary": "mock 审片通过"}, ensure_ascii=False)
    return None


def _build_runner(cfg, agents, skills, mock: bool):
    from core.agent import AgentRunner
    from core.api_client import OpenAICompatibleClient, make_mock_transport

    if mock:
        transport = make_mock_transport(responder=_mock_responder)
        clients = {n: OpenAICompatibleClient(p, transport=transport)
                   for n, p in cfg.profiles.items()}
    else:
        clients = {n: OpenAICompatibleClient(p)
                   for n, p in cfg.profiles.items()}
    return AgentRunner(agents, clients, skills)


class _LogWriter(io.TextIOBase):
    """把运行输出同时写进内存缓冲（页面轮询）与项目 logs/gui_run.log。"""

    def __init__(self, rec: dict, log_path: Path):
        self._rec = rec
        self._fh = log_path.open("a", encoding="utf-8")
        self._buf = ""

    def write(self, s: str) -> int:
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._rec["lines"].append(line)
            self._fh.write(line + "\n")
            self._fh.flush()
        return len(s)

    def close(self) -> None:
        if self._buf:
            self._rec["lines"].append(self._buf)
            self._fh.write(self._buf + "\n")
        self._fh.close()


class RunManager:
    """全进程同时只跑一条管线（本地控制台口径）；每项目留最近一次记录。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict = {}

    def status(self, name: str) -> dict:
        rec = self._runs.get(name)
        if rec is None:
            return {"running": False, "lines": [], "result": ""}
        return {"running": rec["running"], "mock": rec["mock"],
                "result": rec.get("result", ""),
                "lines": list(rec["lines"])}

    def start(self, root: Path, name: str, mock: bool):
        if name in PROTECTED_PROJECTS:
            return False, "真跑档案项目只读，禁止在 GUI 里运行"
        pdir = _safe_project_dir(root, name)
        if pdir is None or not pdir.exists():
            return False, "项目不存在"
        if not self._lock.acquire(blocking=False):
            return False, "已有管线在运行中（本地控制台同时只跑一条）"
        rec: dict = {"running": True, "mock": mock, "result": "",
                     "lines": deque(maxlen=500),
                     "started_at": int(time.time())}
        self._runs[name] = rec
        t = threading.Thread(target=self._work, args=(root, pdir, mock, rec),
                             daemon=True)
        t.start()
        return True, "已启动"

    def _work(self, root: Path, pdir: Path, mock: bool, rec: dict) -> None:
        from core.pipeline import PipelineRunner
        from core.plugins import PluginManager

        log_path = pdir / "logs" / "gui_run.log"
        writer = _LogWriter(rec, log_path)
        try:
            with contextlib.redirect_stdout(writer), \
                    contextlib.redirect_stderr(writer):
                print("== GUI 运行开始 "
                      + time.strftime("%Y-%m-%d %H:%M:%S")
                      + "（" + ("离线 mock" if mock else "真实 API")
                      + "，断点续跑）==")
                cfg, skills, agents, _ = load_registries(root)
                pkg, err = resolve_project_package(root, pdir)
                if pkg is None:
                    raise RuntimeError("工作流包解析失败：" + err)
                runner = _build_runner(cfg, agents, skills, mock)
                plugins = PluginManager.load(root / "plugins")
                prompts: dict = {}
                for s in pkg.steps:
                    step_id = str(s["id"])
                    tp = pkg.template_path(step_id)
                    if tp is None:
                        continue
                    prompt = tp.read_text(encoding="utf-8")
                    if step_id == "step1_analysis":
                        story_path = pdir / "story.txt"
                        story = story_path.read_text(encoding="utf-8").strip() \
                            if story_path.exists() else ""
                        state = ProjectStore(pdir).load_state()
                        params = state.get("params") or {}
                        if not story:
                            raise ValueError(
                                "缺少故事原文：请先在项目里补充 story.txt，"
                                "再开始立项分析。")
                        required = ("total_seconds", "shot_seconds",
                                    "expected_groups", "aspect_ratio")
                        missing = [k for k in required if params.get(k) is None]
                        if missing:
                            raise ValueError(
                                "项目参数不完整，无法开始立项分析：" +
                                "、".join(missing))
                        prompt += (
                            "\n\n【项目参数（由项目配置提供，数字不得自行更改）】\n"
                            f"总时长：{params['total_seconds']} 秒\n"
                            f"单镜时长：{params['shot_seconds']} 秒\n"
                            f"程序算定分镜组数：{params['expected_groups']} 组\n"
                            f"画幅：{params['aspect_ratio']}\n\n"
                            "【故事原文（唯一内容依据）】\n" + story +
                            "\n\n请严格依据上述故事原文和项目参数，"
                            "完成本模板要求的正式立项分析，不要输出模板说明或占位符。")
                    prompts[step_id] = prompt
                pipe = PipelineRunner(pkg.pipeline_def(), runner, plugins)
                state = pipe.run(pdir, prompts=prompts, resume=True)
                print("运行结束：finished=" + str(state.get("finished")))
                if state.get("stopped_at_gate"):
                    print("停在审片关口：" + str(state["stopped_at_gate"])
                          + "（verdict 不是 pass，去关口面板处理）")
                for sid, e in (state.get("steps") or {}).items():
                    print("  - " + str(sid) + ": "
                          + str((e or {}).get("status")))
                rec["result"] = ("已完成" if state.get("finished")
                                  else "已停下（见日志）")
        except Exception as e:
            rec["result"] = "运行失败：" + str(e)
            with contextlib.redirect_stdout(writer):
                print("运行失败：" + str(e))
        finally:
            writer.close()
            rec["running"] = False
            self._lock.release()


RUNS = RunManager()


# ================= 审片裁决（只走 review_gate 状态机） =================

def gate_action(root: Path, name: str, gate_id: str, action: str,
                form: dict):
    """pending_user 关口的三种用户动作 + awaiting_fix 的重新审片。

    全部经 core/review_gate 的状态机函数落盘留痕，GUI 不直接改 state。
    返回 (成功, 提示文案)。
    """
    from core import review_gate
    from core.store import ProjectStore

    if name in PROTECTED_PROJECTS:
        return False, "真跑档案项目只读，禁止在 GUI 里裁决"
    pdir = _safe_project_dir(root, name)
    if pdir is None or not pdir.exists():
        return False, "项目不存在"
    store = ProjectStore(pdir)
    by = (form.get("by") or "用户").strip() or "用户"
    try:
        if action == "graded_release":
            items = [x.strip() for x in re.split(
                r"[,，、\s]+", form.get("transferred_items") or "")
                if x.strip()]
            review_gate.set_graded_release(
                store, gate_id, by=by,
                reason=(form.get("reason") or "").strip(),
                basis=(form.get("basis") or "").strip(),
                transferred_items=items)
            joined = "、".join(items) or "无"
            return True, "关口 " + gate_id + " 已分级放行（转下游项：" \
                + joined + "）"
        if action == "fix_decision":
            review_gate.set_fix_decision(
                store, gate_id, by=by,
                note=(form.get("note") or "").strip())
            return True, "关口 " + gate_id \
                + " 已退回修正（状态回到待修正，可改稿后重新审片）"
        if action == "override":
            reason = (form.get("reason") or "").strip()
            if not reason:
                return False, "用户特批（override）必须填写理由"
            review_gate.set_override(store, gate_id, by=by, reason=reason)
            return True, "关口 " + gate_id \
                + " 已由用户特批放行（override 留痕，verdict 不变）"
        if action == "rereview":
            pkg, err = resolve_project_package(root, pdir)
            if pkg is None:
                return False, "工作流包解析失败：" + err
            gate_def = next(
                (g for g in pkg.pipeline_def()["gates"]
                 if g["id"] == gate_id), None)
            if gate_def is None:
                return False, "工作流包里没有关口 " + gate_id
            step_id = str(gate_def.get("after") or "")
            submission = ""
            for suffix in (".md", ".json", ".txt"):
                p = pdir / "artifacts" / (step_id + suffix)
                if p.exists():
                    submission = p.read_text(encoding="utf-8")
                    break
            if not submission:
                return False, "找不到步骤 " + step_id + " 的定稿产物，无法送审"
            cfg, skills, agents, _ = load_registries(root)
            runner = _build_runner(cfg, agents, skills,
                                   mock=form.get("mock") == "1")
            record = review_gate.run_gate(runner, store, gate_def,
                                          submission_text=submission,
                                          trace_dir=store.runs_dir)
            return True, ("关口 " + gate_id + " 第 " + str(record["round"])
                          + " 次审片：verdict=" + str(record["verdict"])
                          + " → " + str(record["status"]))
    except (ValueError, RuntimeError) as e:
        return False, str(e)
    return False, "未知动作：" + action


# ================= 工作流包导入 =================

def import_workflow(root: Path, data: bytes, filename: str):
    """zip 上传导入：落临时文件 → core.workflows.import_package（引擎口径）。"""
    import tempfile

    from core import workflows as wf_lib

    if not data:
        return False, "没有收到文件"
    cfg, skills, agents, _ = load_registries(root)
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
        tf.write(data)
        tmp = Path(tf.name)
    try:
        pkg = wf_lib.import_package(
            tmp, cfg.workflows_dir, known_agents=set(agents.ids()),
            known_skills={s.name for s in skills.list()})
        return True, ("已导入工作流包 " + pkg.id + "（" + pkg.name + "）v"
                      + pkg.version + "：步骤 " + str(len(pkg.steps))
                      + " / 关口 " + str(len(pkg.gates)))
    except wf_lib.WorkflowError as e:
        return False, str(e)
    finally:
        tmp.unlink(missing_ok=True)


# ================= 平台页（引擎底座：状态总览 + Agent 启停） =================

def profiles_data(root: Path) -> list[dict[str, Any]]:
    """API 配置档展示数据（平台页/设置页共用；只含状态，绝不含密钥明文）。"""
    from core.config_loader import load_config

    cfg = load_config(root)
    out: list[dict[str, Any]] = []
    for p in cfg.profiles.values():
        src = p.key_source or {}
        if src.get("type") == "env":
            desc = f"环境变量 {src.get('name')}"
        elif src.get("type") == "file":
            desc = f"secrets.json#{src.get('key')}"
        else:
            desc = "无"
        out.append({"name": p.name, "base_url": p.base_url,
                    "default_model": p.default_model,
                    "key_source_desc": desc,
                    "key_configured": p.key_configured})
    return out


def platform_data(root: Path) -> dict[str, Any]:
    """「平台」页数据：引擎底座一页收齐，口径与 doctor 一致，不新造状态。

    含：引擎状态（应用/工作区/计数/生图通道，来自 image_config_summary）、
    API 通道、Agent 班子（定义+生效提示词+注册表完整度+工作流包反查引用）、
    skills 与 plugins 的加载结果。余额没有现成查询口径，不编造数字。
    """
    from core.config_loader import load_config
    from core.image_stage import image_config_summary
    from core.plugins import PluginManager

    cfg, skills, agents, wf_reg = load_registries(root)
    app = cfg.app.get("app") or {}

    # Agent 被工作流包的引用反查：步骤 agent + 关口 reviewer / executor
    # refs 存明细（卡片折叠区用），refs_summary 按包汇总计数（卡面用）
    refs: dict[str, list[str]] = {a.id: [] for a in agents.list()}
    refs_count: dict[str, dict[str, list[int]]] = {a.id: {} for a in agents.list()}
    for pkg in wf_reg.list():
        for s in pkg.steps:
            aid = str(s.get("agent") or "")
            if aid in refs:
                refs[aid].append(
                    f"{pkg.name} · 步骤「{s.get('name', s.get('id'))}」")
                refs_count[aid].setdefault(pkg.name, [0, 0])[0] += 1
        for g in pkg.gates:
            for key, label in (("reviewer", "审片"), ("executor", "执行")):
                aid = str(g.get(key) or "")
                if aid in refs:
                    refs[aid].append(
                        f"{pkg.name} · 关口「{g.get('name', g.get('id'))}」"
                        f"（{label}）")
                    refs_count[aid].setdefault(pkg.name, [0, 0])[1] += 1
    refs_summary: dict[str, list[str]] = {}
    for aid, per_pkg in refs_count.items():
        items = []
        for pkg_name, (n_steps, n_gates) in per_pkg.items():
            bits = []
            if n_steps:
                bits.append(f"步骤×{n_steps}")
            if n_gates:
                bits.append(f"关口×{n_gates}")
            items.append(f"{pkg_name}（{'·'.join(bits)}）")
        refs_summary[aid] = items

    completeness = agents.validate(
        known_profiles=set(cfg.profiles.keys()),
        known_skills={s.name for s in skills.list()})
    profile_models = {p.name: p.default_model for p in cfg.profiles.values()}
    agent_rows: list[dict[str, Any]] = []
    for a in agents.list():
        try:
            prompt, prompt_err = a.resolved_system_prompt(), ""
        except Exception as e:  # 提示词文件缺失等：如实显示，不吞
            prompt, prompt_err = "", str(e)
        agent_rows.append({
            "id": a.id, "name": a.name, "role": a.role,
            "profile": a.profile,
            "model": a.model or profile_models.get(a.profile, "未设"),
            "model_is_default": not a.model,
            "params": a.generation_params(), "skills": a.skills,
            "enabled": a.enabled, "prompt": prompt,
            "prompt_error": prompt_err,
            "prompt_source": ("文件 " + a.system_prompt_file)
                             if a.system_prompt_file else "内联",
            "refs": refs.get(a.id) or [],
            "refs_summary": refs_summary.get(a.id) or [],
            "issues": (completeness.get(a.id) or {}).get("errors", []),
            "notes": (completeness.get(a.id) or {}).get("notes", []),
        })

    plugins = PluginManager.load(root / "plugins")
    pkgs = wf_reg.list()
    return {
        "app_name": app.get("name", "workflow-agent-app"),
        "workspace_dir": str(cfg.workspace_dir),
        "workflows_dir": str(cfg.workflows_dir),
        "default_workflow": cfg.default_workflow,
        "default_profile": app.get("default_profile", ""),
        "image": image_config_summary(cfg),
        "counts": {
            "workflows": len(pkgs),
            "workflows_valid": sum(1 for p in pkgs if p.valid),
            "agents": len(agent_rows),
            "agents_enabled": sum(1 for a in agent_rows if a["enabled"]),
            "projects": len(list_projects(root)),
        },
        "profiles": profiles_data(root),
        "agents": agent_rows,
        "skills": [{"name": s.name, "display_name": s.display_name,
                    "description": s.description, "steps": s.steps,
                    "enabled": s.enabled} for s in skills.list()],
        "skills_errors": list(skills.load_errors),
        "plugins": [{"name": p.name, "display_name": p.display_name,
                     "enabled": p.enabled,
                     "hooks": sorted(p.hooks.keys())}
                    for p in plugins.list()],
        "plugins_errors": list(plugins.load_errors),
    }


_AGENT_ID_LINE = re.compile(r'^  - id:\s*"?([^"\s]+)"?\s*$')
_AGENT_ENABLED_LINE = re.compile(r"^\s*enabled:\s*(?:true|false)\s*$")


def _set_enabled_in_yaml(text: str, agent_id: str, enabled: bool) -> str:
    """在 agents.yaml 原文里改一条记录的 enabled（纯文本变换）。

    保留全文注释与排版，只动目标记录：记录以「  - id: xxx」起、字段缩进
    4 空格。启用 = 删掉显式 enabled 行（回到默认 true）；停用 = 已有
    enabled 行改 false、没有就在 id 行后插入一行。找不到记录抛 ValueError。
    """
    lines = text.split("\n")
    start = None
    for i, line in enumerate(lines):
        m = _AGENT_ID_LINE.match(line)
        if m and m.group(1) == agent_id:
            start = i
            break
    if start is None:
        raise ValueError(f"agents.yaml 里找不到 Agent：{agent_id}")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].startswith("  - "):
            end = j
            break
    enabled_idx = None
    for j in range(start + 1, end):
        if _AGENT_ENABLED_LINE.match(lines[j]):
            enabled_idx = j
            break
    if enabled:
        if enabled_idx is not None:
            del lines[enabled_idx]
    elif enabled_idx is not None:
        lines[enabled_idx] = "    enabled: false"
    else:
        lines.insert(start + 1, "    enabled: false")
    return "\n".join(lines)


def update_agent(root: Path, agent_id: str, form: dict[str, str]):
    """Update user-facing Agent fields while preserving the rest of agents.yaml."""
    from core.config_loader import load_config

    path = root / "config" / "agents.yaml"
    original = path.read_text(encoding="utf-8")
    lines = original.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if re.match(r"^  - id:\s*" + re.escape(agent_id) + r"\s*$", line)), None)
    if start is None:
        return False, f"找不到 Agent：{agent_id}"
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("  - ")), len(lines))
    updates = {
        "name": (form.get("name") or "").strip(),
        "role": (form.get("role") or "").strip(),
        "profile": (form.get("profile") or "").strip(),
        "model": (form.get("model") or "").strip(),
    }
    if not updates["name"]:
        return False, "Agent 名称不能为空"
    if not updates["role"]:
        return False, "Agent 职责不能为空"
    cfg = load_config(root)
    if updates["profile"] not in cfg.profiles:
        return False, "请选择有效的文本服务"
    # Update single-line fields without disturbing comments or other Agent records.
    for key, value in updates.items():
        if "\n" in value or "\r" in value:
            return False, f"{key} 不能包含换行符"
        pattern = re.compile(r"^(\s*)" + re.escape(key) + r":.*$")
        hit = next((i for i in range(start + 1, end)
                    if pattern.match(lines[i])), None)
        safe_value = value.replace("\\", "\\\\").replace('"', '\\"')
        encoded = '"' + safe_value + '"'
        if hit is None:
            lines.insert(end, "    " + key + ": " + encoded)
            end += 1
        else:
            match = pattern.match(lines[hit])
            lines[hit] = match.group(1) + key + ": " + encoded

    prompt = form.get("system_prompt") or ""
    if not prompt.strip():
        return False, "系统提示词不能为空"
    if "\r" in prompt:
        prompt = prompt.replace("\r\n", "\n").replace("\r", "\n")
    prompt_lines = prompt.split("\n")
    prompt_block = ["    system_prompt: |-"] + ["      " + line for line in prompt_lines]
    prompt_start = next((i for i in range(start + 1, end)
                         if re.match(r"^    system_prompt:", lines[i])), None)
    if prompt_start is None:
        lines[end:end] = prompt_block
    else:
        prompt_end = prompt_start + 1
        while prompt_end < end:
            line = lines[prompt_end]
            if line and not line.startswith(("      ", "        ", "    #")):
                break
            prompt_end += 1
        lines[prompt_start:prompt_end] = prompt_block
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        _, _, agents, _ = load_registries(root)
        if agents.get(agent_id) is None:
            raise ValueError("配置重载后找不到该 Agent")
    except Exception as e:
        path.write_text(original, encoding="utf-8")
        return False, f"修改未通过配置校验，已恢复原配置：{e}"
    return True, f"Agent「{updates['name']}」已保存（不影响其他配置）"


def set_agent_enabled(root: Path, agent_id: str, enabled: bool):
    """平台页启停开关落盘：改 config/agents.yaml 后整表按注册表口径重载
    校验（AgentRegistry.from_config 的字段级校验），不过立即回滚原文件
    并如实返回错误。返回 (成功, 提示文案)。"""
    path = root / "config" / "agents.yaml"
    original = path.read_text(encoding="utf-8")
    try:
        new_text = _set_enabled_in_yaml(original, agent_id, enabled)
    except ValueError as e:
        return False, str(e)
    label = "启用" if enabled else "停用"
    if new_text == original:
        return True, f"Agent「{agent_id}」已经是{label}状态，未改动"
    path.write_text(new_text, encoding="utf-8")
    try:
        _, _, agents, _ = load_registries(root)
        agent = agents.get(agent_id)
        if agent is None or agent.enabled != enabled:
            raise ValueError("落盘后复核不一致（enabled 未生效）")
    except Exception as e:
        path.write_text(original, encoding="utf-8")
        return False, f"改动未通过注册表校验，已回滚 agents.yaml：{e}"
    return True, f"Agent「{agent_id}」已{label}（agents.yaml 已落盘，立即生效）"


# ================= 设置 =================

def file_key_names(root: Path) -> list:
    """secrets.json 里可填的键名（来自各 profile 的 file 型 key_source）。"""
    from core.config_loader import load_config

    cfg = load_config(root)
    names: list = []
    for p in cfg.profiles.values():
        src = p.key_source or {}
        if src.get("type") == "file":
            k = str(src.get("key") or p.name)
            if k not in names:
                names.append(k)
    return names


def secrets_status(root: Path) -> dict:
    """每个键名是否已配置（只回布尔，绝不回明文）。"""
    from core.config_loader import load_config

    cfg = load_config(root)
    out: dict = {}
    for p in cfg.profiles.values():
        src = p.key_source or {}
        if src.get("type") == "file":
            out[str(src.get("key") or p.name)] = p.key_configured
        elif src.get("type") == "env":
            out["env:" + str(src.get("name"))] = p.key_configured
    return out


def save_secrets(root: Path, form: dict) -> str:
    """密钥表单落盘：非空才写入 secrets.json；勾了清除的键删除。返回提示。"""
    path = root / "config" / "secrets.json"
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    changed: list = []
    for key in file_key_names(root):
        if form.get("clear_" + key):
            if key in data:
                del data[key]
                changed.append(key + " 已清除")
            continue
        value = (form.get("secret_" + key) or "").strip()
        if value:
            data[key] = value
            changed.append(key + " 已更新")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return "；".join(changed) if changed else "没有改动（空字段表示不修改）"


_APP_YAML_KEYS = ("image_provider", "image_profile", "default_profile",
                  "default_workflow", "gui_host", "gui_port")


def save_app_settings(root: Path, form: dict) -> str:
    """app.yaml 常用项逐行改值（保留全文注释）；返回提示。"""
    path = root / "config" / "app.yaml"
    lines = path.read_text(encoding="utf-8").splitlines()
    updates: dict = {}
    for key in _APP_YAML_KEYS:
        if key in form:
            v = (form.get(key) or "").strip()
            if "\n" in v or "\r" in v:
                return "配置值不合法"
            updates[key] = v
    if updates.get("image_provider") and \
            updates["image_provider"] not in ("reuse", "api"):
        return "image_provider 只能是 reuse 或 api"
    if updates.get("gui_port"):
        try:
            port = int(updates["gui_port"])
            assert 1 <= port <= 65535
        except (ValueError, AssertionError):
            return "gui_port 必须是 1-65535 的整数"
    changed: list = []
    for key, value in updates.items():
        pat = re.compile(r"^(\s*)" + re.escape(key) + r":.*$")
        hit = False
        for i, line in enumerate(lines):
            m = pat.match(line)
            if m:
                lines[i] = m.group(1) + key + ": " + value
                hit = True
                break
        if not hit:
            for i, line in enumerate(lines):
                if line.strip() == "app:":
                    lines.insert(i + 1, "  " + key + ": " + value)
                    break
        changed.append(key)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return "已保存：" + "、".join(changed) + "（监听地址/端口改动需重启 GUI 生效）"


def save_gui_password(root: Path, form: dict) -> str:
    """设置/清除 GUI 访问口令（写 config/gui_password.txt，不回显）。"""
    if os.environ.get(PASSWORD_ENV):
        return "当前口令来自环境变量 WORKFLOW_GUI_PASSWORD，页面改不了"
    path = root / "config" / PASSWORD_FILE
    if form.get("clear_password"):
        path.unlink(missing_ok=True)
        return "访问口令已清除（对外监听时将出现无口令警告）"
    value = (form.get("gui_password") or "").strip()
    if not value:
        return "口令为空，未改动"
    path.write_text(value + "\n", encoding="utf-8")
    return "访问口令已设置（下次打开页面需登录；已登录会话不受影响）"


def doctor_text(root: Path) -> str:
    """复用 cli.doctor 的体检输出（捕获 stdout 在设置页展示）。"""
    buf = io.StringIO()
    try:
        import cli as cli_mod  # 延迟导入，避免与 cli 的 gui 子命令循环引用

        with contextlib.redirect_stdout(buf):
            cli_mod.cmd_doctor(None)
    except Exception as e:
        return "doctor 执行失败：" + str(e)
    return buf.getvalue()
