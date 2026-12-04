"""项目存储层：一个项目 = 一个目录，状态与产物都落盘，便于断点续跑与事后检查。

目录约定：
    <project>/
      state.json          管线运行状态（每步 status/artifact/agent 等）
      artifacts/          每步产物文本（<step_id>.md）
      runs/               Agent 运行轨迹（每条一个 run_*.json + runs.jsonl 索引）
      asset_registry.json 资产注册表（Step 5 定稿，名字锁死的唯一口径）
      logs/               预留：运行日志
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


class ProjectStore:
    def __init__(self, project_dir: Path, state_filename: str = "state.json"):
        self.project_dir = Path(project_dir)
        self.state_path = self.project_dir / state_filename
        self.artifacts_dir = self.project_dir / "artifacts"
        self.logs_dir = self.project_dir / "logs"
        for d in (self.project_dir, self.artifacts_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def runs_dir(self) -> Path:
        """Agent 运行轨迹目录（访问时惰性创建）。"""
        d = self.project_dir / "runs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---------- 状态 ----------
    def load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {}
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_state(self, state: dict[str, Any]) -> Path:
        self.state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.state_path

    # ---------- 产物 ----------
    def write_artifact(self, step_id: str, text: str, suffix: str = ".md") -> Path:
        path = self.artifacts_dir / f"{step_id}{suffix}"
        path.write_text(text, encoding="utf-8")
        return path

    def read_artifact(self, step_id: str, suffix: str = ".md") -> str | None:
        path = self.artifacts_dir / f"{step_id}{suffix}"
        return path.read_text(encoding="utf-8") if path.exists() else None

    # ---------- 通用 JSON ----------
    def write_json(self, name: str, data: Any) -> Path:
        path = self.project_dir / name
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return path

    def read_json(self, name: str) -> Any | None:
        path = self.project_dir / name
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    # ---------- 资产注册表 ----------
    @property
    def registry_path(self) -> Path:
        return self.project_dir / REGISTRY_FILENAME

    def save_registry(self, registry: dict[str, Any]) -> Path:
        """定稿写入注册表。写入前先自检，硬错误直接抛 ValueError，不让脏数据落盘。"""
        errors = [i for i in validate_registry(registry) if i["level"] == "error"]
        if errors:
            raise ValueError("注册表校验未通过：" +
                             "；".join(i["message"] for i in errors))
        return self.write_json(REGISTRY_FILENAME, registry)

    def load_registry(self) -> dict[str, Any] | None:
        return self.read_json(REGISTRY_FILENAME)


# ================= 资产注册表（约束层第 1 件：名字锁死） =================
#
# 注册表结构：
#   {"version": 1,
#    "assets": [{"id": "character_1", "type": "character", "name": "标准名",
#                "description": "外观描述", "state_lock": "状态锁定",
#                "panels": ["S15-001", ...]}, ...]}
# id 规范：<type>_<序号>，type ∈ character/location/item，序号从 1 起按类型递增。
# 注册表是全项目唯一的名字口径：下游只能按 id 引用，名字由程序回填。

REGISTRY_FILENAME = "asset_registry.json"
ASSET_TYPES = ("character", "location", "item")
_ID_RE = re.compile(r"^(character|location|item)_(\d+)$")


def empty_registry() -> dict[str, Any]:
    return {"version": 1, "assets": []}


def make_asset_id(asset_type: str, index: int) -> str:
    if asset_type not in ASSET_TYPES:
        raise ValueError(f"未知资产类型: {asset_type}")
    return f"{asset_type}_{index}"


def next_asset_id(registry: dict[str, Any], asset_type: str) -> str:
    used = []
    for a in registry.get("assets", []):
        m = _ID_RE.match(str(a.get("id", "")))
        if m and m.group(1) == asset_type:
            used.append(int(m.group(2)))
    return make_asset_id(asset_type, (max(used) + 1) if used else 1)


def validate_registry(registry: dict[str, Any]) -> list[dict[str, str]]:
    """注册表结构自检。返回问题清单 [{level: error|warning, message}]。

    error（硬错误，禁止落盘）：id 格式/类型不符、id 重复、标准名重复、
    必填字段（name/description/state_lock）缺失或为空、panels 不是列表。
    warning（提示）：同类型内名字互为子串等疑似同物异名，见 find_merge_candidates。
    """
    issues: list[dict[str, str]] = []
    assets = registry.get("assets")
    if not isinstance(assets, list):
        return [{"level": "error", "message": "注册表 assets 不是列表"}]
    seen_ids: dict[str, int] = {}
    seen_names: dict[str, int] = {}
    for idx, a in enumerate(assets):
        label = f"assets[{idx}]"
        if not isinstance(a, dict):
            issues.append({"level": "error", "message": f"{label} 不是对象"})
            continue
        aid, atype, name = a.get("id"), a.get("type"), a.get("name")
        m = _ID_RE.match(str(aid or ""))
        if not m:
            issues.append({"level": "error",
                           "message": f"{label} id 格式不规范: {aid!r}（应为 <type>_<序号>）"})
        elif m.group(1) != atype:
            issues.append({"level": "error",
                           "message": f"{label} id 前缀 {m.group(1)} 与 type {atype} 不一致"})
        if atype not in ASSET_TYPES:
            issues.append({"level": "error", "message": f"{label} type 不合法: {atype!r}"})
        if aid in seen_ids:
            issues.append({"level": "error", "message": f"{label} id 重复: {aid}"})
        seen_ids[str(aid)] = idx
        if not str(name or "").strip():
            issues.append({"level": "error", "message": f"{label} 标准名为空"})
        elif name in seen_names:
            issues.append({"level": "error",
                           "message": f"标准名重复: {name}（assets[{seen_names[name]}] 与 {label}）"})
        else:
            seen_names[str(name)] = idx
        for field_name in ("description", "state_lock"):
            if not str(a.get(field_name) or "").strip():
                issues.append({"level": "error",
                               "message": f"{label}（{name}）字段 {field_name} 缺失或为空"})
        if not isinstance(a.get("panels"), list):
            issues.append({"level": "error",
                           "message": f"{label}（{name}）panels 必须是列表"})
    for cand in find_merge_candidates(registry):
        issues.append({"level": "warning", "message": cand["message"]})
    return issues


def find_merge_candidates(registry: dict[str, Any]) -> list[dict[str, str]]:
    """同物异名归并提示（启发式，只提示不拦截）。

    规则：同类型内，两个标准名互为子串（如「女孩」⊂「小女孩」），
    或去掉常见量词/后缀后相同，极可能是同一个资产的两种写法。
    """
    out: list[dict[str, str]] = []
    assets = [a for a in registry.get("assets", []) if isinstance(a, dict)]
    for i in range(len(assets)):
        for j in range(i + 1, len(assets)):
            a, b = assets[i], assets[j]
            if a.get("type") != b.get("type"):
                continue
            na, nb = str(a.get("name") or ""), str(b.get("name") or "")
            if not na or not nb or na == nb:
                continue
            if na in nb or nb in na:
                longer, shorter = (na, nb) if len(na) > len(nb) else (nb, na)
                out.append({
                    "a": na, "b": nb,
                    "message": f"疑似同物异名：「{shorter}」是「{longer}」的子串，"
                               f"建议归并为「{longer}」并统一引用",
                })
    return out


def derive_panels_from_groups(groups: list[dict[str, Any]]) -> dict[str, list[str]]:
    """按分镜组的 selected 名单反查每个资产的出场组号（Step 5 定稿口径）。

    groups: [{gid, location, characters:[...], items:[...]}]
    返回 {资产标准名: [gid, ...]}（按组序）。出场名单只能由程序这样生成，不许手填。
    """
    panels: dict[str, list[str]] = {}
    for g in groups:
        gid = g.get("gid")
        names: list[str] = []
        if g.get("location"):
            names.append(str(g["location"]))
        names += [str(x) for x in (g.get("characters") or [])]
        names += [str(x) for x in (g.get("items") or [])]
        for n in names:
            panels.setdefault(n, [])
            if gid not in panels[n]:
                panels[n].append(gid)
    return panels
