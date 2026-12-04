"""GUI 页面渲染：服务端拼 HTML，零前端框架。

风格（用户定的参考：剧省互动 JUSHENG 深色电影感）：
- 深炭底色 + 暖金高光（克制使用，只给关键状态与主按钮）；
- 左侧边栏导航、项目卡片（资产图封面）、详情页大图横幅；
- 状态色：通过=青绿、待修正=琥珀、待裁决=红、只读档案=灰。
所有用户数据进页面前一律 html.escape，产物原文走 <pre> 或 md 轻渲染。
"""
from __future__ import annotations

import html
import json
import re
import time
from typing import Any
from urllib.parse import quote

CSS = """
:root{
  --bg:#0a0c10; --bg2:#0e1117; --panel:#12151d; --panel2:#161a24;
  --line:rgba(255,255,255,.08); --line2:rgba(255,255,255,.14);
  --text:#e8e6e1; --muted:#9a958c; --faint:#6b675f;
  --gold:#e3a82b; --gold2:#f5c04e; --green:#3fb97f; --amber:#e08a2e;
  --red:#e05252; --cyan:#4db8c7; --radius:14px;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);
  font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",system-ui,sans-serif;
  font-size:14px;line-height:1.65}
a{color:var(--gold2);text-decoration:none}
a:hover{text-decoration:underline}
.layout{display:flex;min-height:100vh}
/* 侧边栏 */
.side{width:216px;flex:0 0 216px;background:linear-gradient(180deg,#0d1017,#0a0c10);
  border-right:1px solid var(--line);padding:22px 0;position:sticky;top:0;height:100vh}
.brand{padding:0 20px 18px;border-bottom:1px solid var(--line)}
.brand .logo{font-size:17px;font-weight:700;letter-spacing:.12em;color:#fff}
.brand .sub{font-size:11px;color:var(--faint);letter-spacing:.28em;margin-top:2px}
.nav{padding:14px 10px}
.nav a{display:flex;justify-content:space-between;align-items:center;
  padding:9px 12px;border-radius:9px;color:var(--muted);margin-bottom:2px}
.nav a:hover{background:rgba(255,255,255,.04);color:var(--text);text-decoration:none}
.nav a.on{background:rgba(227,168,43,.12);color:var(--gold2)}
.nav .hint{font-size:11px;color:var(--faint)}
.side .foot{padding:14px 20px;color:var(--faint);font-size:11px;
  border-top:1px solid var(--line);margin-top:10px}
/* 主区 */
.main{flex:1;min-width:0;padding:26px 30px 60px;background:
  radial-gradient(1100px 480px at 85% -10%,rgba(227,168,43,.07),transparent 60%),
  radial-gradient(900px 500px at -10% 110%,rgba(77,184,199,.05),transparent 60%),
  var(--bg)}
h1{font-size:22px;margin:0 0 4px;color:#fff;font-weight:650}
h2{font-size:16px;margin:26px 0 10px;color:#fff;font-weight:600}
h3{font-size:14px;margin:16px 0 6px;color:var(--text)}
.lede{color:var(--muted);margin:0 0 18px}
.warnbar{background:linear-gradient(90deg,rgba(224,82,82,.22),rgba(224,82,82,.08));
  border:1px solid rgba(224,82,82,.55);color:#ffb4b4;border-radius:10px;
  padding:10px 14px;margin-bottom:18px;font-weight:600}
.flash{background:rgba(63,185,127,.13);border:1px solid rgba(63,185,127,.4);
  color:#a9e8c8;border-radius:10px;padding:9px 14px;margin-bottom:16px}
.flash.err{background:rgba(224,82,82,.12);border-color:rgba(224,82,82,.45);color:#ffb4b4}
/* 卡片墙 */
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:18px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);
  overflow:hidden;transition:border-color .15s,transform .15s}
.card:hover{border-color:rgba(227,168,43,.45);transform:translateY(-2px)}
.card .cover{height:108px;background:#1a1e28 center 38%/cover;position:relative}
.card .cover .ph{position:absolute;inset:0;display:flex;align-items:center;
  justify-content:center;font-size:34px;color:rgba(255,255,255,.16);
  background:linear-gradient(135deg,#171b26,#0e1118);letter-spacing:.2em}
.card .cover .badge{position:absolute;top:10px;left:10px;background:rgba(0,0,0,.55);
  backdrop-filter:blur(4px);padding:2px 9px;border-radius:20px;font-size:11px;color:#ffd97a}
.card .body{padding:14px 16px 16px}
.card .name{font-size:16px;font-weight:650;color:#fff;margin:0 0 2px}
.card .meta{color:var(--muted);font-size:12px}
.progress{height:6px;background:rgba(255,255,255,.07);border-radius:4px;
  overflow:hidden;margin:10px 0 8px}
.progress i{display:block;height:100%;background:linear-gradient(90deg,var(--gold),var(--gold2))}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.chip{font-size:11px;padding:2px 8px;border-radius:20px;border:1px solid var(--line2);
  color:var(--muted)}
.chip b{color:var(--text);font-weight:600}
/* 状态丸 */
.pill{display:inline-block;font-size:11px;padding:1px 9px;border-radius:20px;
  border:1px solid var(--line2);color:var(--muted);white-space:nowrap}
.pill.done,.pill.passed{color:#8fe3b6;border-color:rgba(63,185,127,.5);background:rgba(63,185,127,.1)}
.pill.running{color:#8fd8e3;border-color:rgba(77,184,199,.5);background:rgba(77,184,199,.1)}
.pill.awaiting_fix{color:#ffcf99;border-color:rgba(224,138,46,.55);background:rgba(224,138,46,.1)}
.pill.pending_user{color:#ffb4b4;border-color:rgba(224,82,82,.6);background:rgba(224,82,82,.12);font-weight:700}
.pill.failed,.pill.blocked{color:#ffb4b4;border-color:rgba(224,82,82,.5);background:rgba(224,82,82,.08)}
.pill.open{color:#ffcf99;border-color:rgba(224,138,46,.5)}
.pill.verified{color:#8fe3b6;border-color:rgba(63,185,127,.5)}
/* 详情 */
.hero{border-radius:16px;overflow:hidden;border:1px solid var(--line);
  background:#141821;position:relative;margin-bottom:20px}
.hero .img{height:128px;background:#1a1e28 center 38%/cover}
.hero .shade{position:absolute;inset:0;background:linear-gradient(180deg,transparent 30%,rgba(5,6,9,.88))}
.hero .txt{position:absolute;left:24px;right:24px;bottom:16px}
.hero .txt .name{font-size:22px;font-weight:700;color:#fff;margin:0}
.hero .txt .meta{color:#cfc9bd;font-size:12.5px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);
  padding:16px 18px;margin-bottom:16px}
.panel>h2,.panel>h3{margin-top:2px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 9px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px;white-space:nowrap}
tr:last-child td{border-bottom:none}
pre{background:#0a0d12;border:1px solid var(--line);border-radius:10px;
  padding:12px 14px;overflow:auto;white-space:pre-wrap;word-break:break-word;
  font-size:12.5px;line-height:1.6;color:#d8d4cc;max-height:520px}
pre.log{max-height:340px}
.md{font-size:13.5px;color:#ddd9d2}
.md h1,.md h2,.md h3{color:#fff}
.md code{background:rgba(255,255,255,.08);padding:0 5px;border-radius:4px;font-size:12px}
.md pre code{background:none;padding:0}
.issue{border:1px solid rgba(224,138,46,.35);background:rgba(224,138,46,.05);
  border-radius:10px;padding:10px 14px;margin:10px 0}
.issue .hd{font-weight:650;color:#ffcf99}
.issue p{margin:4px 0;color:#ddd9d2}
.issue .lb{color:var(--faint);font-size:11px;letter-spacing:.08em}
.gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px}
.gallery figure{margin:0;background:var(--panel2);border:1px solid var(--line);
  border-radius:10px;overflow:hidden}
.gallery img{width:100%;height:150px;object-fit:cover;display:block;background:#000}
.gallery figcaption{padding:7px 10px;font-size:12px;color:var(--muted)}
.gallery figcaption b{color:var(--text)}
/* 表单与按钮 */
label.f{display:block;margin:10px 0 4px;color:var(--muted);font-size:12.5px}
input[type=text],input[type=password],input[type=number],select,textarea{
  width:100%;background:#0c0f15;border:1px solid var(--line2);color:var(--text);
  border-radius:9px;padding:8px 11px;font-size:13.5px;font-family:inherit}
textarea{resize:vertical}
.btn{display:inline-block;background:linear-gradient(180deg,var(--gold2),var(--gold));
  color:#1a1405;border:none;font-weight:700;padding:8px 18px;border-radius:9px;
  cursor:pointer;font-size:13.5px}
.btn:hover{filter:brightness(1.07)}
.btn.ghost{background:transparent;color:var(--gold2);border:1px solid rgba(227,168,43,.5)}
.btn.danger{background:transparent;color:#ff9c9c;border:1px solid rgba(224,82,82,.55)}
.btn.small{padding:5px 12px;font-size:12.5px}
.btn:disabled{opacity:.45;cursor:not-allowed}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 18px}
/* 紧凑横向步骤轨（详情页） */
.steptrack{display:flex;align-items:flex-start;overflow-x:auto;
  background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);
  padding:12px 16px 10px}
.tnode{display:flex;flex-direction:column;align-items:center;gap:2px;
  min-width:72px;text-align:center}
.tnode .dot{width:11px;height:11px;border-radius:50%;background:#3a4050;
  border:2px solid #565e70}
.tnode.done .dot{background:var(--green);border-color:var(--green)}
.tnode.running .dot{background:var(--cyan);border-color:var(--cyan)}
.tnode.failed .dot{background:var(--red);border-color:var(--red)}
.tnode .tname{font-size:12px;color:var(--text);white-space:nowrap}
.tnode .tstat{font-size:10.5px;color:var(--faint);white-space:nowrap}
.tsep{flex:1;height:2px;background:var(--line2);margin-top:6px;min-width:12px}
/* 详情页标签页（吸顶子导航，服务端按 ?tab= 只渲染当前页签） */
.tabs{display:flex;gap:6px;margin:14px 0;border-bottom:1px solid var(--line);
  position:sticky;top:0;background:var(--bg);padding-top:8px;z-index:6}
.tabs a{padding:7px 18px;border:1px solid transparent;border-bottom:none;
  border-radius:10px 10px 0 0;color:var(--muted);font-size:13.5px}
.tabs a:hover{text-decoration:none;color:var(--text)}
.tabs a.on{background:var(--panel);border-color:var(--line);color:var(--gold2);
  font-weight:650;margin-bottom:-1px}
/* 设置页两列卡片布局 */
.cols2{display:grid;grid-template-columns:1fr 1fr;gap:16px;align-items:start}
@media (max-width:1100px){.cols2{grid-template-columns:1fr}}
pre.doc{max-height:280px}
/* 平台页紧凑表格与单行截断（仅平台页使用，不影响其它页） */
table.tight th,table.tight td{padding:5px 8px}
.clamp1{display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical;overflow:hidden}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:0 14px}
details{margin:6px 0}
summary{cursor:pointer;color:var(--gold2);font-size:12.5px}
.mut{color:var(--muted)} .small{font-size:12px} .faint{color:var(--faint)}
.kv{display:flex;gap:8px;flex-wrap:wrap}
.login-wrap{display:flex;align-items:center;justify-content:center;min-height:100vh;
  background:radial-gradient(800px 400px at 50% 20%,rgba(227,168,43,.09),transparent 60%),var(--bg)}
.login-card{width:360px;background:var(--panel);border:1px solid var(--line2);
  border-radius:16px;padding:28px 26px}
.login-card .logo{font-size:19px;font-weight:700;letter-spacing:.12em;color:#fff;text-align:center}
.login-card .sub{text-align:center;color:var(--faint);font-size:11px;letter-spacing:.3em;margin:4px 0 18px}
"""

JS = """
function pollRun(name){
  var el=document.getElementById('runlog'); if(!el) return;
  var st=document.getElementById('runstatus');
  function tick(){
    fetch('/project/'+encodeURIComponent(name)+'/runstatus')
      .then(function(r){return r.json();})
      .then(function(d){
        el.textContent=d.lines.join('\\n');
        el.scrollTop=el.scrollHeight;
        if(st) st.textContent=d.running?'运行中…':(d.result||'');
        if(d.running) setTimeout(tick,1500);
      }).catch(function(){ setTimeout(tick,3000); });
  }
  tick();
}
"""

_STATUS_LABELS = {
    "done": "已完成", "passed": "已通过", "running": "运行中",
    "awaiting_fix": "待修正", "pending_user": "待用户裁决",
    "failed": "失败", "blocked": "被关口拦截", "open": "待核验",
    "verified": "已核验", "": "未开始",
}


def esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def pill(status: str) -> str:
    s = str(status or "")
    return (f'<span class="pill {esc(s)}">'
            f'{esc(_STATUS_LABELS.get(s, s or "未开始"))}</span>')


def _fmt_ts(ts: Any) -> str:
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return ""


def shell(title: str, active: str, body: str, *,
          warn_no_password: bool = False, flash: str = "",
          flash_err: bool = False) -> str:
    nav = [("projects", "/projects", "项目"),
           ("platform", "/platform", "平台"),
           ("workflows", "/workflows", "工作流包"),
           ("settings", "/settings", "设置")]
    nav_html = "".join(
        f'<a href="{href}" class="{"on" if key == active else ""}">'
        f'{label}</a>' for key, href, label in nav)
    warn = ('<div class="warnbar">⚠ 无口令对外暴露：当前 GUI 监听在对外地址'
            '且未设访问口令，任何人打开这个地址都能填密钥、触发付费真跑。'
            '请立即到「设置」里设置访问口令，或改回 127.0.0.1 本地监听。</div>'
            if warn_no_password else "")
    flash_html = (f'<div class="flash{" err" if flash_err else ""}">'
                  f'{esc(flash)}</div>' if flash else "")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} · 故事短片工坊</title>
<link rel="stylesheet" href="/static/style.css"></head>
<body><div class="layout">
<aside class="side">
  <div class="brand"><div class="logo">故事短片工坊</div>
  <div class="sub">WORKFLOW STUDIO</div></div>
  <nav class="nav">{nav_html}</nav>
  <div class="foot">Agent 引擎 + 工作流包<br>审片关口 · 分级放行 · 全程留痕</div>
</aside>
<main class="main">{warn}{flash_html}{body}</main>
</div><script src="/static/app.js"></script></body></html>"""


# ================= 项目列表 / 新建 =================

def projects_page(projects: list[dict[str, Any]]) -> str:
    cards = []
    for p in projects:
        total = p["steps_total"] or 0
        pct = int(100 * p["steps_done"] / total) if total else 0
        cover = (f'<div class="cover" style="background-image:url('
                 f'/files/{quote(p["name"])}/{quote(p["cover"] or "")})">'
                 if p["cover"] else
                 '<div class="cover"><div class="ph">FILM</div>')
        badge = ('<span class="badge">真跑档案 · 只读</span>' if p["protected"]
                 else (f'<span class="badge">{esc(p["workflow_name"])}</span>'
                       if p["workflow_name"] else ""))
        g = p["gates"]
        chips = [f'<span class="chip">步骤 <b>{p["steps_done"]}/{total}</b></span>']
        if g["passed"]:
            chips.append(f'<span class="chip">关口通过 <b>{g["passed"]}</b></span>')
        if g["awaiting_fix"]:
            chips.append(f'<span class="chip">待修正 <b>{g["awaiting_fix"]}</b></span>')
        if g["pending_user"]:
            chips.append('<span class="chip" style="border-color:rgba(224,82,82,.6);'
                         f'color:#ffb4b4">待裁决 <b>{g["pending_user"]}</b></span>')
        if p["finished"]:
            chips.append('<span class="chip" style="color:#8fe3b6">已完工</span>')
        cards.append(f"""
<a href="/project/{quote(p['name'])}" style="text-decoration:none;color:inherit">
<div class="card">{cover}{badge}</div>
  <div class="body">
    <p class="name">{esc(p['project_name'])}</p>
    <div class="meta">{esc(p['name'])} · 更新 {_fmt_ts(p['mtime'])}</div>
    <div class="progress"><i style="width:{pct}%"></i></div>
    <div class="chips">{''.join(chips)}</div>
  </div></div></a>""")
    body = f"""
<h1>项目</h1>
<p class="lede">每个项目是一个故事短片的生产档案：步骤产物、审片记录、资产与工程包都在项目目录里落盘。</p>
<div style="margin-bottom:18px"><a class="btn" href="/projects/new">＋ 新建项目</a></div>
<div class="cards">{''.join(cards) or '<p class="mut">还没有项目。</p>'}</div>"""
    return body


def new_project_page(packages: list[dict[str, Any]], error: str = "") -> str:
    opts = "".join(
        f'<option value="{esc(p["id"])}">{esc(p["name"])}（{esc(p["id"])} v{esc(p["version"])}）</option>'
        for p in packages)
    err = f'<div class="flash err">{esc(error)}</div>' if error else ""
    return f"""
<h1>新建项目</h1>
<p class="lede">组数由代码按「总时长 ÷ 单组时长」算定，写进项目参数，后续步骤不许自行改组数。</p>
{err}
<div class="panel" style="max-width:640px">
<form method="post" action="/projects/new">
  <label class="f">项目名（同时是目录名）</label>
  <input type="text" name="name" required placeholder="如：把星星放回去-第二集">
  <label class="f">故事名（展示用，可与项目名不同）</label>
  <input type="text" name="project_name" placeholder="如：《把星星放回去》">
  <div class="grid3">
    <div><label class="f">总时长（秒）</label>
      <input type="number" name="total_seconds" value="30" min="1" step="1"></div>
    <div><label class="f">单组时长（秒）</label>
      <input type="number" name="shot_seconds" value="15" min="1" step="1"></div>
    <div><label class="f">画幅</label>
      <select name="aspect_ratio"><option>16:9</option><option>9:16</option>
      <option>1:1</option><option>4:3</option></select></div>
  </div>
  <label class="f">工作流包</label>
  <select name="workflow">{opts}</select>
  <label class="f">故事原文（可选，存为 story.txt）</label>
  <textarea name="story" rows="6" placeholder="把故事原文贴进来……"></textarea>
  <div style="margin-top:16px"><button class="btn" type="submit">创建项目</button>
  <a class="btn ghost" href="/projects">取消</a></div>
</form></div>"""


# ================= 轻量 Markdown 渲染（产物阅读用） =================

def md_to_html(text: str) -> str:
    """够用的 Markdown 子集：标题/粗体/行内代码/代码块/列表/引用/分隔线。"""
    out: list[str] = []
    in_code = False
    in_list = False

    def inline(s: str) -> str:
        s = esc(s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        return s

    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if line.strip().startswith("```"):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append("</code></pre>" if in_code else "<pre><code>")
            in_code = not in_code
            continue
        if in_code:
            out.append(esc(line))
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            if in_list:
                out.append("</ul>")
                in_list = False
            lv = len(m.group(1)) + 1
            out.append(f"<h{lv}>{inline(m.group(2))}</h{lv}>")
            continue
        if re.match(r"^\s*[-*]\s+", line):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(re.sub(r'^\\s*[-*]\\s+', '', line))}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line.strip() in ("---", "***"):
            out.append("<hr>")
        elif line.startswith("> "):
            out.append(f"<blockquote>{inline(line[2:])}</blockquote>")
        elif line.strip():
            out.append(f"<p>{inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    if in_code:
        out.append("</code></pre>")
    return "\n".join(out)


def artifact_page(project_name: str, rel: str, text: str) -> str:
    is_json = rel.endswith(".json")
    if is_json:
        try:
            pretty = json.dumps(json.loads(text), ensure_ascii=False,
                                indent=2)
            content = f"<pre>{esc(pretty)}</pre>"
        except Exception:
            content = f"<pre>{esc(text)}</pre>"
    elif rel.endswith(".md"):
        content = f'<div class="md">{md_to_html(text)}</div>'
    else:
        content = f"<pre>{esc(text)}</pre>"
    return f"""
<p class="small"><a href="/project/{quote(project_name)}">← 返回项目</a></p>
<h1 style="font-size:19px">{esc(rel)}</h1>
<div class="panel">{content}</div>"""


# ================= 项目详情 =================

def _issue_html(it: Any) -> str:
    if not isinstance(it, dict):
        return f'<div class="issue"><p>{esc(it)}</p></div>'
    return f"""<div class="issue">
<p class="hd">清单条目 {esc(it.get('item', '—'))}</p>
<p><span class="lb">导演理由</span><br>{esc(it.get('reason', ''))}</p>
<p><span class="lb">约束修改建议</span><br>{esc(it.get('constraint_fix', ''))}</p>
<p><span class="lb">定向修正点</span><br>{esc(it.get('patch', ''))}</p>
</div>"""


def _gate_card(project_name: str, g: dict[str, Any],
               protected: bool) -> str:
    gd, gs, rec = g["def"], g["state"], g["record"]
    gid = str(gd.get("id"))
    status = str(gs.get("status") or "")
    parts = [f'<div class="panel"><h3 style="margin-top:0">'
             f'{esc(gd.get("name", gid))} '
             f'<span class="faint small">{esc(gid)} · 在 {esc(gd.get("after", ""))} 之后</span> '
             f'{pill(status) if status else '<span class="pill">未审片</span>'}']
    if gs:
        parts.append(
            f'<p class="small mut">verdict={esc(gs.get("verdict", "—"))} · '
            f'已审 {esc(gs.get("review_count", 0))} 轮'
            + (f' · 最近结论：{esc(gs.get("summary", ""))}' if gs.get("summary") else "")
            + "</p>")
    if gs.get("release"):
        r = gs["release"]
        parts.append(
            f'<p class="small" style="color:#8fe3b6">分级放行（非 override）：'
            f'由 {esc(r.get("by"))} 于 {_fmt_ts(r.get("at"))} 放行；'
            f'转下游项：{esc("、".join(r.get("transferred_items") or [])) or "无"}；'
            f'依据：{esc(r.get("basis", ""))}</p>')
    if gs.get("override"):
        o = gs["override"]
        parts.append(
            f'<p class="small" style="color:#ffcf99">用户特批（override）：'
            f'由 {esc(o.get("by"))} 于 {_fmt_ts(o.get("at"))} 放行；'
            f'理由：{esc(o.get("reason", ""))}（verdict 不变）</p>')
    if gs.get("fix_decision"):
        fd = gs["fix_decision"]
        parts.append(
            f'<p class="small" style="color:#ffcf99">用户裁决退回修正：'
            f'由 {esc(fd.get("by"))} 于 {_fmt_ts(fd.get("at"))} 裁决；'
            f'说明：{esc(fd.get("note", ""))}</p>')
    if rec and rec.get("issues"):
        parts.append(f'<details><summary>最新一轮审片意见'
                     f'（{len(rec["issues"])} 条，原文，点开看）</summary>'
                     + "".join(_issue_html(i) for i in rec["issues"])
                     + "</details>")
    elif rec:
        parts.append('<p class="small mut">最新一轮审片无问题（逐条勾验成立）。</p>')

    if not protected and status == "pending_user":
        di_ids = ""
        parts.append(f"""
<details open><summary><b style="color:#ffb4b4">待用户裁决</b> —— 三种处理方式（全部经审片状态机落盘留痕）</summary>
<div class="grid2">
<form method="post" action="/project/{quote(project_name)}/gate/{quote(gid)}/graded_release">
  <h3>① 分级放行（转下游项）</h3>
  <p class="small mut">核心类已清零、只剩细节类时用：问题登记为下游落实项，移交下游关口正式核验，本关正式放行。</p>
  <label class="f">裁决人</label><input type="text" name="by" value="用户">
  <label class="f">转下游落实项编号（逗号分隔）</label>
  <input type="text" name="transferred_items" value="{esc(di_ids)}" placeholder="如 DI-2、DI-3">
  <label class="f">依据（裁决出处）</label><input type="text" name="basis" placeholder="如：用户裁决②">
  <label class="f">理由</label><input type="text" name="reason">
  <div style="margin-top:10px"><button class="btn small" type="submit">分级放行</button></div>
</form>
<form method="post" action="/project/{quote(project_name)}/gate/{quote(gid)}/fix_decision">
  <h3>② 退回修正</h3>
  <p class="small mut">不放行：关口回到「待修正」，按意见改稿后重新审片（下方关口卡片有重新审片按钮）。</p>
  <label class="f">裁决人</label><input type="text" name="by" value="用户">
  <label class="f">裁决说明</label><input type="text" name="note">
  <div style="margin-top:10px"><button class="btn small ghost" type="submit">退回修正</button></div>
</form>
</div>
<form method="post" action="/project/{quote(project_name)}/gate/{quote(gid)}/override"
      onsubmit="return confirm('override 是带病放行：审片意见依然成立，只是知情后决定放行被拦截步骤。确定？')">
  <h3>③ 用户特批（override）</h3>
  <label class="f">特批人</label><input type="text" name="by" value="用户">
  <label class="f">理由（必填）</label><input type="text" name="reason" required>
  <div style="margin-top:10px"><button class="btn small danger" type="submit">特批放行</button></div>
</form>
</details>""")
    if not protected and status == "awaiting_fix":
        parts.append(f"""
<form method="post" action="/project/{quote(project_name)}/gate/{quote(gid)}/rereview"
      style="margin-top:10px">
  <label style="margin-right:12px"><input type="checkbox" name="mock" value="1" checked>
  离线 mock 审片（不花钱；真实审片请取消勾选）</label>
  <button class="btn small ghost" type="submit">改稿后重新审片</button>
</form>""")
    parts.append("</div>")
    return "".join(parts)


def project_page(d: dict[str, Any], run_status: dict[str, Any],
                 tab: str = "steps") -> str:
    name = d["name"]
    params = d["params"]
    hero_img = (f'<div class="img" style="background-image:url('
                f'/files/{quote(name)}/{quote(d["cover"] or "")})"></div>'
                if d["cover"] else '<div class="img"></div>')
    chips = []
    if params:
        chips.append(f'总时长 {esc(params.get("total_seconds", "—"))} 秒')
        chips.append(f'单组 {esc(params.get("shot_seconds", "—"))} 秒')
        if params.get("expected_groups"):
            chips.append(f'共 {esc(params["expected_groups"])} 组')
        chips.append(f'画幅 {esc(params.get("aspect_ratio", "—"))}')
        if params.get("visual_style"):
            chips.append(f'画风 {esc(params["visual_style"])}')
    wf_label = (f'{esc(d["pkg"].name)}（{esc(d["pkg"].id)} v{esc(d["pkg"].version)}）'
                if d["pkg"] else '（工作流包解析失败，见下方提示）')
    chips.append(f'工作流 {wf_label}')
    if d["protected"]:
        chips.append('真跑档案 · 只读')

    rows = []
    for s in d["steps"]:
        art = ""
        for suffix in (".md", ".json", ".txt"):
            rel = f'artifacts/{s["id"]}{suffix}'
            if any(a["rel"] == rel for a in d["artifacts"]):
                art = (f' <a href="/project/{quote(name)}/view/{quote(rel)}">'
                       f'看产物</a>')
                break
        rows.append(
            f'<tr><td>{esc(s["name"])}</td><td class="faint small">{esc(s["id"])}</td>'
            f'<td class="small">{esc(s.get("agent", ""))}</td>'
            f'<td>{pill(str(s.get("status") or ""))}</td>'
            f'<td class="small mut">{_fmt_ts(s.get("finished_at"))}</td>'
            f'<td>{art}</td></tr>')
    steps_html = (f'<div class="panel"><h2>步骤进度</h2><table>'
                  f'<tr><th>步骤</th><th>id</th><th>Agent</th><th>状态</th>'
                  f'<th>完成时间</th><th></th></tr>{"".join(rows)}</table></div>'
                  if rows else "")

    gates_html = ""
    if d["gates"]:
        gates_html = ('<h2>审片关口</h2>' + "".join(
            _gate_card(name, g, d["protected"]) for g in d["gates"]))

    di_html = ""
    if d["downstream_items"]:
        di_rows = []
        for it in d["downstream_items"]:
            if not isinstance(it, dict):
                continue
            di_rows.append(
                f'<tr><td><b>{esc(it.get("id"))}</b></td>'
                f'<td class="small">{esc(it.get("from_gate", ""))} · 条目 {esc(it.get("item", ""))}</td>'
                f'<td>{pill(str(it.get("status") or ""))}</td>'
                f'<td class="small">{"、".join(it.get("verify_at") or [])}</td>'
                f'<td class="small"><details><summary>内容</summary>'
                f'<p>{esc(it.get("description", ""))}</p></details></td></tr>')
        di_html = (f'<div class="panel"><h2>下游落实项 / 成片验收项</h2>'
                   f'<table><tr><th>编号</th><th>来源</th><th>状态</th>'
                   f'<th>核验关口</th><th></th></tr>{"".join(di_rows)}'
                   f'</table></div>')

    reg_html = ""
    if d["registry"] and d["registry"].get("assets"):
        rrows = "".join(
            f'<tr><td><b>{esc(a.get("name"))}</b></td>'
            f'<td class="small">{esc(a.get("id"))} · {esc(a.get("type"))}</td>'
            f'<td class="small">{esc(a.get("description", ""))[:120]}…</td>'
            f'<td class="small">{"、".join(a.get("panels") or [])}</td></tr>'
            for a in d["registry"]["assets"])
        reg_html = (f'<div class="panel"><h2>资产注册表（名字锁定口径）</h2>'
                    f'<table><tr><th>标准名</th><th>id / 类型</th><th>描述</th>'
                    f'<th>出场组</th></tr>{rrows}</table></div>')

    gallery_html = ""
    zv = d["zzdh_view"]
    if zv:
        view = zv["view"]
        rel_base = str(zv["dir"].relative_to(d["dir"]))
        figs = []
        for type_en, group in view.assets.items():
            for a in group:
                img = a.thumb_path
                if img is None:
                    continue
                rel = str(img.relative_to(d["dir"]))
                figs.append(
                    f'<figure><img src="/files/{quote(name)}/{quote(rel)}">'
                    f'<figcaption><b>{esc(a.name)}</b> · {esc(a.type_label)}'
                    f'<br>{esc(a.description[:60])}</figcaption></figure>')
        panel_rows = "".join(
            f'<tr><td>{esc(p.unique_name)}</td><td>{esc(p.duration)} 秒</td>'
            f'<td class="small">{"、".join(x.name for x in p.selected_all)}</td>'
            f'<td>{pill("done") if p.complete else pill("awaiting_fix")}</td></tr>'
            for p in view.panels)
        gallery_html = f"""
<div class="panel"><h2>字字动画工程预览（Step9 产物）</h2>
<div class="gallery">{''.join(figs)}</div>
<h3>分镜组（{view.panel_count} 组）</h3>
<table><tr><th>组</th><th>时长</th><th>挂载资产</th><th>提示词齐全</th></tr>
{panel_rows}</table></div>"""

    art_links = " · ".join(
        f'<a href="/project/{quote(name)}/view/{quote(a["rel"])}">{esc(a["name"])}</a>'
        for a in d["artifacts"])
    run_disabled = "disabled" if d["protected"] else ""
    run_note = ('<p class="small" style="color:#ffb4b4">真跑档案只读：运行与裁决已禁用。</p>'
                if d["protected"] else "")
    pkg_err = (f'<div class="flash err">工作流包解析失败：{esc(d["pkg_error"])}'
               f'（详情降级为 state 原始数据展示）</div>' if d["pkg_error"] else "")

    # 紧凑横向步骤轨（替代纵向长表作为进度总览，进对应页签仍可看明细表）
    track_nodes: list[str] = []
    for i, s in enumerate(d["steps"]):
        st = str(s.get("status") or "")
        cls = {"done": "done", "passed": "done", "running": "running",
               "failed": "failed", "blocked": "failed"}.get(st, "todo")
        track_nodes.append(
            f'<div class="tnode {cls}"><span class="dot"></span>'
            f'<span class="tname">{esc(s["name"])}</span>'
            f'<span class="tstat">'
            f'{esc(_STATUS_LABELS.get(st, st or "未开始"))}</span></div>')
        if i < len(d["steps"]) - 1:
            track_nodes.append('<span class="tsep"></span>')
    track_html = (f'<div class="steptrack">{"".join(track_nodes)}</div>'
                  if track_nodes else "")

    # 标签页：横幅以下拆三页签，服务端只渲染当前页签，避免 5000px 长卷
    tabs_def = [("steps", "步骤产物"), ("gates", "审片关口"),
                ("assets", "资产与工程")]
    if tab not in {k for k, _ in tabs_def}:
        tab = "steps"
    tabs_html = '<div class="tabs">' + "".join(
        f'<a href="/project/{quote(name)}?tab={k}"'
        f' class="{"on" if k == tab else ""}">{label}</a>'
        for k, label in tabs_def) + "</div>"
    if tab == "gates":
        tab_body = (gates_html + di_html) or (
            '<div class="panel"><p class="mut">本工作流没有审片关口。</p></div>')
    elif tab == "assets":
        tab_body = (reg_html + gallery_html) or (
            '<div class="panel"><p class="mut">尚无资产与工程产物。</p></div>')
    else:
        tab_body = steps_html + (
            f'<div class="panel"><h2>全部产物文件</h2>'
            f'<p class="small">{art_links or "（暂无）"}</p></div>')
    return f"""
<div class="hero">{hero_img}<div class="shade"></div>
  <div class="txt"><p class="name">{esc(d['state'].get('project_name') or d['params'].get('project_name') or name)}</p>
  <div class="meta">{' · '.join(chips)}</div></div></div>
{pkg_err}
<div class="panel"><h2 style="margin-top:0">运行控制</h2>
{run_note}
<form method="post" action="/project/{quote(name)}/run" style="display:inline">
  <label style="margin-right:12px"><input type="checkbox" name="mock" value="1" checked>
  离线 mock（不发真实请求、不花钱；真实运行请取消勾选）</label>
  <button class="btn small" type="submit" {run_disabled}>运行 / 断点续跑</button>
  <span id="runstatus" class="small mut" style="margin-left:10px"></span>
</form>
<pre class="log" id="runlog">（运行日志会显示在这里）</pre>
</div>
{track_html}
{tabs_html}
{tab_body}
<script>window.addEventListener('load',function(){{pollRun({json.dumps(name)});}});</script>
"""


# ================= 平台页（引擎底座总览） =================

def platform_page(data: dict[str, Any]) -> str:
    c = data["counts"]
    img = data["image"]
    img_desc = (f'{esc(img["provider"])}'
                + (f' · 配置档 {esc(img["profile"])} · 模型 {esc(img["model"])}'
                   if img["profile"] else "")
                + f' · 密钥 {"已配置" if img["key_configured"] else "未配置"}')
    prof_rows = "".join(
        f'<tr><td><b>{esc(p["name"])}</b></td>'
        f'<td class="small">{esc(p["base_url"])}</td>'
        f'<td class="small" style="white-space:nowrap">{esc(p["default_model"])}</td>'
        f'<td class="small">{esc(p["key_source_desc"])}</td>'
        f'<td>{pill("done") if p["key_configured"] else pill("awaiting_fix")}</td></tr>'
        for p in data["profiles"])

    profile_labels = {
        "default": "默认文本服务",
        "xinnanz": "新南知（文本生成）",
        "xinnanz_image": "新南知（图片生成）",
        "deepseek_example": "DeepSeek（文本生成）",
    }
    agent_cards = []
    for a in data["agents"]:
        skill_labels = {
            "storyboard_check": "分镜检查",
            "progression_check": "剧情推进检查",
            "registry_check": "资产一致性检查",
            "prompt_check": "提示词检查",
        }
        skill_chips = "".join(
            f'<span class="chip">{esc(skill_labels.get(s, s))}</span>'
            for s in a["skills"])
        role_summary = (a["role"] or "负责工作流中的一项任务").strip()
        if len(role_summary) > 110:
            role_summary = role_summary[:110].rstrip() + "…"
        model_summary = (f'{esc(a["model"])}（默认模型）'
                         if a["model_is_default"] else esc(a["model"]))
        param_chips = "".join(
            f'<span class="chip">{esc(k)}=<b>{esc(v)}</b></span>'
            for k, v in a["params"].items())
        refs_short = ("、".join(esc(r) for r in a["refs_summary"])
                      if a["refs_summary"] else "（暂无工作流包引用）")
        refs_full = "".join(
            f'<p class="small" style="margin:2px 0">· {esc(r)}</p>'
            for r in a["refs"])
        issues = "".join(
            f'<p class="small" style="color:#ffb4b4;margin:4px 0">! {esc(e)}</p>'
            for e in a["issues"])
        notes = "".join(
            f'<p class="small faint" style="margin:2px 0">· {esc(n)}</p>'
            for n in a["notes"])
        prompt_html = (
            f'<p class="small" style="color:#ffb4b4">提示词读取失败：'
            f'{esc(a["prompt_error"])}</p>' if a["prompt_error"] else
            f'<pre style="max-height:300px">{esc(a["prompt"])}</pre>')
        target = "0" if a["enabled"] else "1"
        btn_cls = "btn small danger" if a["enabled"] else "btn small"
        profile_edit_opts = "".join(
            f'<option value="{esc(p["name"])}" {"selected" if a["profile"] == p["name"] else ""}>{esc(profile_labels.get(p["name"], p["name"]))}</option>'
            for p in data["profiles"])
        btn_txt = "停用" if a["enabled"] else "启用"
        state_pill = ('<span class="pill done">启用</span>' if a["enabled"]
                      else '<span class="pill failed">已停用</span>')
        agent_cards.append(f"""
<div class="card"><div class="body">
  <p class="name">{esc(a['name'])} {state_pill}</p>
  <p class="small" style="margin:6px 0 8px;min-height:42px;display:-webkit-box;-webkit-line-clamp:2;
     -webkit-box-orient:vertical;overflow:hidden" title="{esc(a['role'])}">{esc(role_summary)}</p>
  <p class="small faint" style="margin:0 0 8px">使用模型：{model_summary}</p>
  {f'<div class="chips">{skill_chips}</div>' if skill_chips else ''}
  {issues}
  <div style="display:flex;gap:12px;align-items:flex-start;margin-top:8px">
  <details style="flex:1"><summary>高级详情（只读）</summary>
  <p class="small faint">内部编号：{esc(a['id'])} · 配置档：{esc(a['profile'])}</p>
  <p class="small faint">模型：{esc(a['model'])}{"（配置档默认）" if a['model_is_default'] else "（Agent 单独指定）"}</p>
  {f'<div class="chips">{param_chips}</div>' if param_chips else ''}
  <p class="small faint" style="margin:6px 0 2px">工作流使用位置</p>{refs_full or '<p class="small faint">暂无工作流引用</p>'}{notes}
  <p class="small faint" style="margin:6px 0 2px">提示词来源：{esc(a['prompt_source'])}</p>
  {prompt_html}
  <hr style="border:0;border-top:1px solid var(--line);margin:14px 0">
  <h3>编辑 Agent</h3>
  <form method="post" action="/platform/agent/edit/{quote(a['id'])}">
    <label class="f">显示名称</label><input name="name" value="{esc(a['name'])}" required>
    <label class="f">职责说明</label><textarea name="role" rows="2" required>{esc(a['role'])}</textarea>
    <label class="f">文本生成服务</label><select name="profile">{profile_edit_opts}</select>
    <label class="f">单独指定模型（留空使用服务默认模型）</label><input name="model" value="{esc('' if a['model_is_default'] else a['model'])}" placeholder="留空使用默认模型">
    <label class="f">系统提示词</label><textarea name="system_prompt" rows="8" required>{esc(a['prompt'])}</textarea>
    <p class="small faint">保存后立即写入本机 config/agents.yaml。若此 Agent 使用外部提示词文件，请在高级编辑中修改文件；此处只编辑内联提示词。</p>
    <button class="btn small" type="submit">保存 Agent 修改</button>
  </form></details>
  <form method="post" action="/platform/agent/toggle" style="flex:none">
    <input type="hidden" name="agent_id" value="{esc(a['id'])}">
    <input type="hidden" name="enabled" value="{target}">
    <button class="{btn_cls}" type="submit"
      title="拨动即落盘 agents.yaml 并整表重校验">{btn_txt}</button>
  </form>
  </div>
</div></div>""")

    def _state_cell(on: bool) -> str:
        return ('<td><span class="pill done">启用</span></td>' if on
                else '<td><span class="pill failed">已停用</span></td>')

    skill_rows = "".join(
        f'<tr><td><b>{esc(s["name"])}</b></td>'
        f'<td class="small" style="white-space:nowrap">{esc(s["display_name"])}</td>'
        f'<td class="small"><span class="clamp1" title="{esc(s["description"])}">'
        f'{esc(s["description"])}</span></td>'
        f'{_state_cell(s["enabled"])}</tr>'
        for s in data["skills"])
    skill_errs = "".join(
        f'<p class="small" style="color:#ffb4b4">! {esc(e)}</p>'
        for e in data["skills_errors"])
    plugin_rows = "".join(
        f'<tr><td><b>{esc(p["name"])}</b></td>'
        f'<td class="small" style="white-space:nowrap">{esc(p["display_name"])}</td>'
        f'<td class="small"><span class="clamp1" '
        f'title="{esc("、".join(p["hooks"]))}">'
        f'{esc("、".join(p["hooks"]) or "—")}</span></td>'
        f'{_state_cell(p["enabled"])}</tr>'
        for p in data["plugins"])
    plugin_errs = "".join(
        f'<p class="small" style="color:#ffb4b4">! {esc(e)}</p>'
        for e in data["plugins_errors"])

    return f"""
<h1>平台</h1>
<p class="lede">引擎底座一页看全。<b>状态在这一页看，修改去「设置」</b>；Agent 启停是唯一例外，拨动即落盘生效。</p>

<div class="cols2">
<div class="panel"><h2>引擎状态</h2>
<table>
<tr><th>应用</th><td>{esc(data['app_name'])}</td></tr>
<tr><th>工作区</th><td class="small">{esc(data['workspace_dir'])}</td></tr>
<tr><th>默认工作流</th><td>{esc(data['default_workflow']) or '（未配置）'}</td></tr>
<tr><th>默认配置档</th><td>{esc(data['default_profile']) or '（未配置）'}</td></tr>
<tr><th>生图通道</th><td class="small">{img_desc}</td></tr>
</table>
<div class="chips" style="margin-top:10px">
  <span class="chip">工作流包 <b>{c['workflows_valid']}/{c['workflows']}</b> 校验通过</span>
  <span class="chip">Agent <b>{c['agents_enabled']}/{c['agents']}</b> 启用</span>
  <span class="chip">项目 <b>{c['projects']}</b></span>
</div></div>

<div class="panel"><h2>API 通道</h2>
<table class="tight"><tr><th>配置档</th><th>地址</th><th>默认模型</th><th>密钥来源</th><th>密钥状态</th></tr>
{prof_rows}</table>
<p class="small mut" style="margin-bottom:0">这里只看状态；密钥在
<a href="/settings">「设置」页</a>填写。</p></div>
</div>

<h2>Agent 班子（{c['agents']} 个，启用 {c['agents_enabled']}）</h2>
<div class="cards">{''.join(agent_cards)}</div>

<div class="cols2" style="margin-top:16px">
<div class="panel"><h2>技能（skills）</h2>
<table class="tight"><tr><th>名称</th><th>显示名</th><th>说明</th><th>状态</th></tr>
{skill_rows or '<tr><td colspan="4" class="mut">（无）</td></tr>'}</table>
{skill_errs}</div>
<div class="panel"><h2>插件（plugins）</h2>
<table class="tight"><tr><th>名称</th><th>显示名</th><th>钩子</th><th>状态</th></tr>
{plugin_rows or '<tr><td colspan="4" class="mut">（无）</td></tr>'}</table>
{plugin_errs}</div>
</div>
"""


# ================= 工作流包 / 设置 / 登录 =================

def workflows_page(packages: list[dict[str, Any]]) -> str:
    blocks = []
    for p in packages:
        srows = "".join(
            f'<tr><td>{esc(s.get("name", ""))}</td><td class="faint small">{esc(s.get("id"))}</td>'
            f'<td class="small">{esc(s.get("agent", ""))}</td>'
            f'<td class="small">{esc(s.get("template") or "（无模板）")}</td>'
            f'<td class="small">{esc("、".join(s.get("skills") or []))}</td></tr>'
            for s in p["steps"])
        grows = "".join(
            f'<tr><td>{esc(g.get("name", ""))}</td><td class="faint small">{esc(g.get("id"))}</td>'
            f'<td class="small">在 {esc(g.get("after", ""))} 之后</td>'
            f'<td class="small">审片 {esc(g.get("reviewer", ""))}</td>'
            f'<td class="small">拦截 {"、".join(g.get("blocks") or []) or "—"}</td></tr>'
            for g in p["gates"])
        errs = "".join(f'<p class="small" style="color:#ffb4b4">! {esc(e)}</p>'
                       for e in p["errors"])
        blocks.append(f"""
<div class="panel">
<h3 style="margin-top:0">{esc(p['name'])} <span class="faint small">{esc(p['id'])} · v{esc(p['version'])}</span>
{pill('passed') if p['valid'] else pill('failed')}</h3>
<p class="small mut">{esc(p['description'])}</p>{errs}
<h3>步骤（{len(p['steps'])}）</h3>
<table><tr><th>名称</th><th>id</th><th>Agent</th><th>模板</th><th>skills</th></tr>{srows}</table>
<h3>审片关口（{len(p['gates'])}）</h3>
<table><tr><th>名称</th><th>id</th><th>位置</th><th>审片员</th><th>硬拦截</th></tr>{grows or '<tr><td colspan="5" class="mut">无</td></tr>'}</table>
</div>""")
    return f"""
<h1>工作流包</h1>
<p class="lede">引擎只认包这个抽象：步骤、关口、绑定、模板全在包里声明。放一个新包目录进 workflows/，或在下面上传 zip 导入，引擎零改动即可运行。</p>
<div class="panel" style="max-width:560px"><h3 style="margin-top:0">导入 zip 工作流包</h3>
<form method="post" action="/workflows/import" enctype="multipart/form-data">
  <input type="file" name="file" accept=".zip" required>
  <div style="margin-top:10px"><button class="btn small" type="submit">导入</button></div>
  <p class="small mut">校验不过不落位；同 id 已存在时拒绝覆盖（先删旧包再导入）。</p>
</form></div>
{''.join(blocks)}"""


def settings_page(data: dict[str, Any]) -> str:
    cfg = data["gui"]
    # Human-facing labels only: submitted values and config keys remain unchanged.
    profile_labels = {
        "default": "默认文本服务",
        "xinnanz": "新南知（文本生成）",
        "xinnanz_image": "新南知（图片生成）",
        "deepseek_example": "DeepSeek（文本生成）",
    }
    secret_labels = {
        "xinnanz": ("新南知 · 文本生成密钥",
                    "用于故事、分镜等文本生成。到所使用的服务商控制台创建 API 密钥。"),
        "xinnanz_image": ("新南知 · 图片生成密钥",
                          "仅在选择真实 API 生图时需要；图片生成可能产生费用。"),
        "deepseek_example": ("DeepSeek · 文本生成密钥",
                             "备用服务配置；只有选择 DeepSeek 服务时才需要填写。"),
    }
    secret_fields = "".join(
        f'''<label class="f"><b>{esc(secret_labels.get(k, (k, ""))[0])}</b>
{'（已配置，留空表示保持不变）' if data['secrets'].get(k) else '（尚未配置）'}</label>
<p class="small mut" style="margin:0 0 5px">{esc(secret_labels.get(k, (k, ""))[1])}</p>
<div style="display:flex;gap:10px;align-items:center">
<input type="password" name="secret_{esc(k)}" placeholder="粘贴 API 密钥" autocomplete="new-password" style="flex:1">
<label class="small mut"><input type="checkbox" name="clear_{esc(k)}" value="1"> 清除</label></div>'''
        for k in data["file_keys"])
    app = data["app"]
    wf_names = {"story_shortfilm_v61": "AI 故事短片九步流程",
                "story_card_demo": "演示流程（2 步）"}
    wf_opts = "".join(
        f'<option value="{esc(w)}" {"selected" if app.get("default_workflow") == w else ""}>{esc(wf_names.get(w, w))}</option>'
        for w in data["workflow_ids"])
    prof_opts = "".join(
        f'<option value="{esc(p["name"])}" {"selected" if app.get("default_profile") == p["name"] else ""}>{esc(profile_labels.get(p["name"], p["name"]))}</option>'
        for p in data["profiles"])
    img_opts = "".join(
        f'<option value="{esc(p["name"])}" {"selected" if app.get("image_profile") == p["name"] else ""}>{esc(profile_labels.get(p["name"], p["name"]))}</option>'
        for p in data["profiles"])
    pw_note = ("当前口令来自环境变量 WORKFLOW_GUI_PASSWORD，只能在服务器环境里改。"
               if cfg["password_source"] == "env" else
               f'当前口令状态：{"已设置（来源：" + cfg["password_source"] + "）" if cfg["password"] else "未设置"}')
    return f"""
<h1>设置</h1>
<p class="lede">按用途配置连接信息即可。密钥只保存在本机，不会在页面回显；常用选项会以易懂名称显示。
API 通道和运行状态可在 <a href="/platform">「平台」页</a> 查看。</p>

<div class="panel"><h2>第一步：配置服务密钥</h2>
<p class="small mut">只需填写实际要使用的服务。若已配置，留空即可保留；勾选「清除」才会删除。</p>
<form method="post" action="/settings/secrets">{secret_fields}
<div style="margin-top:12px"><button class="btn small" type="submit">保存服务密钥</button></div>
</form></div>

<div class="cols2">
<div>
<div class="panel"><h2>第二步：选择运行方式</h2>
<form method="post" action="/settings/app">
    <label class="f">图片生成方式</label>
      <select name="image_provider">
        <option value="reuse" {"selected" if app.get("image_provider") == "reuse" else ""}>复用已有图片（默认，不调用生图 API）</option>
        <option value="api" {"selected" if app.get("image_provider") == "api" else ""}>使用 API 生成图片（按服务商计费）</option>
      </select>
    <label class="f">图片生成服务</label>
      <select name="image_profile">{img_opts}</select>
    <p class="small mut">仅选择 API 生成时使用；请先配置对应图片生成密钥。</p>
    <label class="f">文本生成服务</label>
      <select name="default_profile">{prof_opts}</select>
    <p class="small mut">用于 Agent 文本生成。实际使用的服务还可能由各 Agent 的配置指定。</p>
    <label class="f">默认工作流</label>
      <select name="default_workflow">{wf_opts}</select>
    <div style="margin-top:12px"><button class="btn small" type="submit">保存运行方式</button></div>
</form></div>
</div>
<div>
<div class="panel"><h2>高级：访问地址与安全</h2>
<p class="small mut">通常保持默认即可。监听地址/端口仅在重启 GUI 后生效；对外开放前请设置访问口令。</p>
<form method="post" action="/settings/app">
  <label class="f">监听地址</label>
  <input type="text" name="gui_host" value="{esc(app.get('gui_host', '127.0.0.1'))}">
  <label class="f">端口</label>
  <input type="number" name="gui_port" value="{esc(app.get('gui_port', 8765))}">
  <div style="margin-top:12px"><button class="btn small ghost" type="submit">保存网络设置</button></div>
</form>
</div>
<div class="panel"><h2>访问口令</h2>
<p class="small mut">{esc(pw_note)}<br>
当前监听：{esc(cfg['host'])}:{esc(cfg['port'])}（{'对外地址' if cfg['public_bind'] else '仅本机'}）。
对外监听未设口令时，每个页面顶部都会红字警告。</p>
<form method="post" action="/settings/password">
  <label class="f">设置新口令（写入 config/gui_password.txt，不进打包文件）</label>
  <input type="password" name="gui_password" autocomplete="new-password">
  <label class="small mut" style="display:block;margin-top:8px">
  <input type="checkbox" name="clear_password" value="1"> 清除口令</label>
  <div style="margin-top:10px"><button class="btn small" type="submit">保存口令</button></div>
</form></div>
</div>
</div>

<div class="panel"><h2>体检（doctor）</h2><pre class="doc">{esc(data['doctor'])}</pre></div>
"""


def login_page(error: str = "") -> str:
    err = f'<div class="flash err">{esc(error)}</div>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · 故事短片工坊</title>
<link rel="stylesheet" href="/static/style.css"></head>
<body><div class="login-wrap"><div class="login-card">
<div class="logo">故事短片工坊</div><div class="sub">WORKFLOW STUDIO</div>
{err}
<form method="post" action="/login">
<label class="f">访问口令</label>
<input type="password" name="password" autofocus>
<div style="margin-top:16px"><button class="btn" type="submit" style="width:100%">进入</button></div>
</form>
<p class="small faint" style="text-align:center;margin-top:14px">口令在服务器本地配置（环境变量或 config/gui_password.txt）</p>
</div></div></body></html>"""
