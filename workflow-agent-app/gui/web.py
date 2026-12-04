"""GUI HTTP 服务（标准库 http.server，零新增依赖）。

- 监听地址/端口：--host/--port 参数 > 环境变量 > app.yaml gui_host/gui_port
  > 默认 127.0.0.1:8765；端口被占用时自动顺延（最多 +50）。
- 访问保护：设了口令（环境变量 WORKFLOW_GUI_PASSWORD 或
  config/gui_password.txt）时，除登录页与静态资源外全部要登录会话；
  对外监听（非 127.0.0.1）又没设口令时，启动日志与每页顶部红字警告。
- 路由全部经 gui/actions.py 的引擎 API，不在本层碰 state 文件。
"""
from __future__ import annotations

import json
import mimetypes
import threading
import time
import webbrowser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import actions, views

SESSION_COOKIE = "waa_session"


def _first(form: dict[str, list[str]]) -> dict[str, str]:
    return {k: (v[0] if v else "") for k, v in form.items()}


def _parse_multipart(body: bytes, content_type: str) -> tuple[str, bytes]:
    """够用的 multipart 解析：取第一个文件字段的 (文件名, 内容)。"""
    m = "boundary=" in content_type and content_type.split("boundary=", 1)[1]
    if not m:
        return "", b""
    boundary = ("--" + m.strip().strip('"')).encode()
    for part in body.split(boundary):
        if b"filename=" not in part:
            continue
        head, _, data = part.partition(b"\r\n\r\n")
        if not _:
            continue
        fname = ""
        for token in head.decode("utf-8", "replace").split(";"):
            token = token.strip()
            if token.startswith("filename="):
                fname = token[len("filename="):].strip().strip('"')
        if data.endswith(b"\r\n"):
            data = data[:-2]
        return fname, data
    return "", b""


class GuiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, root: Path):
        self.root = Path(root)
        self.cfg = actions.gui_config(self.root)
        super().__init__(addr, _Handler)

    def refresh_cfg(self) -> None:
        """口令变更后刷新配置：保留实际绑定的 host/port，其余重算。"""
        host, port = self.cfg.get("host"), self.cfg.get("port")
        self.cfg = actions.gui_config(self.root)
        if host is not None:
            self.cfg["host"] = host
        if port is not None:
            self.cfg["port"] = port
        self.cfg["public_bind"] = self.cfg["host"] not in (
            "127.0.0.1", "::1", "localhost")
        self.cfg["warn_no_password"] = bool(
            self.cfg["public_bind"] and not self.cfg["password"])


class _Handler(BaseHTTPRequestHandler):
    server: GuiServer
    protocol_version = "HTTP/1.1"

    # ---------- 基础设施 ----------
    def log_message(self, fmt, *args):  # 只打路径与状态，不打查询串里的敏感项
        path = urlparse(self.path).path
        print(f"[gui] {self.command} {path} -> {fmt % args}")

    @property
    def cfg(self) -> dict[str, Any]:
        return self.server.cfg

    def _send(self, code: int, body: str | bytes,
              ctype: str = "text/html; charset=utf-8",
              headers: dict[str, str] | None = None) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str,
                  headers: dict[str, str] | None = None) -> None:
        self._send(HTTPStatus.SEE_OTHER, "", headers={
            "Location": location, **(headers or {})})

    def _authed(self) -> bool:
        pw = self.cfg["password"]
        if not pw:
            return True
        raw = self.headers.get("Cookie") or ""
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return False
        morsel = cookie.get(SESSION_COOKIE)
        return actions.verify_session(pw, morsel.value if morsel else None)

    def _page(self, title: str, active: str, body: str, flash: str = "",
              flash_err: bool = False) -> str:
        return views.shell(title, active, body,
                           warn_no_password=self.cfg["warn_no_password"],
                           flash=flash, flash_err=flash_err)

    def _flash_redirect(self, location: str, msg: str, err: bool) -> None:
        sep = "&" if "?" in location else "?"
        self._redirect(f"{location}{sep}flash={quote(msg)}"
                       f"&ferr={'1' if err else '0'}")

    # ---------- GET ----------
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = _first(parse_qs(parsed.query))
        root = self.server.root
        try:
            if path == "/static/style.css":
                return self._send(200, views.CSS, "text/css; charset=utf-8")
            if path == "/static/app.js":
                return self._send(200, views.JS,
                                  "application/javascript; charset=utf-8")
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if path == "/login":
                if not self.cfg["password"] or self._authed():
                    return self._redirect("/projects")
                return self._send(200, views.login_page())
            if path == "/logout":
                return self._redirect("/login", headers={
                    "Set-Cookie": f"{SESSION_COOKIE}=; Path=/; Max-Age=0"})
            if not self._authed():
                return self._redirect("/login")
            if path in ("/", "/projects"):
                body = views.projects_page(actions.list_projects(root))
                return self._send(200, self._page(
                    "项目", "projects", body,
                    flash=query.get("flash", ""),
                    flash_err=query.get("ferr") == "1"))
            if path == "/projects/new":
                _, _, _, wf_reg = actions.load_registries(root)
                pkgs = [{"id": p.id, "name": p.name, "version": p.version}
                        for p in wf_reg.list(valid_only=True)]
                return self._send(200, self._page(
                    "新建项目", "projects", views.new_project_page(pkgs)))
            if path == "/workflows":
                _, _, _, wf_reg = actions.load_registries(root)
                pkgs = [{"id": p.id, "name": p.name, "version": p.version,
                         "description": p.description, "valid": p.valid,
                         "errors": p.errors, "steps": p.steps,
                         "gates": p.gates} for p in wf_reg.list()]
                return self._send(200, self._page(
                    "工作流包", "workflows", views.workflows_page(pkgs),
                    flash=query.get("flash", ""),
                    flash_err=query.get("ferr") == "1"))
            if path == "/platform":
                return self._send(200, self._page(
                    "平台", "platform",
                    views.platform_page(actions.platform_data(root)),
                    flash=query.get("flash", ""),
                    flash_err=query.get("ferr") == "1"))
            if path == "/settings":
                return self._send(200, self._page(
                    "设置", "settings", views.settings_page(
                        _settings_data(root, self.cfg)),
                    flash=query.get("flash", ""),
                    flash_err=query.get("ferr") == "1"))
            if path.startswith("/project/"):
                return self._project_get(path, query)
            if path.startswith("/files/"):
                return self._file_get(path)
            return self._send(404, self._page("404", "",
                                              "<h1>页面不存在</h1>"))
        except BrokenPipeError:
            pass
        except Exception as e:  # 页面级兜底：报错如实显示，不吞
            return self._send(500, self._page(
                "出错", "", f"<h1>出错了</h1><pre>{e}</pre>"))

    def _project_get(self, path: str, query: dict[str, str]):
        root = self.server.root
        rest = path[len("/project/"):]
        parts = rest.split("/", 1)
        name = parts[0]
        sub = parts[1] if len(parts) > 1 else ""
        if sub.startswith("view/"):
            rel = sub[len("view/"):]
            pdir = actions._safe_project_dir(root, name)
            if pdir is None:
                return self._send(404, "项目不存在")
            target = (pdir / rel).resolve()
            if target.parent != pdir.resolve() and \
                    pdir.resolve() not in target.parents:
                return self._send(403, "路径越界")
            if not target.exists() or not target.is_file():
                return self._send(404, "文件不存在")
            text = target.read_text(encoding="utf-8", errors="replace")
            return self._send(200, self._page(
                rel, "projects", views.artifact_page(name, rel, text)))
        if sub == "runstatus":
            st = actions.RUNS.status(name)
            return self._send(200, json.dumps(st, ensure_ascii=False),
                              "application/json; charset=utf-8")
        if sub:
            return self._send(404, "页面不存在")
        d = actions.project_detail(root, name)
        if d is None:
            return self._send(404, self._page("404", "projects",
                                              "<h1>项目不存在</h1>"))
        body = views.project_page(d, actions.RUNS.status(name),
                                  tab=query.get("tab", "steps"))
        return self._send(200, self._page(
            name, "projects", body, flash=query.get("flash", ""),
            flash_err=query.get("ferr") == "1"))

    def _file_get(self, path: str):
        root = self.server.root
        rest = path[len("/files/"):]
        name, _, rel = rest.partition("/")
        pdir = actions._safe_project_dir(root, name)
        if pdir is None or not rel:
            return self._send(404, "不存在")
        target = (pdir / rel).resolve()
        base = pdir.resolve()
        if target != base and base not in target.parents:
            return self._send(403, "路径越界")
        if not target.exists() or not target.is_file():
            return self._send(404, "不存在")
        ctype = mimetypes.guess_type(target.name)[0] or \
            "application/octet-stream"
        return self._send(200, target.read_bytes(), ctype)

    # ---------- POST ----------
    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        root = self.server.root
        length = int(self.headers.get("Content-Length") or 0)
        body_bytes = self.rfile.read(length) if length else b""
        try:
            if path == "/login":
                form = _first(parse_qs(body_bytes.decode("utf-8", "replace")))
                pw = self.cfg["password"]
                if pw and actions.check_password(pw, form.get("password", "")):
                    token = actions.session_token(pw)
                    return self._redirect("/projects", headers={
                        "Set-Cookie": f"{SESSION_COOKIE}={token}; Path=/; "
                                      "HttpOnly; SameSite=Lax"})
                time.sleep(0.6)
                return self._send(401, views.login_page("口令不对，请重试"))
            if not self._authed():
                return self._redirect("/login")
            ctype = self.headers.get("Content-Type") or ""
            if path == "/workflows/import":
                fname, data = _parse_multipart(body_bytes, ctype)
                ok, msg = actions.import_workflow(root, data, fname)
                return self._flash_redirect("/workflows", msg, not ok)
            form = _first(parse_qs(body_bytes.decode("utf-8", "replace")))
            if path == "/platform/agent/toggle":
                ok, msg = actions.set_agent_enabled(
                    root, form.get("agent_id", ""),
                    form.get("enabled") == "1")
                return self._flash_redirect("/platform", msg, not ok)
            if path.startswith("/platform/agent/edit/"):
                agent_id = path[len("/platform/agent/edit/"):]
                ok, msg = actions.update_agent(root, agent_id, form)
                return self._flash_redirect("/platform", msg, not ok)
            if path == "/projects/new":
                _, _, _, wf_reg = actions.load_registries(root)
                name, err = actions.create_project(root, form)
                if err:
                    pkgs = [{"id": p.id, "name": p.name,
                             "version": p.version}
                            for p in wf_reg.list(valid_only=True)]
                    return self._send(200, self._page(
                        "新建项目", "projects",
                        views.new_project_page(pkgs, err)))
                return self._flash_redirect(
                    f"/project/{quote(name)}", f"项目「{name}」已创建", False)
            if path == "/settings/secrets":
                msg = actions.save_secrets(root, form)
                return self._flash_redirect("/settings", msg, False)
            if path == "/settings/app":
                msg = actions.save_app_settings(root, form)
                ok = not msg.startswith(("配置值", "image_provider",
                                         "gui_port"))
                return self._flash_redirect("/settings", msg, not ok)
            if path == "/settings/password":
                msg = actions.save_gui_password(root, form)
                self.server.refresh_cfg()  # 口令即时生效，保留实际绑定地址
                return self._flash_redirect("/settings", msg, False)
            if path.startswith("/project/"):
                rest = path[len("/project/"):]
                name, _, sub = rest.partition("/")
                if sub == "run":
                    ok, msg = actions.RUNS.start(
                        root, name, mock=form.get("mock") == "1")
                    return self._flash_redirect(
                        f"/project/{quote(name)}", msg, not ok)
                if sub.startswith("gate/"):
                    gate_id, _, action = sub[len("gate/"):].partition("/")
                    ok, msg = actions.gate_action(root, name, gate_id,
                                                  action, form)
                    return self._flash_redirect(
                        f"/project/{quote(name)}?tab=gates", msg, not ok)
            return self._send(404, "页面不存在")
        except BrokenPipeError:
            pass
        except Exception as e:
            return self._send(500, self._page(
                "出错", "", f"<h1>出错了</h1><pre>{e}</pre>"))


def _settings_data(root: Path,
                   gui_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    from core.config_loader import load_config

    cfg = load_config(root)
    _, _, _, wf_reg = actions.load_registries(root)
    profiles = actions.profiles_data(root)
    app = dict(cfg.app.get("app") or {})
    return {"profiles": profiles, "file_keys": actions.file_key_names(root),
            "secrets": actions.secrets_status(root), "app": app,
            "workflow_ids": wf_reg.ids(),
            "doctor": actions.doctor_text(root),
            "gui": gui_cfg or actions.gui_config(root)}


# ================= 启动 =================

def make_server(root: Path, host: str | None = None,
                port: int | None = None) -> tuple[GuiServer, str, int]:
    """建服务并选定实际端口（被占用顺延，最多 +50）；返回 (服务, host, port)。"""
    cfg = actions.gui_config(root)
    host = host or cfg["host"]
    want = port if port is not None else cfg["port"]
    last_err: Exception | None = None
    for candidate in range(want, want + 51):
        try:
            srv = GuiServer((host, candidate), root)
            # 有效监听地址以实际绑定为准（--host 参数可能覆盖配置）：
            # public 判定与无口令警告必须按有效地址重算，不能只看配置文件。
            srv.cfg = {**srv.cfg, "host": host, "port": candidate}
            srv.cfg["public_bind"] = host not in (
                "127.0.0.1", "::1", "localhost")
            srv.cfg["warn_no_password"] = bool(
                srv.cfg["public_bind"] and not srv.cfg["password"])
            return srv, host, candidate
        except OSError as e:
            last_err = e
    raise RuntimeError(f"端口 {want} 起连续 51 个端口都被占用：{last_err}")


def serve(root: Path, host: str | None = None, port: int | None = None,
          open_browser: bool = True) -> int:
    srv, host, actual_port = make_server(root, host, port)
    cfg = srv.cfg
    url = f"http://{host}:{actual_port}/"
    print("=" * 60)
    print("故事短片工坊 · workflow-agent-app 图形界面")
    print(f"地址：{url}")
    if cfg["public_bind"]:
        print("模式：部署模式（对外监听）")
        if cfg["password"]:
            print(f"访问口令：已设置（来源 {cfg['password_source']}），"
                  "打开页面需登录")
        else:
            print("⚠⚠ 警告：无口令对外暴露！当前未设访问口令，任何人打开"
                  "这个地址都能填密钥、触发付费真跑。请立即设置环境变量 "
                  "WORKFLOW_GUI_PASSWORD 或在「设置」页设口令，"
                  "并建议置于反向代理 / HTTPS 之后。")
    else:
        print("模式：本地模式（仅本机可访问"
              + ("，已设口令" if cfg["password"] else "，免口令") + "）")
    print("按 Ctrl+C 停止。")
    print("=" * 60)
    if open_browser:
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        srv.server_close()
    return 0
