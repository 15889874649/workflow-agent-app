"""配置加载与密钥解析。

约定：
- 配置全部来自 config/*.yaml（PyYAML）。
- 明文密钥永不写进 yaml。profile 的 key_source 只允许两种来源：
  1) type=env  —— 只写环境变量名，运行时从 os.environ 取；
  2) type=file —— 指向本地 secrets 文件（已被 .gitignore 排除）+ 键名。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

APP_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = APP_ROOT / "config"


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@dataclass
class ApiProfile:
    name: str
    protocol: str = "openai_compatible"
    base_url: str = ""
    default_model: str = ""
    key_source: dict[str, Any] = field(default_factory=dict)
    timeout_seconds: float = 60.0

    def resolve_api_key(self, app_root: Path = APP_ROOT) -> str | None:
        """按 key_source 解析密钥；未配置时返回 None（不抛错，交给调用方提示）。"""
        src = self.key_source or {}
        kind = src.get("type")
        if kind == "env":
            name = src.get("name", "")
            return os.environ.get(name) or None
        if kind == "file":
            path = Path(src.get("path", ""))
            if not path.is_absolute():
                path = app_root / path
            key_name = src.get("key", self.name)
            if not path.exists():
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            value = data.get(key_name)
            return str(value) if value else None
        return None

    @property
    def key_configured(self) -> bool:
        return bool(self.resolve_api_key())


@dataclass
class AppConfig:
    root: Path
    app: dict[str, Any]
    profiles: dict[str, ApiProfile]
    agents_raw: list[dict[str, Any]]

    @property
    def workspace_dir(self) -> Path:
        raw = (self.app.get("app") or {}).get("workspace_dir", "./projects")
        p = Path(raw)
        return p if p.is_absolute() else (self.root / p)

    @property
    def workflows_dir(self) -> Path:
        """工作流包目录（引擎扫描入口，见 core/workflows.py）。"""
        raw = (self.app.get("app") or {}).get("workflows_dir", "./workflows")
        p = Path(raw)
        return p if p.is_absolute() else (self.root / p)

    @property
    def default_workflow(self) -> str:
        """默认工作流包 id（app.yaml 的 app.default_workflow，可为空）。"""
        return str((self.app.get("app") or {}).get("default_workflow", "") or "")

    @property
    def default_profile_name(self) -> str:
        return (self.app.get("app") or {}).get("default_profile", "default")


def load_config(root: Path | None = None) -> AppConfig:
    root = root or APP_ROOT
    cfg_dir = root / "config"
    app = _load_yaml(cfg_dir / "app.yaml")
    profiles: dict[str, ApiProfile] = {}
    for item in _load_yaml(cfg_dir / "api_profiles.yaml").get("profiles", []) or []:
        prof = ApiProfile(
            name=item["name"],
            protocol=item.get("protocol", "openai_compatible"),
            base_url=(item.get("base_url") or "").rstrip("/"),
            default_model=item.get("default_model", ""),
            key_source=item.get("key_source") or {},
            timeout_seconds=float(item.get("timeout_seconds", 60)),
        )
        profiles[prof.name] = prof
    agents_raw = _load_yaml(cfg_dir / "agents.yaml").get("agents", []) or []
    # 注意：管线/工作流定义不在引擎配置里——工作流以包的形式放在
    # workflows/ 目录，由 core/workflows.py 扫描加载（引擎对具体工作流零认知）。
    return AppConfig(root=root, app=app, profiles=profiles,
                     agents_raw=agents_raw)
