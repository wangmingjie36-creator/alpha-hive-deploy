"""「夜盘」页（v0.45.859）：美股个股在正式交易时段之外的价——盘前 / 盘后的真实股票报价，加上隔夜与周末的「美股合约」参考价。

用户 2026-12-06 要的：先让设计夜盘板块，再问「能不能接入 7×24 小时平台的数据源跟踪美股的代币和合约」，看过实测后说「Build it」。

四个来源（2026-12-06 / 12-10 实测，全部公开、免登录、只读）
----------------------------------------------------
· **Yahoo 报价**（`v7/finance/quote`，一个请求取全名单）：`regularMarketPrice` + `preMarket*` / `postMarket*`。
  盘前 04:00–09:30、盘后 16:00–20:00（美东）有真实股票报价。⚠️ **隔夜（20:00–04:00）与周末没有**：12-06（周日）美东 21:59 实测
  `marketState` 是 `CLOSED`、没有任何隔夜字段——只测过这一晚，不当成定论；所以「现在是哪个时段」按时钟 + 交易日历判，不问 Yahoo。
· **Hyperliquid 的 `xyz` 市场**（`POST api.hyperliquid.xyz/info`，`metaAndAssetCtxs`）：美股永续合约，7×24 小时成交。
  ⚠️ 别的市场（`flx` / `km` / `cash` / `mkts`）也挂着同名的 NVDA，成交为 0、价停在 197–211 ⇒ **只认 `xyz`**，并且每行还要过成交量与价带两道闸。
· **Gate 的 USDT 合约**（`api.gateio.ws/api/v4/futures/usdt/{tickers,contracts}`）：扫描名单 30 只里它有 24 只是股票合约、Hyperliquid 有 14 只。
  ⚠️ **不能按名字认**：`CVX_USDT`（0.83）与 `T_USDT`（0.003）是同名的加密币，不是雪佛龙与 AT&T ⇒ 只认 `contract_type == "stocks"`
  且在交易、没在下架的；`NVDAX_USDT` 那种是停在 226 的死合约。两个接口都**不带最后成交时刻**，所以「死没死」只能靠 24 小时成交额判。
· **交易所夜盘**（v0.45.864，`api.nasdaq.com/api/quote/watchlist`，每 20 只一个请求——多的会被悄悄丢掉）：2026-12-06 周日 21:00 起，Nasdaq / NYSE Arca /
  Cboe EDGX / MEMX / 24X 五家交易所开了美东 21:00–04:00 的夜盘（Reuters 12-07、Databento 11-16；21:00 后的成交算下一个交易日）。
  Yahoo 报价接口拿不到（12-10 美东 00:28 实测 `marketState` = `PREPRE`、没有隔夜字段）；纳斯达克网站的接口给得出**带成交时刻**的最近一笔
  （12-10 00:39 实测 SPY / QQQ / JPM / AMC / XOM 都有，纽交所上市的也有）。口径照实说：
  ⚠️ 这是纳斯达克的 **NLS Plus** 口径（它自己的页面这么标），**不是全市场汇总**——别的交易所的夜盘成交未必都在里面（待验证）；
  ⚠️ 成交很稀：12-10 凌晨 JPM 一夜才约 4,300 股，00:18 一笔 311.88、00:40 一笔 314.85，一笔就差 1%；
  ⚠️ 批量接口里 `lastTradeTimestampDateTime` 是**取数那一刻**、不是成交时刻（所有票同一个值）⇒ 只认 `lastTradeTimestamp` 那串字；
  `volume` / `openingPrice` / `previousClosePrice` 也对不上别的口径（NVDA 开盘 203.58），一概不读。成交量只对选中那只另问 `info` 接口。
  只在「隔夜」时段、且已过 21:00 才去问；最近一笔早于今晚 21:00 的（盘后那笔、或还没人成交）不算夜盘成交。

口径
----
· **涨跌一律对「上一个正式收盘价」算**，并写出那是哪一天的收盘。不用平台自带的「24 小时涨跌」（对的是 24 小时前的合约价）：
  12-06 那条「英伟达暗盘涨 5.5%～7%」的新闻对的就是周末约 134 的合约低位，对周五正式收盘 138.81 最高只有 +2.7%。
  另给一个小字「对最近一笔盘前 / 盘后价」——那是新闻用的基准。
· **合约价不是股价**：没有交割，靠资金费与套利贴着股价；周五收盘那一刻 138.85 对 138.81，周末没有股价可贴。页面每一处都写「合约参考价」。
  `oraclePx` 周末跟着合约自己走（137.48 对 137.55）⇒ 不把它当股价展示。
· 两家都活着 ⇒ 用 24 小时成交额大的那家，另一家只做交叉核对（相差超过 `disagree_pct` 标出来）。每行写明来源。
· 一行合约不可用时写原因、不写价：没有合约 / 成交太少（`dead_usd` 以下）/ 与股价差得离谱（`band_pct` 以上，名字撞了或拆股没跟上）。

**只展示**：不进账本、不进评分、不进任何交易决定；不涉及在这些平台上交易。取不到都带原因返回，永不抛。不落盘。
"""
from __future__ import annotations

import json
import math
import re
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from alphabot import beta_long as BL
from alphabot import futures as FU

ET = ZoneInfo("America/New_York")
QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
HL_URL = "https://api.hyperliquid.xyz/info"
HL_DEX = "xyz"
GATE_BASE = "https://api.gateio.ws/api/v4/futures/usdt"
NASDAQ_WATCHLIST_URL = "https://api.nasdaq.com/api/quote/watchlist"
NASDAQ_INFO_URL = "https://api.nasdaq.com/api/quote/{t}/info"
#: 纳斯达克的两类代码：按「是不是 ETF」取下标
ASSET_CLASSES = ("stocks", "etf")
#: 纳斯达克 watchlist 一个请求最多回几只（12-10 实测：问 30 只回前 20 只，其余不报错地丢掉）
NASDAQ_BATCH = 20
#: 纳斯达克的接口要浏览器 User-Agent（同 `nasdaq_options`）；另两家对它无所谓
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

#: 大盘两只，固定排在最前（Gate 有它们的合约；Hyperliquid 上是指数合约 SP500 / XYZ100，口径不同，不拿来顶替）
MARKET: Tuple[str, ...] = ("SPY", "QQQ")
SOURCE_ZH = {"hyperliquid": "Hyperliquid", "gate": "Gate"}
#: Hyperliquid `xyz` 市场上逐只对过价、确认是这只股票的名字（2026-12-06：合约价与 Yahoo 正式收盘相差都在 1.5% 以内）。
#: 这个市场还挂着原油 `CL`、玉米 `CORN`、黄金 `GOLD`、欧元 `EUR` 这类**不是股票**的品种，接口里没有品类字段，
#: 而 `CL` 也是高露洁的股票代码 ⇒ 名单外的名字要 Gate 有同名股票合约、**且两家价相差不超过 `corroborate_pct`** 才认
#: （`contract_view`；只看同名不够——Gate 哪天上了高露洁的合约，原油就会被同名「证实」），否则写「没法确认」。
HL_VERIFIED = frozenset({"NVDA", "TSLA", "MSFT", "QCOM", "META", "AMZN", "RKLB", "CRCL", "CVX", "COST", "DELL", "MU", "NFLX",
                         "SNOW", "AAPL", "GOOGL"})

RULES = {
    "quote_ttl_live_sec": 60,        # 盘前 / 盘中 / 盘后：Yahoo 报价一分钟一次
    "quote_ttl_idle_sec": 900,       # 隔夜 / 休市：Yahoo 这时不会有新价
    "contract_ttl_sec": 30,          # 两家合约行情（各一个请求取全）
    "contract_kinds_ttl_sec": 21600, # Gate 哪些合约是股票：六小时认一次
    "fail_ttl_sec": 120,
    "bars_ttl_sec": 300,
    "refresh_min_sec": 15,           # 手动刷新的下限（免得连点打外站）
    "refresh_sec": 60,               # 页面多久自动问一次本机服务
    "chart_days": 4,                 # 走势图往回看几天（周一早上够得着上周五收盘）
    "chart_interval_min": 15,
    "dead_usd": 1000.0,              # 24 小时成交额低于这个 ⇒ 当成死合约，不显示价
    "thin_usd": 100000.0,            # 低于这个 ⇒ 显示但标「成交很少」
    "band_pct": 25.0,                # 合约价与最近的股价相差超过这个 ⇒ 对不上，不显示（只防名字撞了 / 拆股没跟上这种量级的错）
    "disagree_pct": 1.0,             # 两家相差超过这个 ⇒ 标出来
    "corroborate_pct": 3.0,          # Hyperliquid 名单外的名字：与 Gate 同名股票合约相差在这以内才认是同一只
                                     # （2026-12-06 晚两家都有的 95 只实测最大相差 1.89%；这个数是选的、没检验过）
    "nasdaq_ttl_sec": 60,            # 交易所夜盘最近一笔（纳斯达克，每 20 只一个请求；第一次另把认不出的换类再问）
    "nasdaq_unknown_ttl_sec": 21600, # 两类都认不出的代码：六小时内不再问（之后重认一次，免得纳斯达克偶发的一次拒绝把一只票藏一整夜）
    "exchange_overnight_open_et": "21:00",   # 交易所夜盘 21:00–04:00（20:00–21:00 交易所停一小时）
    "pre_open_et": "04:00",
    "regular_open_et": "09:30",
    "post_close_et": "20:00",
    "post_close_early_et": "17:00",  # 提前收盘日（13:00 收）盘后到 17:00
}

REASONS = {
    "demo": "演示模式不取行情",
    "no_fetcher": "没有取数函数",
    "rate_limited": "Yahoo 限流",
    "fetch_error": "取数出错",
    "empty": "没有返回数据",
    "bad_format": "返回的格式认不出",
    "no_quote": "Yahoo 没有这只的报价",
    "no_contract": "两家平台都没有这只的股票合约",
    "dead": "合约 24 小时几乎没有成交，价不可信",
    "mismatch": "合约价与股价差得离谱（可能是同名的别的品种，或拆股没跟上）",
    "no_price": "合约没有报价",
    "unverified": "Hyperliquid 上有同名品种，但没法确认它是这只股票（那里也有原油、外汇等同名的非股票品种；Gate 没有同名股票合约，或两家价对不上）",
    "source_down": "合约行情没取到",
    "no_bars": "没取到走势",
    "bad_symbol": "代码写法认不出",
    "not_open_yet": "交易所夜盘美东 21:00 才开（20:00–21:00 交易所停一小时）",
    "no_overnight_trade": "今晚 21:00 以来还没有交易所成交（纳斯达克给的最近一笔早于今晚开盘）",
    "nasdaq_unknown": "纳斯达克认不出这个代码",
    "nasdaq_missing": "纳斯达克这次没给这只（没说原因）",
    "nasdaq_down": "交易所夜盘（纳斯达克）这次没取到",
}

SESSIONS = {
    "pre": "盘前",
    "regular": "盘中",
    "post": "盘后",
    "overnight": "隔夜",
    "closed": "休市",
}

CAVEATS = (
    "合约价不是股价：它是平台上自己成交出来的，靠套利贴着股价；周末和隔夜没有股价可贴，可能偏离，开盘时不一定兑现。",
    "合约成交很小：英伟达合约一整个周末约成交 170 万股，平时正股一天三亿多股。成交额小的行标了灰，别当真。",
    "涨跌都对「上一个正式收盘价」算。平台和新闻里的涨幅常对的是 24 小时前或周末低位，数字会大很多。",
    "盘前 / 盘后的股票报价来自 Yahoo，成交稀、价差大，一笔小单就能成一个价。隔夜（美东 20:00–04:00）与周末 Yahoo 没有个股报价（2026-12-06、12-10 两晚实测）。",
    "交易所夜盘（美东 21:00–04:00，2026-12-06 起五家交易所开）是真实的股票成交，取自纳斯达克网站，口径是它的 NLS Plus、不是全市场汇总；"
    "量极小（一夜几千股的票常见），一笔就能差 1%，看它旁边的成交时刻。",
    "只看行情：这些平台对美国用户有交易限制，这里只读公开行情、只做展示，不涉及交易。",
)
DISCLAIMER = ("合约参考价来自 Hyperliquid（xyz 市场）与 Gate 的公开行情，不是股票报价；交易所夜盘成交取自纳斯达克网站（NLS Plus 口径，不是全市场汇总）。"
              "只展示，不进评分、不进账本，不是交易建议。")


def _num(x, positive: bool = True) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or (positive and v <= 0):
        return None
    return v


def pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """`a` 相对 `b` 的涨跌（%）。缺一个 ⇒ None。"""
    if a is None or b is None or b <= 0:
        return None
    return round((a / b - 1.0) * 100.0, 3)


def et_of(ts: Optional[float]) -> Optional[datetime]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=ET)
    except (OverflowError, OSError, ValueError):
        return None


def et_str(ts: Optional[float]) -> Optional[str]:
    d = et_of(ts)
    return d.strftime("%Y-%m-%d %H:%M") if d else None


def norm_ticker(s) -> Optional[str]:
    t = str(s or "").strip().upper()
    if not t or len(t) > 8 or not all(c.isalnum() or c in ".-" for c in t) or not t[0].isalpha():
        return None
    return t


# ── 时段（按时钟 + 交易日历，不问 Yahoo）─────────────────────────────────

DayInfo = Callable[[date], Tuple[bool, dtime]]      # 日期 → (是不是交易日, 那天的收盘时刻)


def _t(key: str) -> dtime:
    return dtime.fromisoformat(RULES[key])


def post_end(close_t: dtime) -> dtime:
    return _t("post_close_et") if close_t >= dtime(16, 0) else _t("post_close_early_et")


def session_at(now: datetime, day_info: DayInfo) -> str:
    """美东 `now` 属于哪个时段。隔夜 = 美东 20:00 到次日 04:00，且接下来那个早上是交易日（周日晚算、周五晚不算）。"""
    now = now.astimezone(ET)
    d, t = now.date(), now.time()
    trading, close_t = day_info(d)
    if t < _t("pre_open_et"):
        return "overnight" if trading else "closed"
    if trading:
        if t < _t("regular_open_et"):
            return "pre"
        if t < close_t:
            return "regular"
        if t < post_end(close_t):
            return "post"
    if t >= _t("post_close_et") and day_info(d + timedelta(days=1))[0]:
        return "overnight"
    return "closed"


def next_change(now: datetime, day_info: DayInfo) -> Optional[dict]:
    """下一次换时段：`{key, at_et}`。往后找 8 天（最长的连休也够）。"""
    now = now.astimezone(ET)
    cur = session_at(now, day_info)
    for i in range(9):
        d = now.date() + timedelta(days=i)
        close_t = day_info(d)[1]
        for t in sorted({_t("pre_open_et"), _t("regular_open_et"), close_t, post_end(close_t), _t("post_close_et")}):
            at = datetime.combine(d, t, tzinfo=ET)
            if at <= now:
                continue
            key = session_at(at, day_info)
            if key != cur:
                return {"key": key, "label": SESSIONS[key], "at_et": at.strftime("%Y-%m-%d %H:%M")}
    return None


def exchange_overnight_start(now: datetime) -> datetime:
    """这一夜交易所夜盘的开盘时刻（美东 21:00）：20:00 以后 ⇒ 今天 21:00（可能还没到），04:00 以前 ⇒ 昨天 21:00。
    只在 `session_at` 判为「隔夜」时用。"""
    now = now.astimezone(ET)
    d = now.date() if now.time() >= _t("post_close_et") else now.date() - timedelta(days=1)
    return datetime.combine(d, _t("exchange_overnight_open_et"), tzinfo=ET)


def prev_trading_day(d: date, day_info: DayInfo) -> Optional[str]:
    for i in range(1, 15):
        x = d - timedelta(days=i)
        if day_info(x)[0]:
            return x.isoformat()
    return None


# ── Yahoo 报价（含盘前 / 盘后字段）────────────────────────────────────────

def quote_row(q: dict) -> dict:
    return {"price": _num(q.get("regularMarketPrice")), "prev_close": _num(q.get("regularMarketPreviousClose")),
            "time": _num(q.get("regularMarketTime")), "state": q.get("marketState"),
            "pre_price": _num(q.get("preMarketPrice")), "pre_time": _num(q.get("preMarketTime")),
            "post_price": _num(q.get("postMarketPrice")), "post_time": _num(q.get("postMarketTime")),
            "name": q.get("shortName") or q.get("longName")}


def fetch_quotes(symbols: Iterable[str], yf_data=None) -> Tuple[Optional[Dict[str, dict]], dict]:
    """`({代码（大写）: quote_row}, {reason, retry_after_sec?})`。一个请求。`yf_data` 只给测试注入（注入时不过限流闸）。"""
    syms = list(dict.fromkeys(symbols))
    gated: Callable = lambda fn, what: fn()   # noqa: E731
    try:
        if yf_data is None:
            from yfinance.data import YfData  # noqa: PLC0415
            yf_data = YfData()
            try:
                import yf_gate  # noqa: PLC0415
                gated = yf_gate.gated_call
            except Exception:  # noqa: BLE001 - 闸门不可得不阻断（与 futures / sector_map 同）
                pass

        def call():
            r = yf_data.get(QUOTE_URL, params={"symbols": ",".join(syms)}, timeout=20)
            code = getattr(r, "status_code", 200)
            if code == 429:
                raise RuntimeError("Too Many Requests")      # 闸门按这句话认限流并进冷却
            if code != 200:
                raise RuntimeError(f"http_{code}")
            return r.json()
        js = gated(call, "night.quote")
        out = {str(q["symbol"]).upper(): quote_row(q)
               for q in ((js or {}).get("quoteResponse") or {}).get("result") or []
               if isinstance(q, dict) and q.get("symbol")}
        if not out:
            return None, {"reason": "empty"}
        return out, {"reason": None}
    except Exception as exc:  # noqa: BLE001 - 取不到只是这页没数，页面照实写
        if BL._rate_limited(exc):
            return None, {"reason": "rate_limited", "retry_after_sec": BL._retry_after()}
        return None, {"reason": "fetch_error", "detail": f"{type(exc).__name__}: {str(exc)[:80]}"}


def base_close(q: Optional[dict], session: str, today: str, day_info: DayInfo) -> dict:
    """上一个正式收盘价与它的日期。`live` = 正股此刻在常规时段交易（这时基准是昨收，`live_price` 是现价）。

    判 `live`：这份报价是今天的，并且 Yahoo 自报 `REGULAR` 或时钟在盘中。「Yahoo 自报」管「时钟已到盘后、手上还是收盘前取的
    那份报价」——那时把现价当收盘价就错了；「是今天的」管刚开盘还没成交的票（报价仍是上一场的收盘，基准不能再往前推一天）。"""
    if not q or q.get("price") is None:
        return {"reason": "no_quote"}
    at = et_of(q.get("time"))
    q_day = at.date().isoformat() if at else None
    if q_day == today and (q.get("state") == "REGULAR" or session == "regular"):
        d = datetime.fromisoformat(q_day or today).date()
        return {"live": True, "live_price": q["price"], "close": q.get("prev_close"),
                "close_date": prev_trading_day(d, day_info), "reason": None if q.get("prev_close") else "no_quote"}
    return {"live": False, "live_price": None, "close": q["price"], "close_date": q_day, "reason": None}


def ext_quote(q: Optional[dict], base: dict) -> Optional[dict]:
    """最近一笔盘前 / 盘后的股票成交：取时刻晚的那个，且要晚于正式时段那笔。正股盘中 ⇒ None。"""
    if not q or base.get("live") or base.get("close") is None:
        return None
    best = None
    for kind in ("pre", "post"):
        p, ts = q.get(f"{kind}_price"), q.get(f"{kind}_time")
        if p is None or ts is None or (q.get("time") is not None and ts <= q["time"]):
            continue
        if best is None or ts > best["ts"]:
            best = {"kind": kind, "price": p, "ts": ts}
    if best is None:
        return None
    return {"kind": best["kind"], "kind_zh": SESSIONS[best["kind"]], "price": best["price"], "time_et": et_str(best["ts"]),
            "pct": pct(best["price"], base["close"])}


# ── 合约行情（Hyperliquid / Gate）─────────────────────────────────────────

HttpJson = Callable[[str, Optional[dict]], object]


def http_json(url: str, body: Optional[dict] = None, timeout: float = 20.0):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=timeout) as r:  # noqa: S310
        return json.loads(r.read())


def _safe(fn: Callable[[], object], parse: Callable[[object], Optional[dict]]) -> Tuple[Optional[dict], dict]:
    try:
        js = fn()
    except Exception as exc:  # noqa: BLE001
        return None, {"reason": "fetch_error", "detail": f"{type(exc).__name__}: {str(exc)[:80]}"}
    try:
        out = parse(js)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        out = None
    if out is None:
        return None, {"reason": "bad_format"}
    if not out:
        return None, {"reason": "empty"}
    return out, {"reason": None}


def parse_hl(js) -> Optional[Dict[str, dict]]:
    """`metaAndAssetCtxs` → `{代码: {price, vol_usd}}`。名字必须正好是 `xyz:<代码>`（别的市场的同名品种不认）。"""
    if not isinstance(js, list) or len(js) < 2 or not isinstance(js[0], dict) or not isinstance(js[1], list):
        return None
    out: Dict[str, dict] = {}
    prefix = HL_DEX + ":"
    for u, c in zip(js[0].get("universe") or [], js[1]):
        name = str((u or {}).get("name") or "")
        if not name.startswith(prefix) or not isinstance(c, dict) or (u or {}).get("isDelisted"):
            continue
        out[name[len(prefix):].upper()] = {"price": _num(c.get("markPx")), "vol_usd": _num(c.get("dayNtlVlm"), positive=False)}
    return out


def parse_gate_kinds(js) -> Optional[Dict[str, bool]]:
    """`contracts` → `{合约名: True}`，只留股票合约（`contract_type == "stocks"`）、在交易、没在下架的。"""
    if not isinstance(js, list):
        return None
    return {str(c["name"]).upper(): True for c in js
            if isinstance(c, dict) and c.get("name") and c.get("contract_type") == "stocks"
            and c.get("status") == "trading" and not c.get("in_delisting")}


def parse_gate(js, kinds: Dict[str, bool]) -> Optional[Dict[str, dict]]:
    """`tickers` → `{代码: {price, vol_usd}}`，只认 `kinds` 里登记为股票的 `<代码>_USDT`。"""
    if not isinstance(js, list):
        return None
    out: Dict[str, dict] = {}
    for x in js:
        name = str((x or {}).get("contract") or "").upper() if isinstance(x, dict) else ""
        if not name.endswith("_USDT") or name not in kinds:
            continue
        out[name[:-5]] = {"price": _num(x.get("mark_price")) or _num(x.get("last")),
                          "vol_usd": _num(x.get("volume_24h_quote"), positive=False)}
    return out


def fetch_hl(http: Optional[HttpJson] = None) -> Tuple[Optional[dict], dict]:
    http = http or http_json
    return _safe(lambda: http(HL_URL, {"type": "metaAndAssetCtxs", "dex": HL_DEX}), parse_hl)


def fetch_gate_kinds(http: Optional[HttpJson] = None) -> Tuple[Optional[dict], dict]:
    http = http or http_json
    return _safe(lambda: http(GATE_BASE + "/contracts", None), parse_gate_kinds)


def fetch_gate(kinds: Dict[str, bool], http: Optional[HttpJson] = None) -> Tuple[Optional[dict], dict]:
    http = http or http_json
    return _safe(lambda: http(GATE_BASE + "/tickers", None), lambda js: parse_gate(js, kinds))


# ── 交易所夜盘（纳斯达克网站）──────────────────────────────────────────────

_NQ_TIME = re.compile(r"^([A-Z][a-z]{2}) (\d{1,2}), (\d{4}) (\d{1,2}):(\d{2}) (AM|PM) ET$")
_NQ_MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
_NQ_BAD = re.compile(r"bad symbol\.\s*([A-Z0-9.\-]+)\s*$", re.IGNORECASE)


def nasdaq_symbol(ticker: str) -> str:
    """名单里的写法 → 纳斯达克的写法（`BRK-B` → `BRK.B`；12-10 实测 `BRK-B` 回「Symbol not exists」）。"""
    return ticker.upper().replace("-", ".")


def parse_nasdaq_time(s) -> Optional[int]:
    """「Dec 10, 2026 12:40 AM ET」→ epoch 秒（只到分钟）。别的写法（只有日期、「Closed at …」）一律 None，不猜。"""
    m = _NQ_TIME.match(str(s or "").strip())
    if not m or m.group(1) not in _NQ_MONTHS:
        return None
    mon, day, year, hh, mm, ap = m.groups()
    try:
        at = datetime(int(year), _NQ_MONTHS[mon], int(day), int(hh) % 12 + (12 if ap == "PM" else 0), int(mm), tzinfo=ET)
    except ValueError:
        return None
    return int(at.timestamp())


def parse_nasdaq_watchlist(js) -> Optional[dict]:
    """watchlist → `{"rows": {纳斯达克代码: {price, ts}}, "unknown": [认不出的代码]}`。格式不对 ⇒ None。

    只读 `lastSalePrice` 与 `lastTradeTimestamp`（成交时刻那串字）；`lastTradeTimestampDateTime` 是取数那一刻，不读。"""
    if not isinstance(js, dict) or not isinstance(js.get("status"), dict):
        return None
    data = js.get("data")
    if data is not None and not isinstance(data, list):
        return None
    rows = {}
    for r in data or []:
        if not isinstance(r, dict) or not r.get("symbol"):
            continue
        rows[str(r["symbol"]).upper()] = {"price": _num(str(r.get("lastSalePrice") or "").replace("$", "").replace(",", "")),
                                          "ts": parse_nasdaq_time(r.get("lastTradeTimestamp"))}
    unknown = []
    for b in js["status"].get("bCodeMessage") or []:
        m = _NQ_BAD.search(str((b or {}).get("errorMessage") or "")) if isinstance(b, dict) else None
        if m:
            unknown.append(m.group(1).upper())
    return {"rows": rows, "unknown": unknown}


def watchlist_url(pairs: Iterable[Tuple[str, str]]) -> str:
    return NASDAQ_WATCHLIST_URL + "?" + "&".join("symbol=" + urllib.parse.quote(f"{s.lower()}|{c}", safe="|.")
                                                 for s, c in pairs)


def fetch_nasdaq(tickers: Iterable[str], etf: Iterable[str] = (), http: Optional[HttpJson] = None,
                 skip: Iterable[str] = ()) -> Tuple[Optional[dict], dict]:
    """名单里每只的纳斯达克最近一笔：`({代码: {price, ts, asset_class}}, meta)`。永不抛。

    · 一个请求最多 `NASDAQ_BATCH` 只（12-10 实测问 30 只只回前 20 只，多的**悄悄丢掉、不报错**）⇒ 分批问。
    · 先按 `etf` 里的当 ETF、其余当股票；纳斯达克**明说**认不出的（`bCodeMessage`），换另一类再问一次（ETF 按股票问会被拒）。
      两次都明说认不出的记在 `meta["unknown"]`，调用方把它们传回 `skip`，以后就不再问。
    · 既没给数、也没说认不出的（被悄悄丢掉的）记在 `meta["missing"]`，**不当认不出**、下次照问。
    · 任何一批没取到 ⇒ 整份算没取到（不拿半份冒充全份）。"""
    http, etf, skip = http or http_json, set(etf), set(skip)
    syms = {nasdaq_symbol(t): t for t in dict.fromkeys(tickers) if t not in skip}
    out: Dict[str, dict] = {}
    missing: List[str] = []
    todo = [(s, ASSET_CLASSES[syms[s] in etf]) for s in syms]
    for _attempt in range(2):
        retry = []
        for i in range(0, len(todo), NASDAQ_BATCH):
            chunk = todo[i:i + NASDAQ_BATCH]
            got, meta = _safe(lambda: http(watchlist_url(chunk), None), parse_nasdaq_watchlist)
            if got is None:
                return None, meta
            cls, bad = dict(chunk), set(got["unknown"])
            for s, row in got["rows"].items():
                if s in cls:
                    out[syms[s]] = {**row, "asset_class": cls[s]}
            for s, c in chunk:
                if syms[s] in out:
                    continue
                if s in bad:
                    retry.append((s, ASSET_CLASSES[c == "stocks"]))      # 换另一类
                else:
                    missing.append(syms[s])
        todo = retry
        if not todo:
            break
    unknown = [syms[s] for s, _c in todo] + [t for t in dict.fromkeys(tickers) if t in skip]
    meta = {"reason": None, "unknown": unknown, "missing": list(dict.fromkeys(missing))}
    if not out:
        return None, {**meta, "reason": "empty"}
    return out, meta


def parse_nasdaq_info(js) -> Optional[dict]:
    """info → `{price, ts, volume}`。`volume` 是纳斯达克 NLS Plus 口径的累计量（从哪一刻累计没核实，页面照写）。"""
    data = (js or {}).get("data") if isinstance(js, dict) else None
    p = (data or {}).get("primaryData") if isinstance(data, dict) else None
    if not isinstance(p, dict):
        return None
    clean = lambda v: str(v or "").replace("$", "").replace(",", "")   # noqa: E731
    return {"price": _num(clean(p.get("lastSalePrice"))), "ts": parse_nasdaq_time(p.get("lastTradeTimestamp")),
            "volume": _num(clean(p.get("volume")), positive=False), "status": data.get("marketStatus")}


def fetch_nasdaq_info(ticker: str, asset_class: str, http: Optional[HttpJson] = None) -> Tuple[Optional[dict], dict]:
    http = http or http_json
    url = NASDAQ_INFO_URL.format(t=urllib.parse.quote(nasdaq_symbol(ticker), safe=".")) + f"?assetclass={asset_class}"
    return _safe(lambda: http(url, None), parse_nasdaq_info)


def overnight_view(row: Optional[dict], start_ts: int, now_ts: int, close: Optional[float], ext: Optional[dict],
                   unknown: bool = False, missing: bool = False) -> dict:
    """这只票今晚的交易所夜盘最近一笔。最近一笔早于今晚 21:00（盘后那笔 / 还没人成交）⇒ 不算，写原因。"""
    if unknown:
        return {"available": False, "reason": "nasdaq_unknown", "reason_zh": REASONS["nasdaq_unknown"]}
    if missing and not row:
        return {"available": False, "reason": "nasdaq_missing", "reason_zh": REASONS["nasdaq_missing"]}
    if not row or row.get("price") is None or row.get("ts") is None:
        return {"available": False, "reason": "no_overnight_trade", "reason_zh": REASONS["no_overnight_trade"]}
    ts = int(row["ts"])
    if ts < start_ts or ts > now_ts + 120:        # 时刻只到分钟；比此刻还晚两分钟以上的不认
        return {"available": False, "reason": "no_overnight_trade", "reason_zh": REASONS["no_overnight_trade"]}
    return {"available": True, "price": row["price"], "time_et": et_str(ts), "age_min": max(0, (now_ts - ts) // 60),
            "pct_close": pct(row["price"], close), "pct_ext": pct(row["price"], (ext or {}).get("price"))}


def contract_key(ticker: str) -> str:
    """名单里的写法 → 合约名里的写法。带点 / 横线的（`BRK-B`）两家都没有，原样返回就是查不到。"""
    return ticker.upper()


def contract_view(ticker: str, hl: Optional[dict], gate: Optional[dict], ref: Optional[float], down: Iterable[str] = ()) -> dict:
    """这只票的合约参考价：两家各过「有价 / 没死 / 价带」三道闸，活着的里用成交额大的那家，另一家做交叉核对。

    `ref` = 最近的股票价（盘中现价 / 盘前盘后价 / 正式收盘价），只用来防量级错；没有它就不做价带核对。
    `down` = 这次没取到的来源：两家都没有而其中有没取到的 ⇒ 原因写「没取到」，不写「没有合约」。"""
    key, alive, rejected = contract_key(ticker), [], []
    down = list(down)
    gate_price = ((gate or {}).get(key) or {}).get("price")
    for src, book in (("hyperliquid", hl), ("gate", gate)):
        row = (book or {}).get(key)
        if not row:
            continue
        price, vol = row.get("price"), row.get("vol_usd")
        why = None
        if src == "hyperliquid" and key not in HL_VERIFIED and not (
                price is not None and gate_price is not None
                and abs(price / gate_price - 1.0) * 100.0 <= RULES["corroborate_pct"]):
            # 名单外：身份要靠 Gate 的同名股票合约 + 两家价对得上来证；Gate 这次没取到 ⇒ 是「没取到」，不是「对不上」
            why = ("source_down" if "gate" in down and price is not None else "unverified")
        elif price is None:
            why = "no_price"
        elif vol is None or vol < RULES["dead_usd"]:
            why = "dead"
        elif ref is not None and abs(price / ref - 1.0) * 100.0 > RULES["band_pct"]:
            why = "mismatch"
        if why:
            rejected.append({"source": src, "source_zh": SOURCE_ZH[src], "reason": why, "reason_zh": REASONS[why]})
        else:
            alive.append({"source": src, "price": price, "vol_usd": vol})
    if not alive:
        why = rejected[0]["reason"] if rejected else ("source_down" if down else "no_contract")
        return {"available": False, "reason": why, "reason_zh": REASONS[why], "rejected": rejected}
    alive.sort(key=lambda a: -a["vol_usd"])
    best, other = alive[0], (alive[1] if len(alive) > 1 else None)
    out = {"available": True, "source": best["source"], "source_zh": SOURCE_ZH[best["source"]], "price": best["price"],
           "vol_usd": round(best["vol_usd"], 0), "thin": best["vol_usd"] < RULES["thin_usd"], "rejected": rejected, "other": None}
    if other:
        diff = pct(other["price"], best["price"])
        out["other"] = {"source": other["source"], "source_zh": SOURCE_ZH[other["source"]], "price": other["price"],
                        "vol_usd": round(other["vol_usd"], 0), "diff_pct": diff,
                        "disagree": diff is not None and abs(diff) > RULES["disagree_pct"]}
    return out


def build_rows(tickers: Iterable[str], quotes: Optional[Dict[str, dict]], hl: Optional[dict], gate: Optional[dict], *,
               session: str, today: str, day_info: DayInfo, focus: Iterable[str] = (), down: Iterable[str] = (),
               exchange: Optional[dict] = None) -> List[dict]:
    """一只票一行。排序：大盘两只在前，其余按「最能代表此刻的那个涨跌」的绝对值从大到小，没有数的在最后。

    `exchange`（只在隔夜时段给）：`{state: ok | not_open_yet | nasdaq_down, book, unknown, missing, start_ts, now_ts}`——
    交易所夜盘最近一笔（纳斯达克）。有今晚的成交 ⇒ 它就是这一行的主涨跌（真实股票成交，排在合约参考价前面）。"""
    focus_set, rows = set(focus), []
    for t in dict.fromkeys(tickers):
        q = (quotes or {}).get(t.upper())
        base = base_close(q, session, today, day_info)
        ext = ext_quote(q, base)
        close = base.get("close")
        night = None
        if exchange is not None:
            st = exchange.get("state")
            if st in ("not_open_yet", "nasdaq_down"):
                night = {"available": False, "reason": st, "reason_zh": REASONS[st]}
            else:
                night = overnight_view((exchange.get("book") or {}).get(t), exchange["start_ts"], exchange["now_ts"], close, ext,
                                       unknown=t in set(exchange.get("unknown") or ()),
                                       missing=t in set(exchange.get("missing") or ()))
        ref = base.get("live_price") or ((night or {}).get("price") if (night or {}).get("available") else None) \
            or (ext or {}).get("price") or close
        c = contract_view(t, hl, gate, ref, down)
        if c["available"]:
            c["pct_close"] = pct(c["price"], close)
            c["pct_ext"] = pct(c["price"], ext["price"]) if ext else None
            c["pct_live"] = pct(c["price"], base.get("live_price"))
            c["pct_night"] = pct(c["price"], night["price"]) if (night or {}).get("available") else None
        live_pct = pct(base.get("live_price"), close)
        if base.get("live"):
            head = live_pct
        elif (night or {}).get("available"):
            head = night["pct_close"]
        else:
            head = c.get("pct_close") if c["available"] else (ext or {}).get("pct")
        rows.append({"ticker": t, "name": (q or {}).get("name"), "market": t in MARKET, "focus": t in focus_set,
                     "close": close, "close_date": base.get("close_date"), "live": bool(base.get("live")),
                     "live_price": base.get("live_price"), "live_pct": live_pct,
                     "quote_reason": base.get("reason"), "quote_reason_zh": REASONS.get(base.get("reason")),
                     "ext": ext, "night": night, "contract": c, "headline_pct": head})
    order = {t: i for i, t in enumerate(MARKET)}
    rows.sort(key=lambda r: (0, order[r["ticker"]], 0.0) if r["market"]
              else (1, 0, -abs(r["headline_pct"])) if r["headline_pct"] is not None else (2, 0, 0.0))
    return rows


# ── 走势（选中那只）───────────────────────────────────────────────────────

def parse_hl_bars(js) -> Optional[List[dict]]:
    if not isinstance(js, list):
        return None
    out = {}
    for b in js:
        ts, c = _num((b or {}).get("t")), _num((b or {}).get("c"))
        if ts is not None and c is not None:
            out[int(ts // 1000)] = {"ts": int(ts // 1000), "close": c}
    return [out[k] for k in sorted(out)]


def parse_gate_bars(js) -> Optional[List[dict]]:
    if not isinstance(js, list):
        return None
    out = {}
    for b in js:
        ts, c = _num((b or {}).get("t")), _num((b or {}).get("c"))
        if ts is not None and c is not None:
            out[int(ts)] = {"ts": int(ts), "close": c}
    return [out[k] for k in sorted(out)]


def fetch_contract_bars(source: str, ticker: str, start_ts: int, end_ts: int, http: Optional[HttpJson] = None) -> Tuple[Optional[List[dict]], dict]:
    """选中那只、选中那家的 15 分钟线：`[{ts, close}]`（`ts` = 那根开始的 epoch 秒）。"""
    http, key, iv = http or http_json, contract_key(ticker), f"{RULES['chart_interval_min']}m"
    if source == "hyperliquid":
        body = {"type": "candleSnapshot", "req": {"coin": f"{HL_DEX}:{key}", "interval": iv,
                                                  "startTime": start_ts * 1000, "endTime": end_ts * 1000}}
        fn, parse = (lambda: http(HL_URL, body)), parse_hl_bars
    elif source == "gate":
        url = f"{GATE_BASE}/candlesticks?contract={key}_USDT&interval={iv}&from={start_ts}&to={end_ts}"
        fn, parse = (lambda: http(url, None)), parse_gate_bars
    else:
        return None, {"reason": "no_contract"}
    try:
        js = fn()
    except Exception as exc:  # noqa: BLE001
        return None, {"reason": "fetch_error", "detail": f"{type(exc).__name__}: {str(exc)[:80]}"}
    rows = parse(js)
    if rows is None:
        return None, {"reason": "bad_format"}
    return (rows, {"reason": None}) if rows else (None, {"reason": "no_bars"})


def _fetch_history(yf_module, symbol: str, ensure: Callable[[], None]):
    import yf_daily  # noqa: PLC0415
    ensure()
    # source 必须是字面量（守卫按字面量核对注册表）。含盘前盘后（04:00–20:00）；只画线，末根没收完也照画
    hist, _ = yf_daily.history(yf_module.Ticker(symbol), source="alphabot_night_bars", interval="15m",
                               auto_adjust=False, prepost=True, period="5d")
    return [{"ts": b["ts"], "close": b["close"]} for b in FU.bars_from_history(hist)]


def fetch_stock_bars(symbol: str, *, yf_module=None) -> Tuple[List[dict], dict]:
    """正股含盘前盘后的 15 分钟线（Yahoo）。`(线, {reason, retry_after_sec?})`，永不抛。"""
    ensure: Callable[[], None] = lambda: None  # noqa: E731
    try:
        if yf_module is None:
            import yfinance as yf_module  # noqa: PLC0415
            try:
                from yf_gate import ensure  # noqa: PLC0415
            except Exception:  # noqa: BLE001
                pass
        rows = _fetch_history(yf_module, symbol, ensure)
    except Exception as exc:  # noqa: BLE001
        if BL._rate_limited(exc):
            return [], {"reason": "rate_limited", "retry_after_sec": BL._retry_after()}
        return [], {"reason": "fetch_error", "detail": type(exc).__name__}
    return rows, {"reason": None if rows else "no_bars"}


def chart_points(stock: Iterable[dict], contract: Iterable[dict], start_ts: int, day_info: DayInfo) -> List[dict]:
    """两条线并到同一条时间轴（15 分钟一格，谁没有就空着）：`[{ts, et, session, stock, contract}]`。"""
    step = RULES["chart_interval_min"] * 60
    grid: Dict[int, dict] = {}
    for key, rows in (("stock", stock), ("contract", contract)):
        for b in rows or []:
            ts = int(b["ts"]) // step * step
            if ts < start_ts:
                continue
            grid.setdefault(ts, {"ts": ts, "stock": None, "contract": None})[key] = round(float(b["close"]), 4)
    out = []
    for ts in sorted(grid):
        at = datetime.fromtimestamp(ts, tz=ET)
        out.append({**grid[ts], "et": at.strftime("%m-%d %H:%M"), "session": session_at(at, day_info)})
    return out


def public_rules() -> dict:
    return {**RULES, "sessions": dict(SESSIONS), "market": list(MARKET), "hl_dex": HL_DEX, "source_zh": dict(SOURCE_ZH)}
