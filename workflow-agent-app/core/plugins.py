"""插件系统。

一个插件 = plugins/ 下一个文件夹：
    <plugin>/plugin.yaml   元数据：name / display_name / entry（入口文件名）/ enabled / hooks（声明关心的钩子）
    <plugin>/<entry>.py     入口模块，提供 register() -> dict{钩子名: 可调用} 或同名函数属性

钩子（事件）：
    on_pipeline_start / on_step_start / on_step_end / on_pipeline_end
分发约定：manager.dispatch(event, context) 依次调用关心该事件的插件；
单个插件抛错会被隔离（记录到 manager.errors 并继续），绝不拖垮主流程。
"""
from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

HOOKS = ("on_pipeline_start", "on_step_start", "on_step_end", "on_pipeline_end")


@dataclass
class Plugin:
    name: str
    display_name: str = ""
    enabled: bool = True
    hooks: dict[str, Callable] = field(default_factory=dict)
    folder: Path | None = None


class PluginManager:
    def __init__(self) -> None:
        self._plugins: dict[str, Plugin] = {}
        self.errors: list[str] = []
        self.load_errors: list[str] = []

    @classmethod
    def load(cls, plugins_dir: Path) -> "PluginManager":
        mgr = cls()
        if not plugins_dir.exists():
            return mgr
        for folder in sorted(p for p in plugins_dir.iterdir() if p.is_dir()):
            meta_file = folder / "plugin.yaml"
            if not meta_file.exists():
                continue
            try:
                meta = yaml.safe_load(meta_file.read_text(encoding="utf-8")) or {}
                name = meta.get("name")
                if not name:
                    mgr.load_errors.append(f"{folder.name}: plugin.yaml 缺少 name，已跳过")
                    continue
                plugin = Plugin(name=str(name),
                                display_name=meta.get("display_name", ""),
                                enabled=bool(meta.get("enabled", True)),
                                folder=folder)
                if plugin.enabled:
                    entry = meta.get("entry", "plugin.py")
                    entry_path = folder / entry
                    spec = importlib.util.spec_from_file_location(
                        f"plugin_{name}", entry_path)
                    module = importlib.util.module_from_spec(spec)
                    assert spec and spec.loader
                    spec.loader.exec_module(module)
                    hooks: dict[str, Callable] = {}
                    register = getattr(module, "register", None)
                    if callable(register):
                        hooks = dict(register() or {})
                    else:
                        for h in HOOKS:
                            fn = getattr(module, h, None)
                            if callable(fn):
                                hooks[h] = fn
                    # plugin.yaml 声明了 hooks 时只保留声明的；未声明则全收
                    declared = meta.get("hooks")
                    if declared:
                        hooks = {k: v for k, v in hooks.items() if k in declared}
                    plugin.hooks = hooks
                mgr._plugins[plugin.name] = plugin
            except Exception as e:  # 坏插件只记录，不中断加载
                mgr.load_errors.append(f"{folder.name}: 加载失败 {e}")
        return mgr

    def list(self) -> list[Plugin]:
        return list(self._plugins.values())

    def get(self, name: str) -> Plugin | None:
        return self._plugins.get(name)

    def set_enabled(self, name: str, enabled: bool) -> bool:
        p = self._plugins.get(name)
        if not p:
            return False
        p.enabled = enabled
        return True

    def dispatch(self, event: str, context: dict[str, Any] | None = None) -> int:
        """分发事件给所有启用的插件；返回成功调用数。单个插件抛错被隔离记录。"""
        ctx = context or {}
        ok = 0
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            fn = plugin.hooks.get(event)
            if fn is None:
                continue
            try:
                fn(ctx)
                ok += 1
            except Exception as e:
                self.errors.append(f"插件 {plugin.name} 在 {event} 抛错（已隔离）: {e}")
        return ok
