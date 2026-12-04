"""工作流包（引擎层）：包格式 / 加载 / 校验 / 扫描 / 导入。

架构定位（用户 2026-12-04 拍板）：Agent 引擎是基础框架，工作流是可导入
的包。引擎只认「工作流包」这个抽象——它不知道任何具体工作流有几步、
叫什么、审什么；一切步骤/关口/绑定/模板都在包里声明。

包格式（一个目录，可打包成 zip 导入）：

    <包目录>/
      workflow.yaml     清单（唯一权威，格式见下）
      templates/        包自带模板（步骤模板、审片清单、画风、分镜模板、
                        版式等，子目录组织由包自定，清单里按相对路径引用）
      ...               包自定的其它资源文件

workflow.yaml 结构（顶层字段，无包裹层）：

    id: my_workflow            # 必填，字母开头 [A-Za-z0-9_-]，全框架唯一
    name: 我的工作流            # 必填，显示名
    version: "1.0"             # 必填，包自己的版本号（字符串）
    description: 一句话说明     # 可选
    requires:                  # 可选：包依赖的引擎侧能力声明
      skills: [skill_a, ...]   #   引用的 skill 必须已在引擎 skills/ 注册
    steps:                     # 必填，至少一步，顺序即执行顺序
      - id: step_one           #   必填，包内唯一
        name: 第一步           #   显示名
        agent: some_agent      #   必填，执行 Agent id（必须已在引擎注册表）
        template: templates/steps/one.md   # 可选，包内相对路径，必须存在
        skills: [skill_a]      #   可选，本步挂的校验 skill（须已注册）
        outputs: [artifacts/step_one.md]   # 可选，产出物定义（相对项目目录）
    gates:                     # 可选：审片关口（与 steps 并列，关口不算步）
      - id: gate_one           #   必填，包内唯一
        name: 第一关
        after: step_one        #   必填，挂在哪一步之后（必须是已声明步骤）
        reviewer: reviewer_id  #   必填，审片 Agent id（必须已注册）
        executor: some_agent   #   必填，被审步骤的执行方 Agent id
        checklist: templates/review/checklist.md  # 可选，包内相对路径，须存在
        blocks: [step_two]     #   可选，本关不过时硬拦截的步骤（须是已声明步骤）
        block_message: |       #   可选，拦截时给用户的定制的完整文案，
          ...                  #   支持 {gate_name}/{gate_id}/{status}/{verdict} 占位
        focus: |               #   可选，本关审查重点（随清单一起给审片员）
          ...

校验口径：validate_package() 返回字段级错误清单（不抛错），把引用到的
Agent / skills / 模板文件 / 清单文件 / 步骤引用逐项查存在性，缺什么报什么；
load_package(strict=True) 在有错时抛 WorkflowError 汇总全部错误。
"""
from __future__ import annotations

import json
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

APP_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_NAME = "workflow.yaml"

_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


class WorkflowError(ValueError):
    """工作流包加载/校验失败。消息含全部字段级错误，一行一条。"""


# ================= 包对象 =================

@dataclass
class WorkflowPackage:
    """一个已加载的工作流包。dir 为包目录（绝对路径）。"""
    dir: Path
    manifest: dict[str, Any]
    errors: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return str(self.manifest.get("id") or "")

    @property
    def name(self) -> str:
        return str(self.manifest.get("name") or self.id)

    @property
    def version(self) -> str:
        return str(self.manifest.get("version") or "")

    @property
    def description(self) -> str:
        return str(self.manifest.get("description") or "")

    @property
    def steps(self) -> list[dict[str, Any]]:
        return list(self.manifest.get("steps") or [])

    @property
    def gates(self) -> list[dict[str, Any]]:
        return list(self.manifest.get("gates") or [])

    @property
    def required_skills(self) -> list[str]:
        req = self.manifest.get("requires") or {}
        return list(req.get("skills") or []) if isinstance(req, dict) else []

    @property
    def templates_dir(self) -> Path:
        return self.dir / "templates"

    @property
    def valid(self) -> bool:
        return not self.errors

    def path(self, rel: str) -> Path:
        """包内相对路径 → 绝对路径。"""
        p = Path(rel)
        return p if p.is_absolute() else (self.dir / p)

    def step(self, step_id: str) -> dict[str, Any] | None:
        for s in self.steps:
            if s.get("id") == step_id:
                return s
        return None

    def gate(self, gate_id: str) -> dict[str, Any] | None:
        for g in self.gates:
            if g.get("id") == gate_id:
                return g
        return None

    def template_path(self, step_id: str) -> Path | None:
        """某步声明的模板文件绝对路径（未声明模板时返回 None）。"""
        s = self.step(step_id)
        if not s or not s.get("template"):
            return None
        return self.path(str(s["template"]))

    def pipeline_def(self) -> dict[str, Any]:
        """转成引擎既有消费者（PipelineRunner / review_gate）吃的管线定义。

        步骤与关口原样搬运，只把 template / checklist 的包内相对路径解析为
        绝对路径——下游按绝对路径读文件，不需要知道包的存在。
        """
        steps: list[dict[str, Any]] = []
        for s in self.steps:
            item = dict(s)
            if item.get("template"):
                item["template"] = str(self.path(str(item["template"])))
            steps.append(item)
        gates: list[dict[str, Any]] = []
        for g in self.gates:
            item = dict(g)
            if item.get("checklist"):
                item["checklist"] = str(self.path(str(item["checklist"])))
            gates.append(item)
        return {"id": self.id, "name": self.name,
                "version": self.version, "steps": steps, "gates": gates}


# ================= 校验 =================

def _check_ref_file(pkg_dir: Path, value: Any, label: str,
                    errs: list[str]) -> None:
    if not isinstance(value, str) or not value:
        errs.append(f"{label}: 必须是包内相对路径字符串，收到 {value!r}")
        return
    if Path(value).is_absolute():
        errs.append(f"{label}: 必须是包内相对路径（不许绝对路径）: {value!r}")
        return
    if not (pkg_dir / value).exists():
        errs.append(f"{label}: 引用的文件不存在: {value}")


def validate_manifest(manifest: Any, pkg_dir: Path,
                      known_agents: set[str] | None = None,
                      known_skills: set[str] | None = None) -> list[str]:
    """校验一份清单原始 dict，返回字段级错误列表（空 = 通过）。

    known_agents / known_skills 给定时才校验引用存在性（不给则只查结构与
    包内文件）。错误形如 ``steps[1].agent: ...``，定位到具体字段。
    """
    errs: list[str] = []

    def err(label: str, msg: str) -> None:
        errs.append(f"{label}: {msg}")

    if not isinstance(manifest, dict):
        return [f"workflow.yaml: 清单必须是对象（YAML 映射），收到 "
                f"{type(manifest).__name__}"]
    wid = manifest.get("id")
    if not isinstance(wid, str) or not wid.strip():
        err("id", "必填且不能为空")
    elif not _ID_RE.match(wid):
        err("id", f"格式不合法: {wid!r}（字母开头，只允许字母/数字/下划线/连字符）")
    if not isinstance(manifest.get("name"), str) or not str(
            manifest.get("name")).strip():
        err("name", "必填且不能为空")
    if manifest.get("version") is None or str(manifest.get("version")) == "":
        err("version", "必填（包自己的版本号）")

    req = manifest.get("requires") or {}
    if not isinstance(req, dict):
        err("requires", "必须是对象")
        req = {}
    req_skills = req.get("skills") or []
    if not isinstance(req_skills, list) or any(
            not isinstance(x, str) for x in req_skills):
        err("requires.skills", "必须是字符串列表")
        req_skills = []
    if known_skills is not None:
        for s in req_skills:
            if s not in known_skills:
                err("requires.skills", f"声明依赖的 skill 未在引擎注册: {s!r}")

    steps = manifest.get("steps")
    if not isinstance(steps, list) or not steps:
        err("steps", "必填且至少要有一步")
        steps = []
    step_ids: list[str] = []
    for i, s in enumerate(steps):
        label = f"steps[{i}]"
        if not isinstance(s, dict):
            err(label, "每步必须是对象")
            continue
        sid = s.get("id")
        if not isinstance(sid, str) or not sid.strip():
            err(f"{label}.id", "必填且不能为空")
        elif not _ID_RE.match(sid):
            err(f"{label}.id", f"格式不合法: {sid!r}")
        elif sid in step_ids:
            err(f"{label}.id", f"步骤 id 重复: {sid!r}")
        else:
            step_ids.append(sid)
        agent = s.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            err(f"{label}.agent", "必填：本步的执行 Agent id")
        elif known_agents is not None and agent not in known_agents:
            err(f"{label}.agent", f"绑定的 Agent 未在引擎注册表: {agent!r}"
                                  f"（已有：{', '.join(sorted(known_agents))}）")
        if s.get("template"):
            _check_ref_file(pkg_dir, s["template"], f"{label}.template", errs)
        sk = s.get("skills") or []
        if not isinstance(sk, list) or any(not isinstance(x, str) for x in sk):
            err(f"{label}.skills", "必须是字符串列表")
        elif known_skills is not None:
            for name in sk:
                if name not in known_skills:
                    err(f"{label}.skills", f"挂的 skill 未在引擎注册: {name!r}")
        outs = s.get("outputs") or []
        if not isinstance(outs, list) or any(
                not isinstance(x, str) for x in outs):
            err(f"{label}.outputs", "必须是字符串列表（产出物路径）")

    gates = manifest.get("gates") or []
    if not isinstance(gates, list):
        err("gates", "必须是列表")
        gates = []
    gate_ids: list[str] = []
    for i, g in enumerate(gates):
        label = f"gates[{i}]"
        if not isinstance(g, dict):
            err(label, "每道关必须是对象")
            continue
        gid = g.get("id")
        if not isinstance(gid, str) or not gid.strip():
            err(f"{label}.id", "必填且不能为空")
        elif not _ID_RE.match(gid):
            err(f"{label}.id", f"格式不合法: {gid!r}")
        elif gid in gate_ids:
            err(f"{label}.id", f"关口 id 重复: {gid!r}")
        else:
            gate_ids.append(gid)
        after = g.get("after")
        if not isinstance(after, str) or not after.strip():
            err(f"{label}.after", "必填：本关挂在哪一步之后")
        elif step_ids and after not in step_ids:
            err(f"{label}.after", f"挂的步骤不存在于本包 steps: {after!r}")
        for role_field in ("reviewer", "executor"):
            v = g.get(role_field)
            if not isinstance(v, str) or not v.strip():
                err(f"{label}.{role_field}", "必填：Agent id")
            elif known_agents is not None and v not in known_agents:
                err(f"{label}.{role_field}",
                    f"绑定的 Agent 未在引擎注册表: {v!r}")
        if g.get("checklist"):
            _check_ref_file(pkg_dir, g["checklist"], f"{label}.checklist", errs)
        blocks = g.get("blocks") or []
        if not isinstance(blocks, list) or any(
                not isinstance(x, str) for x in blocks):
            err(f"{label}.blocks", "必须是字符串列表（步骤 id）")
        else:
            for b in blocks:
                if step_ids and b not in step_ids:
                    err(f"{label}.blocks", f"拦截的步骤不存在于本包 steps: {b!r}")
    return errs


def load_package(pkg_dir: Path, known_agents: set[str] | None = None,
                 known_skills: set[str] | None = None,
                 strict: bool = False) -> WorkflowPackage:
    """加载一个包目录：读 workflow.yaml 并校验。strict 时有错抛 WorkflowError。"""
    pkg_dir = Path(pkg_dir)
    manifest_path = pkg_dir / MANIFEST_NAME
    if not manifest_path.exists():
        pkg = WorkflowPackage(dir=pkg_dir, manifest={},
                              errors=[f"{MANIFEST_NAME}: 包目录缺清单文件"])
        if strict:
            raise WorkflowError(f"工作流包 {pkg_dir} 加载失败：\n"
                                + "\n".join(pkg.errors))
        return pkg
    try:
        manifest = yaml.safe_load(
            manifest_path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        pkg = WorkflowPackage(dir=pkg_dir, manifest={},
                              errors=[f"{MANIFEST_NAME}: YAML 解析失败: {e}"])
        if strict:
            raise WorkflowError(f"工作流包 {pkg_dir} 加载失败：\n"
                                + "\n".join(pkg.errors))
        return pkg
    errors = validate_manifest(manifest, pkg_dir,
                               known_agents=known_agents,
                               known_skills=known_skills)
    pkg = WorkflowPackage(dir=pkg_dir, manifest=manifest, errors=errors)
    if strict and errors:
        raise WorkflowError(f"工作流包 {pkg.id or pkg_dir.name} 校验未通过：\n"
                            + "\n".join(errors))
    return pkg


# ================= 注册表（扫描 workflows/ 目录） =================

class WorkflowRegistry:
    """扫描一个目录下的全部工作流包（每个含 workflow.yaml 的子目录是一个包）。

    坏包不拖垮扫描：它会以 valid=False + errors 的形态出现在列表里，
    供 doctor / CLI 如实报告；只有按 id 取用并 strict 加载时才抛错。
    """

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir)
        self._packages: list[WorkflowPackage] = []

    @classmethod
    def scan(cls, base_dir: Path,
             known_agents: set[str] | None = None,
             known_skills: set[str] | None = None) -> "WorkflowRegistry":
        reg = cls(Path(base_dir))
        if not reg.base_dir.exists():
            return reg
        for folder in sorted(p for p in reg.base_dir.iterdir() if p.is_dir()):
            if (folder / MANIFEST_NAME).exists():
                reg._packages.append(load_package(
                    folder, known_agents=known_agents,
                    known_skills=known_skills))
        return reg

    def list(self, valid_only: bool = False) -> list[WorkflowPackage]:
        out = list(self._packages)
        return [p for p in out if p.valid] if valid_only else out

    def ids(self) -> list[str]:
        return [p.id for p in self._packages if p.id]

    def get(self, workflow_id: str) -> WorkflowPackage | None:
        for p in self._packages:
            if p.id == workflow_id:
                return p
        return None

    def require(self, workflow_id: str) -> WorkflowPackage:
        """按 id 取一个可用包：不存在或校验不过都抛 WorkflowError 说明原因。"""
        pkg = self.get(workflow_id)
        if pkg is None:
            raise WorkflowError(
                f"工作流包不存在: {workflow_id!r}（已扫描到："
                f"{', '.join(self.ids()) or '（无）'}）")
        if not pkg.valid:
            raise WorkflowError(f"工作流包 {workflow_id} 校验未通过：\n"
                                + "\n".join(pkg.errors))
        return pkg


# ================= 导入（zip 包） =================

def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    """解压并拦截路径穿越（zip 内条目不许逃出目标目录）。"""
    dest = dest.resolve()
    for info in zf.infolist():
        target = (dest / info.filename).resolve()
        if target != dest and dest not in target.parents:
            raise WorkflowError(f"zip 内含越界路径，已拒绝导入: {info.filename}")
    zf.extractall(dest)


def import_package(zip_path: Path, base_dir: Path,
                     known_agents: set[str] | None = None,
                     known_skills: set[str] | None = None) -> WorkflowPackage:
    """把一个 zip 工作流包导入 base_dir：解开 → 定位清单 → 校验 → 落位。

    zip 结构两种都认：workflow.yaml 在根，或在唯一一层顶层目录里。
    校验不过时不落位、抛 WorkflowError 汇总全部问题；同 id 已存在时拒绝
    覆盖（先删旧包再导入，避免静默换包）。
    """
    zip_path = Path(zip_path)
    base_dir = Path(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    staging = base_dir / ".import_staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            _safe_extract(zf, staging)
        root = staging
        if not (root / MANIFEST_NAME).exists():
            subs = [p for p in staging.iterdir() if p.is_dir()
                    and (p / MANIFEST_NAME).exists()]
            if len(subs) == 1:
                root = subs[0]
            else:
                raise WorkflowError(
                    "zip 里找不到 workflow.yaml（应在根目录或唯一顶层目录里）")
        pkg = load_package(root, known_agents=known_agents,
                           known_skills=known_skills)
        if not pkg.valid:
            raise WorkflowError("导入的工作流包校验未通过：\n"
                                + "\n".join(pkg.errors))
        dest = base_dir / pkg.id
        if dest.exists():
            raise WorkflowError(
                f"同 id 的工作流包已存在: {pkg.id}（{dest}）；"
                "请先删除旧包再导入，不静默覆盖")
        shutil.move(str(root), str(dest))
        return load_package(dest, known_agents=known_agents,
                            known_skills=known_skills)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


# ================= 解析：当前项目该用哪个包 =================

def resolve_package(root: Path | None = None,
                    project_dir: Path | None = None,
                    workflow_id: str | None = None,
                    known_agents: set[str] | None = None,
                    known_skills: set[str] | None = None) -> WorkflowPackage:
    """解析要用的工作流包，优先级：显式 workflow_id > 项目 state 里记录的
    workflow_id / pipeline_id > app.yaml 的 default_workflow。

    root 为应用根目录；工作流目录与默认包名从 config/app.yaml 读
    （app.workflows_dir / app.default_workflow，缺省 workflows/ 与无默认）。
    """
    from .config_loader import load_config  # 延迟导入，避免模块级循环

    root = Path(root) if root else APP_ROOT
    cfg = load_config(root)
    app = cfg.app.get("app") or {}
    raw_dir = app.get("workflows_dir", "./workflows")
    base = Path(raw_dir)
    if not base.is_absolute():
        base = root / base
    reg = WorkflowRegistry.scan(base, known_agents=known_agents,
                                known_skills=known_skills)
    chosen = workflow_id
    if not chosen and project_dir is not None:
        state_path = Path(project_dir) / "state.json"
        if state_path.exists():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                state = {}
            chosen = state.get("workflow_id") or state.get("pipeline_id") \
                or None
    if not chosen:
        chosen = app.get("default_workflow") or None
    if not chosen:
        raise WorkflowError(
            "未指定工作流包，且 app.yaml 未配置 default_workflow；"
            f"可用包：{', '.join(reg.ids()) or '（无）'}")
    return reg.require(str(chosen))
