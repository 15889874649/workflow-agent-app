"""Skills 加载系统。

一个 skill = skills/ 下一个文件夹：
    <skill>/SKILL.md            （必需：YAML frontmatter 元数据 + 正文说明/指令）
    <skill>/scripts/*.py        （可选：可被调用的脚本，入口函数 run(payload) -> dict）
    <skill>/其它资源文件         （可选）

frontmatter 字段：name（必需，唯一）、display_name、description、steps（适用步骤 id 列表）、enabled。
启用/禁用：frontmatter 的 enabled 为默认值，运行时可用 SkillRegistry.set_enabled 覆盖
（例如由 app 配置或管线步骤决定）。
"""
from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class Skill:
    name: str
    display_name: str = ""
    description: str = ""
    steps: list[str] = field(default_factory=list)
    enabled: bool = True
    body: str = ""                 # SKILL.md 正文（给 Agent 的指令文本）
    folder: Path | None = None

    def script_path(self, script: str = "check") -> Path | None:
        if not self.folder:
            return None
        p = self.folder / "scripts" / f"{script}.py"
        return p if p.exists() else None


def _parse_skill_md(text: str) -> tuple[dict[str, Any], str]:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.DOTALL)
    if not m:
        return {}, text
    meta = yaml.safe_load(m.group(1)) or {}
    return meta, m.group(2).strip()


class SkillRegistry:
    def __init__(self) -> None:
        self._skills: dict[str, Skill] = {}
        self.load_errors: list[str] = []

    # ---------- 扫描加载 ----------
    @classmethod
    def load(cls, skills_dir: Path) -> "SkillRegistry":
        reg = cls()
        if not skills_dir.exists():
            return reg
        for folder in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
            md = folder / "SKILL.md"
            if not md.exists():
                continue
            try:
                meta, body = _parse_skill_md(md.read_text(encoding="utf-8"))
                name = meta.get("name")
                if not name:
                    reg.load_errors.append(f"{folder.name}: SKILL.md 缺少 name，已跳过")
                    continue
                reg._skills[str(name)] = Skill(
                    name=str(name),
                    display_name=meta.get("display_name", ""),
                    description=meta.get("description", ""),
                    steps=list(meta.get("steps") or []),
                    enabled=bool(meta.get("enabled", True)),
                    body=body,
                    folder=folder,
                )
            except Exception as e:  # 单个 skill 坏了不影响其它
                reg.load_errors.append(f"{folder.name}: 加载失败 {e}")
        return reg

    # ---------- 查询与启停 ----------
    def list(self) -> list[Skill]:
        return list(self._skills.values())

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def set_enabled(self, name: str, enabled: bool) -> bool:
        s = self._skills.get(name)
        if not s:
            return False
        s.enabled = enabled
        return True

    def for_step(self, step_id: str) -> list[Skill]:
        return [s for s in self._skills.values()
                if s.enabled and (not s.steps or step_id in s.steps)]

    # ---------- 调用 ----------
    def call(self, name: str, payload: dict[str, Any] | None = None,
             script: str = "check") -> dict[str, Any]:
        """调用 skill 的脚本入口 run(payload)。无脚本时返回其指令正文。"""
        s = self._skills.get(name)
        if not s:
            return {"ok": False, "error": f"skill 不存在: {name}"}
        if not s.enabled:
            return {"ok": False, "error": f"skill 已禁用: {name}"}
        path = s.script_path(script)
        if path is None:
            return {"ok": True, "skill": name, "instructions": s.body}
        spec = importlib.util.spec_from_file_location(f"skill_{name}_{script}", path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        run = getattr(module, "run", None)
        if run is None:
            return {"ok": False, "error": f"skill {name} 的脚本缺少 run()"}
        result = run(payload or {})
        return {"ok": True, "skill": name, "result": result}
