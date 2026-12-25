"""Alpha Bot HTTP 层（Starlette）：静态前端 + JSON 接口。业务全在 `alphabot.service`。

安全边界（本机工具，但浏览器里别的网页也能向 127.0.0.1 发请求）：
  · 只绑回环地址（`alphabot.__main__` 拒绝其它 host）；
  · **Host 头白名单**：挡 DNS rebinding（恶意域名解析到 127.0.0.1 后读私有账本）；
  · 改状态的请求（PUT / POST）必须带自定义头 `X-AlphaBot: 1`——跨站表单 / fetch 带不上它而不触发预检，
    本服务不应答任何 CORS 预检 ⇒ 跨站写不进来；
  · 响应带 CSP（只许本源脚本、Google Fonts 样式与字体）。
"""
from __future__ import annotations

import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable, Optional

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from alphabot import __version__
from alphabot import autostart as AS
from alphabot.chat import ChatEngine, ChatError
from alphabot.thesis_claude import ThesisClaude
from alphabot.code_version import CodeVersion
from alphabot.alert_watch import AlertChecker
from alphabot.service import (AlphaBotService, BadRequest, IntradayPoller, MAX_FOCUS, clean_json,
                              alert_session_day, market_session)
from hive_logger import get_logger

_log = get_logger("alphabot.server")

# 静态前端随代码发布 ⇒ `__file__` 锚定才对（CLAUDE.md「指向代码还是数据」那张表）
STATIC_DIR = Path(__file__).resolve().parent / "static"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def _json(obj, status: int = 200) -> Response:
    body = json.dumps(clean_json(obj), ensure_ascii=False, allow_nan=False, default=str)
    return Response(body, status_code=status, media_type="application/json",
                    headers={"Cache-Control": "no-store"})


def create_app(service: Optional[AlphaBotService] = None, *, poller: Optional[IntradayPoller] = None,
               port: int = 8765, start_poller: bool = False,
               on_shutdown: Optional[Callable[[], None]] = None, from_app: bool = False,
               chat: Optional[ChatEngine] = None, outbound: Optional[dict] = None,
               code_version: Optional[CodeVersion] = None, thesis_claude: Optional[ThesisClaude] = None,
               alert_checker: Optional[AlertChecker] = None, autostart: bool = False,
               on_restart: Optional[Callable[[], None]] = None) -> Starlette:
    """`on_shutdown`：页面「停止服务」调它（`alphabot.__main__` 传入 uvicorn 的退出开关）；
    不传 ⇒ `/api/shutdown` 答 400，页面也不显示该按钮。
    `from_app`：由 Alpha Bot.app 起的（`--from-app`）——`/api/ping` 报出来，启动器据此决定关窗时停不停它；
    终端里起的服务关窗不停。
    `chat`：对话引擎（v0.45.614），只给测试换（配假的 API 客户端）；缺省按本服务建一个。
    `outbound`：启动时定下的出站方式（`alphabot.outbound.configure` 的返回，v0.45.713）；`/api/meta` 原样报出，
    页面在 `mode == "unchanged"`（代理探活失败）时挂横幅。演示模式 / 测试不传 ⇒ None。
    `code_version`（v0.45.726）：建服务这一刻记下的代码提交；`/api/meta` 的 `code` 报「正在跑的 vs 磁盘上的」，
    页脚写提交号，磁盘上更新了就挂「代码已更新」横幅、请人重启（没重启是新旧混用，v0.45.730）。
    缺省在这里建 = 记下此刻的 HEAD；测试可换（配假 git）。
    `on_restart`（v0.45.845）：页面「重启」调它（`alphabot.__main__` 传入：收尾后在本进程里重新载入磁盘上的代码，监听
    套接字不关）；不传 ⇒ `/api/restart` 答 400，页面不显示按钮。有付费调用在途 ⇒ 409，不重启。
    `autostart`（v0.45.844）：由开盘前自动启动任务起的（`--autostart`）——`/api/ping` 报出来，该任务夜里只停自己起的。"""
    svc = service or AlphaBotService()
    chat = chat or ChatEngine(svc)
    # 「让 Claude 核对」（v0.45.794）：花钱走 `chat` 的同一道闸；测试可换（配假引擎 / 同步 spawn）
    thesis_claude = thesis_claude or ThesisClaude(svc, chat, conditions_fn=svc.thesis_manual, dates_fn=svc.compare_dates)
    code_version = code_version or CodeVersion()
    # 到价提醒（v0.45.836）：与盘中轮询同一个开关（`--no-poll` / 演示模式不起）；测试可换（配假报价 / 假通知）
    if alert_checker is None and start_poller and not svc.demo:
        alert_checker = AlertChecker(svc.alert_store, quote_fn=svc.alert_quotes,
                                     session_fn=lambda: market_session(svc.now_fn()),
                                     session_day_fn=lambda: alert_session_day(svc.now_fn()),
                                     now_iso_fn=lambda: svc.now_fn().isoformat(timespec="seconds"))
    svc.alert_checker = alert_checker
    boot = f"{os.getpid()}-{time.time_ns()}"      # 这次启动的标记：原地重启后进程号不变，页面靠它认出「已经是新进程」
    allowed_hosts = {f"{h}:{port}" for h in LOOPBACK_HOSTS} | set(LOOPBACK_HOSTS)

    def _q(request: Request, name: str) -> Optional[str]:
        v = request.query_params.get(name)
        return v if v not in (None, "") else None

    def api(fn):
        def endpoint(request: Request):
            try:
                return _json(fn(request))
            except BadRequest as exc:
                body = {"error": str(exc)}
                if getattr(exc, "param", None):
                    body["param"] = exc.param
                return _json(body, 400)
        endpoint.__name__ = fn.__name__
        return endpoint

    @api
    def meta(request):
        return {"app": "Alpha Bot", "version": __version__, "demo": svc.demo,
                "session": market_session(), "settings": svc.settings(), "max_focus": MAX_FOCUS,
                "watchlist": svc.watchlist(), "ledger": svc.ledger_dates(),
                "alphabot_state": str(svc.state_dir()),
                "poller": dict(poller.status) if poller else {"running": False, "disabled": True},
                "stats": dict(svc.stats), "can_shutdown": on_shutdown is not None,
                "can_restart": on_restart is not None, "boot": boot,
                "outbound": dict(outbound) if outbound else None,
                "code": code_version.status(),
                # 开盘前自动启动（v0.45.844）：装没装、上一次结局、这个进程是不是它起的——页脚显示
                "autostart": {**AS.status(), "origin": autostart}}

    @api
    def ping(request):
        # 桌面启动器（`alphabot.launcher`）靠它认出「端口上跑的就是 Alpha Bot」——轻量，不碰账本
        return {"app": "alphabot", "version": __version__, "demo": svc.demo, "pid": os.getpid(),
                "can_shutdown": on_shutdown is not None, "from_app": from_app, "autostart": autostart,
                "can_restart": on_restart is not None, "boot": boot,
                # 有付费调用在途（对话 / 让 Claude 核对）：自动启动任务夜里见到它就不停服务
                "busy": bool(chat.busy() or thesis_claude.busy())}

    def shutdown(request: Request):
        if on_shutdown is None:
            return _json({"error": "本进程不支持从页面停止（在启动它的终端里 Ctrl-C）"}, 400)
        on_shutdown()
        return _json({"stopping": True})

    # 重启已发起、进程还在收尾的那一小段：不再接新的付费调用（核对在后台线程里跑，收尾不等它，接了就是花了钱拿不到结果）
    going = {"restart": False}
    RESTARTING = "服务正在重启，等页面刷新后再试"

    def restart(request: Request):
        if on_restart is None:
            return _json({"error": "本进程不支持从页面重启（停止服务后重新打开）"}, 400)
        if chat.busy() or thesis_claude.busy():
            return _json({"error": "有付费调用正在进行（对话或让 Claude 核对），等它结束再重启——现在重启会丢掉已经付过钱的结果"}, 409)
        going["restart"] = True
        on_restart()
        return _json({"restarting": True, "boot": boot})

    @api
    def relative_strength(request):
        return svc.relative_strength(request.path_params["ticker"])

    @api
    def live(request):
        return svc.live(request.path_params["ticker"], force=_q(request, "force") == "1")

    @api
    def overview(request):
        return svc.overview(_q(request, "date"))

    @api
    def ledger_dates(request):
        return svc.ledger_dates()

    @api
    def ledger_rows(request):
        d = _q(request, "date")
        if d is None:
            raise BadRequest("缺 date")
        return svc.ledger_rows(d, full=_q(request, "full") == "1")

    @api
    def assess(request):
        return svc.assess()

    @api
    def history(request):
        return svc.env_history(request.path_params["ticker"])

    @api
    def bars(request):
        return svc.bars(request.path_params["ticker"], cached_ohlc=request.query_params.get("ohlc") == "cached")

    @api
    def price_events(request):
        return svc.price_events(request.path_params["ticker"])

    @api
    def volume_profile(request):
        return svc.volume_profile(request.path_params["ticker"], _q(request, "window"))

    @api
    def minute_bars(request):
        return svc.minute_bars(request.path_params["ticker"], _q(request, "date"))

    @api
    def premium(request):
        return svc.premium(request.path_params["ticker"], dict(request.query_params))

    @api
    def volume_board(request):
        return svc.volume_board(request.path_params["ticker"], dict(request.query_params))

    @api
    def money_flow(request):
        return svc.money_flow(request.path_params["ticker"], refresh=_q(request, "refresh") == "1")

    @api
    def occ_volume(request):
        return svc.occ_volume(request.path_params["ticker"], refresh=_q(request, "refresh") == "1")

    @api
    def sector_map(request):
        return svc.sector_map(refresh=_q(request, "refresh") == "1")

    @api
    def futures(request):
        return svc.futures(selected=_q(request, "key") or "ES", refresh=_q(request, "refresh") == "1")

    @api
    def darkpool(request):
        return svc.darkpool(request.path_params["symbol"], refresh=_q(request, "refresh") == "1")

    @api
    def night(request):
        return svc.night(symbol=_q(request, "symbol") or None, refresh=_q(request, "refresh") == "1")

    @api
    def method(request):
        return svc.meta_texts()

    @api
    def intraday(request):
        return svc.intraday(request.path_params["ticker"], _q(request, "date"))

    @api
    def intraday_heat(request):
        return svc.intraday_heat(request.path_params["ticker"], _q(request, "date"),
                                 view=_q(request, "view") or "le_45dte", basis=_q(request, "basis") or "oi",
                                 mode=_q(request, "mode") or "level")

    @api
    def intraday_dates(request):
        return svc.intraday_dates(request.path_params["ticker"])

    @api
    def zg_decompose(request):
        return svc.zg_decompose(request.path_params["ticker"], _q(request, "date"))

    @api
    def straddle(request):
        return svc.straddle()

    @api
    def hedge(request):
        return svc.hedge()

    @api
    def wheel(request):
        return svc.wheel()

    @api
    def deep(request):
        return svc.deep(request.path_params["ticker"], _q(request, "date"))

    @api
    def thesis_auto(request):
        return svc.thesis_auto(request.path_params["ticker"], _q(request, "date"))

    @api
    def compare(request):
        return svc.compare(_q(request, "date"))

    @api
    def compare_ticker(request):
        return svc.compare_ticker(request.path_params["ticker"], _q(request, "date"))

    @api
    def wheel_screen(request):
        return svc.wheel_screen(scope=_q(request, "scope") or "watch")

    @api
    def wheel_screen_prices(request):
        return svc.wheel_screen_prices([t for t in (_q(request, "tickers") or "").split(",") if t.strip()],
                                       force=_q(request, "force") == "1")

    @api
    def wheel_screen_chain(request):
        return svc.wheel_screen_chain(request.path_params["ticker"])

    @api
    def wheel_live(request):
        return svc.wheel_live(force=_q(request, "force") == "1")

    @api
    def wheel_hedge(request):
        return svc.wheel_hedge(force=_q(request, "force") == "1")

    @api
    def hedge_live(request):
        return svc.hedge_live(force=_q(request, "force") == "1")

    @api
    def hedge_tail(request):
        return svc.tail_hedge(force=_q(request, "force") == "1")

    @api
    def hedge_beta(request):
        return svc.beta_sensitivity(force=_q(request, "force") == "1")

    @api
    def straddle_live(request):
        return svc.straddle_live(request.path_params["ticker"], force=_q(request, "force") == "1")

    @api
    def straddle_compare(request):
        return svc.straddle_compare(request.path_params["ticker"], _q(request, "as_of"))

    async def settings(request: Request):
        if request.method == "GET":
            return _json(svc.settings())
        try:
            patch = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _json({"error": "请求体须为 JSON"}, 400)
        try:
            from starlette.concurrency import run_in_threadpool
            return _json(await run_in_threadpool(svc.update_settings, patch))
        except BadRequest as exc:
            return _json({"error": str(exc)}, 400)

    async def alerts_api(request: Request):
        """GET = 列表 + 检查状态（`?ticker=` 只列这只）；POST = 新建；DELETE /api/alerts/{id} = 取消。"""
        from starlette.concurrency import run_in_threadpool
        try:
            if request.method == "GET":
                return _json(await run_in_threadpool(svc.alerts, _q(request, "ticker")))
            if request.method == "DELETE":
                return _json(await run_in_threadpool(svc.cancel_alert, request.path_params.get("aid")))
            try:
                body = await request.json()
            except (ValueError, UnicodeDecodeError):
                return _json({"error": "请求体须为 JSON"}, 400)
            return _json(await run_in_threadpool(svc.add_alert, body))
        except BadRequest as exc:
            return _json({"error": str(exc), "param": getattr(exc, "param", None)}, 400)

    async def alerts_test(request: Request):
        from starlette.concurrency import run_in_threadpool
        return _json(await run_in_threadpool(svc.alert_test_notify))

    async def chat_api(request: Request):
        """GET = 状态（开没开、今天花了多少、上限）；POST = 问一句（同步调 API，可能要一两分钟——放线程池）。"""
        from starlette.concurrency import run_in_threadpool
        if request.method == "GET":
            return _json(await run_in_threadpool(chat.status))
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _json({"error": "请求体须为 JSON"}, 400)
        if not isinstance(body, dict):
            return _json({"error": "请求体须为 JSON 对象"}, 400)
        if going["restart"]:
            return _json({"error": RESTARTING}, 503)
        try:
            return _json(await run_in_threadpool(chat.send, body.get("message"), body.get("conversation_id"),
                                                 body.get("page")))
        except ChatError as exc:
            return _json({"error": str(exc)}, exc.status)
        except Exception as exc:  # noqa: BLE001 - API 报错 / 网络 / 记账失败：原样说出类型与原因，不吞
            _log.warning("对话失败：%s: %s", type(exc).__name__, exc)
            return _json({"error": f"对话失败：{type(exc).__name__}: {exc}"}, 502)

    async def chat_conversations(request: Request):
        """历史列表（v0.45.808）：GET ?archived=1 只列已归档的。只读本机文件、不花钱。"""
        from starlette.concurrency import run_in_threadpool
        try:
            return _json(await run_in_threadpool(chat.list_conversations, _q(request, "archived") == "1"))
        except ChatError as exc:
            return _json({"error": str(exc)}, exc.status)

    async def chat_conversation(request: Request):
        """GET = 一场对话的显示记录；POST {"archived": true|false} = 归档 / 取消归档（没有删除）。"""
        from starlette.concurrency import run_in_threadpool
        cid = request.path_params["cid"]
        try:
            if request.method == "GET":
                return _json(await run_in_threadpool(chat.get_conversation, cid))
            try:
                body = await request.json()
            except (ValueError, UnicodeDecodeError):
                return _json({"error": "请求体须为 JSON"}, 400)
            if not isinstance(body, dict):
                return _json({"error": "请求体须为 JSON 对象"}, 400)
            return _json(await run_in_threadpool(chat.set_archived, cid, body.get("archived")))
        except ChatError as exc:
            return _json({"error": str(exc)}, exc.status)

    async def thesis_claude_api(request: Request):
        """GET = 条件、预估费用、今天已花、上次结果与进度；POST {"confirm": true} = 开始核对（后台跑，页面轮询 GET）。
        POST 只认真布尔 confirm：页面先弹出预估、人点了确定才带上（花钱的唯一入口）。"""
        from starlette.concurrency import run_in_threadpool
        t = request.path_params["ticker"]
        if request.method == "GET":
            return _json(await run_in_threadpool(thesis_claude.status, t, _q(request, "date")))
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _json({"error": "请求体须为 JSON"}, 400)
        if not isinstance(body, dict):
            return _json({"error": "请求体须为 JSON 对象"}, 400)
        if going["restart"]:
            return _json({"error": RESTARTING}, 503)
        try:
            return _json(await run_in_threadpool(thesis_claude.start, t, body.get("confirm")))
        except ChatError as exc:
            return _json({"error": str(exc)}, exc.status)

    def snap_now(request: Request):
        if svc.demo:
            return _json({"error": "演示模式不写快照"}, 400)
        try:
            return _json(svc.take_snapshot(request.path_params["ticker"]))
        except BadRequest as exc:
            return _json({"error": str(exc)}, 400)

    def watch(request: Request):
        try:
            return _json(svc.watch(request.path_params["ticker"]))
        except BadRequest as exc:
            return _json({"error": str(exc)}, 400)

    def index(request: Request):
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    routes = [
        Route("/", index),
        Route("/api/meta", meta),
        Route("/api/ping", ping),
        Route("/api/shutdown", shutdown, methods=["POST"]),
        Route("/api/restart", restart, methods=["POST"]),
        Route("/api/live/{ticker}", live),
        Route("/api/overview", overview),
        Route("/api/ledger/dates", ledger_dates),
        Route("/api/ledger/rows", ledger_rows),
        Route("/api/assess", assess),
        Route("/api/history/{ticker}", history),
        Route("/api/bars/{ticker}", bars),
        Route("/api/minute-bars/{ticker}", minute_bars),
        Route("/api/volume-profile/{ticker}", volume_profile),
        Route("/api/price-events/{ticker}", price_events),
        Route("/api/relative-strength/{ticker}", relative_strength),
        Route("/api/premium/{ticker}", premium),
        Route("/api/volume-board/{ticker}", volume_board),
        Route("/api/sector-map", sector_map),
        Route("/api/futures", futures),
        Route("/api/darkpool/{symbol}", darkpool),
        Route("/api/night", night),
        Route("/api/money-flow/{ticker}", money_flow),
        Route("/api/occ-volume/{ticker}", occ_volume),
        Route("/api/method", method),
        Route("/api/intraday/{ticker}", intraday),
        Route("/api/intraday-heat/{ticker}", intraday_heat),
        Route("/api/intraday-dates/{ticker}", intraday_dates),
        Route("/api/zg-decompose/{ticker}", zg_decompose),
        Route("/api/intraday/{ticker}/snap", snap_now, methods=["POST"]),
        Route("/api/watch/{ticker}", watch, methods=["POST"]),
        Route("/api/straddle", straddle),
        Route("/api/hedge", hedge),
        Route("/api/wheel", wheel),
        Route("/api/deep/{ticker}", deep),
        Route("/api/thesis-auto/{ticker}", thesis_auto),
        Route("/api/thesis-claude/{ticker}", thesis_claude_api, methods=["GET", "POST"]),
        Route("/api/compare", compare),
        Route("/api/compare/{ticker}", compare_ticker),
        Route("/api/wheel/screen", wheel_screen),
        Route("/api/wheel/screen/prices", wheel_screen_prices),
        Route("/api/wheel/screen/chain/{ticker}", wheel_screen_chain),
        Route("/api/hedge/live", hedge_live),
        Route("/api/wheel/live", wheel_live),
        Route("/api/wheel/hedge", wheel_hedge),
        Route("/api/hedge/tail", hedge_tail),
        Route("/api/hedge/beta", hedge_beta),
        Route("/api/straddle/live/{ticker}", straddle_live),
        Route("/api/straddle/compare/{ticker}", straddle_compare),
        Route("/api/settings", settings, methods=["GET", "PUT"]),
        Route("/api/alerts", alerts_api, methods=["GET", "POST"]),
        Route("/api/alerts/test-notify", alerts_test, methods=["POST"]),
        Route("/api/alerts/{aid}", alerts_api, methods=["DELETE"]),
        Route("/api/chat", chat_api, methods=["GET", "POST"]),
        Route("/api/chat/conversations", chat_conversations),
        Route("/api/chat/conversations/{cid}", chat_conversation, methods=["GET", "POST"]),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]

    @asynccontextmanager
    async def lifespan(app):
        if poller is not None and start_poller:
            poller.start()
        if alert_checker is not None and start_poller:
            alert_checker.start()
        try:
            yield
        finally:
            if poller is not None:
                poller.stop()
            if alert_checker is not None:
                alert_checker.stop()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.service = svc
    app.state.poller = poller
    return _Guard(app, allowed_hosts)


class _Guard:
    """纯 ASGI 中间件（不用装饰器 / BaseHTTPMiddleware：Starlette 0.x 与 1.x 两边都得能跑）。"""

    def __init__(self, app, allowed_hosts):
        self.app = app
        self.allowed_hosts = allowed_hosts
        self.state = app.state            # 测试经 app.state 拿 service / poller

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        host = headers.get("host", "").lower()
        method = scope.get("method", "GET")
        deny = None
        if host not in self.allowed_hosts:
            deny = (403, {"error": f"Host {host!r} 不在本机白名单（防 DNS rebinding）"})
        elif method == "OPTIONS":
            deny = (405, {"error": "不应答 CORS 预检"})
        elif method not in ("GET", "HEAD") and headers.get("x-alphabot") != "1":
            deny = (403, {"error": "写请求须带 X-AlphaBot: 1"})
        if deny is not None:
            return await JSONResponse(deny[1], status_code=deny[0])(scope, receive, send)

        # /static/ 的 JS / CSS 必须每次向服务端核对（no-cache + ETag ⇒ 没变时 304）。此前不带 Cache-Control，浏览器 /
        # 程序窗口按「启发式新鲜度」直接用缓存：升级后 index.html（no-store）是新的、app.js 却是旧的 ⇒ 新导航链接点开
        # 「没有这个页面」（v0.45.459 二次检查在浏览器里实际复现）。本机服务，核对一次只是一个 304。
        is_static = str(scope.get("path") or "").startswith("/static/")

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                hs = list(message.get("headers") or [])
                hs += [(b"content-security-policy", CSP.encode()), (b"x-content-type-options", b"nosniff"),
                       (b"referrer-policy", b"no-referrer")]
                if is_static and not any(k.lower() == b"cache-control" for k, _ in hs):
                    hs.append((b"cache-control", b"no-cache"))
                message = {**message, "headers": hs}
            await send(message)

        return await self.app(scope, receive, send_with_headers)
