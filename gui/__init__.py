"""图形界面（本地 Web 控制台）。

形态：Python 标准库 http.server 起本地服务，浏览器打开——不走桌面
路线（旧桌面应用在用户 Windows 上有 DLL 闪退前科），零新增依赖。

分层：
- gui/actions.py  数据与动作层：只经引擎既有 API / 审片状态机读写，
  不新开后门改 state；
- gui/views.py    页面渲染（深色电影感，参考剧省互动 JUSHENG）；
- gui/web.py      HTTP 服务、路由、访问口令、部署模式。

启动：python cli.py gui（或根目录「启动界面.bat」）。
"""
