"""「期指」页（v0.45.856）：美股股指期货报价、当前这一场的分钟走势、相对现货的升贴水、VIX 期货曲线，外加原油 / 黄金 / 10 年美债期货。

用户 2026-12-03 要的（四项都选了）：四大期指报价、分钟走势图、相对现货的升贴水、VIX 期货 / 其他。「其他」没说具体哪些，
默认放原油（CL）、黄金（GC）、10 年美债（ZN）——与期指同一个报价请求，不多花请求。

数据（2026-12-03 实测）
------------------------
· **报价**：Yahoo 报价接口（`v7/finance/quote`），期指 + 对应现货指数 + ^VIX 一个请求取全。期货报价**延迟约 10 分钟**
  （实测最后成交是 606 秒前的；接口自报 `exchangeDataDelayedBy` = 10）。`underlyingSymbol` 是当前主力合约（如 `ESZ26.CME`），
  `expireIsoDate` 是到期日——换月那天基差会跳，所以页面写出合约与到期日。
· **涨跌的基准**是 Yahoo 给的 `regularMarketPreviousClose`。实测 ES 是 7415.5，既不等于 16:00 那根也不等于 16:14 那根分钟线的收盘
  ⇒ 口径没核实，页面写成「对 Yahoo 昨收」，不写成「对结算价」。
· **分钟线**：Yahoo 1 分钟线，经全仓唯一入口 `yf_daily`（来源 `alphabot_futures_minute`）、限流闸 `yf_gate`。
  按**具体合约**取（`ESZ26.CME`，实测可取），不按连续合约 `ES=F` 取：连续合约换月那天整条线会断层。
  ⚠️ 期货一场跨美东午夜（18:00 开、次日 17:00 收），所以按**带时区的时刻**认分钟，不按「HH:MM + 单个日期」
  （`price_intraday.rows_from_history` / `drop_forming` 那套只适用于股票，**不能复用**）；`period="1d"` 只给到午夜后
  （实测 19 根）⇒ 取 5 天、在代码里从这一场的 18:00 开始切。
· **VIX 期货**：Yahoo 没有（`VX=F` 不返回），改用 CBOE 官网期货报价接口 `get_quotes_combined?symbol=VX`。只留月度合约
  （`VX/Z6` 这种）；周度合约（`VX49/Z6`）几乎没成交、`settlement` 填的是月度合约的值。`0.0` = 没有成交 ⇒ 缺失，不当 0。
  实测每行 `settlement == prev_settlement` ⇒ 页面只写「上一结算」。`lastUpdate` 是芝加哥时间。

升贴水（基差）怎么算
--------------------
**不拿两份报价相减**：期货报价晚 10 分钟、现货指数几乎实时，十分钟的指数波动可以比基差本身还大。一律用**同一个美东分钟**的
两根分钟线：
· 现货盘中（09:30–收盘）：两边都有的最近那一分钟，期货收盘 − 指数收盘；写出是哪一分钟。
· 现货收盘后：冻结在收盘那一刻——指数取那天最后一根（16:00 那根是官方收盘价，提前收盘日是 13:00），期货取它前一分钟
  （15:59）那根的收盘（= 16:00:00 那一刻的价）。2026-12-03 实测 ES 15:59 → 7414.0、SPX 收盘 7405.98 ⇒ +8.02；若取 16:00 那根
  （7418.0，是 16:00–16:01 的成交）会多出 4 点。
· 盘外的「隐含现货涨跌」= (期货现价 − 收盘基差) ÷ 现货收盘 − 1：假定隔夜基差不变（持有成本一夜只差零点几点）。只是折算，不是报价。

**只展示**：不进账本、不进评分、不进任何交易决定。取不到 / 被限流都带原因返回，永不抛。
"""
from __future__ import annotations

import json
import math
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from alphabot import beta_long as BL

ET = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")
QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
VX_URL = "https://www.cboe.com/us/futures/api/get_quotes_combined/?symbol=VX&rootsymbol=null"
SOURCE = "yfinance"

#: 四大股指期货（E-mini）与各自的现货指数。`key` 是页面与接口里的写法
INDEX_FUTURES: Tuple[dict, ...] = (
    {"key": "ES", "symbol": "ES=F", "name": "标普 500 E-mini", "cash": "^GSPC", "cash_name": "标普 500"},
    {"key": "NQ", "symbol": "NQ=F", "name": "纳斯达克 100 E-mini", "cash": "^NDX", "cash_name": "纳斯达克 100"},
    {"key": "YM", "symbol": "YM=F", "name": "道琼斯 E-mini", "cash": "^DJI", "cash_name": "道琼斯工业"},
    {"key": "RTY", "symbol": "RTY=F", "name": "罗素 2000 E-mini", "cash": "^RUT", "cash_name": "罗素 2000"},
)
#: 「其他」（用户没指定，默认这三只；同一个报价请求）
OTHER_FUTURES: Tuple[dict, ...] = (
    {"key": "CL", "symbol": "CL=F", "name": "WTI 原油", "unit": "美元 / 桶"},
    {"key": "GC", "symbol": "GC=F", "name": "黄金", "unit": "美元 / 盎司"},
    {"key": "ZN", "symbol": "ZN=F", "name": "10 年期美债", "unit": "价格（不是收益率）"},
)
VIX_SPOT = "^VIX"

RULES = {
    "quote_ttl_live_sec": 60,       # 期货报价本来就晚 10 分钟，一分钟一次足够；也是请求量的硬上限（≤ 每分钟 1 个报价请求）
    "quote_ttl_idle_sec": 600,      # 期货休市（周末 / 每天 17–18 点）时
    "quote_fail_ttl_sec": 60,
    "bars_ttl_selected_sec": 60,    # 选中那一对（画图）：一分钟一根，刷得再勤也没有新东西
    "bars_ttl_other_sec": 300,      # 没选中的三对：现货盘中只为算实时基差，五分钟一次
    "bars_ttl_idle_sec": 1800,      # 现货收盘后的指数分钟线（收盘价不会再变）
    "bars_fail_ttl_sec": 120,
    "bars_period": "5d",            # 周一早上也要够得着上周五的收盘
    "vx_ttl_sec": 120,
    "vx_fail_ttl_sec": 300,
    "live_lag_max_sec": 1500,       # 最后成交距取数超过这么久 ⇒ 当成休市（延迟 10 分钟 + 余量）
    "default_delay_sec": 600,       # 报价没写延迟时按 10 分钟（实测值）
    "forming_margin_sec": 60,       # 判「没收完」时在报价延迟上再加的余量（实测最后成交 606 秒前，标称 600）
    "close_pending_retry_sec": 60,  # 收盘基差还判不了（close_pending）时多久再取
    "close_pending_max_min": 45,    # 收盘后这么久还判不了 ⇒ 改报 close_unconfirmed、回到闲时间隔（不整晚每分钟重取）
    "close_basis_window_min": 5,    # 期货在收盘前一分钟没成交时，最多往前找几分钟
    "session_open_et": "18:00",     # CME 股指期货一场从美东 18:00 开始
    "last_seen_min_days": 10,       # 报价没写合约月份也没写到期日时，沿用上次那张合约至少要离到期这么多天（主力合约约在到期前 8 天换月）
}

REASONS = {
    "demo": "演示模式不取行情",
    "rate_limited": "Yahoo 限流",
    "fetch_error": "取数出错",
    "empty": "Yahoo 没有返回报价",
    "no_fetcher": "没有取数函数",
    "no_quote": "这一只没有报价",
    "no_contract": "报价里没写当前合约，取不了分钟线",
    "no_bars": "没取到分钟线",
    "no_cash_close": "指数分钟线里找不到收盘那一根",
    "no_fut_at_close": "期货在现货收盘前几分钟都没有成交",
    "close_pending": "现货刚收盘，分钟线还没送到收盘那一分钟（期货晚约 10 分钟、罗素 2000 指数晚约 15 分钟），稍后再算",
    "close_unconfirmed": "收盘后很久仍没有收盘那一分钟的线，不拿别的分钟顶替",
    "no_common_minute": "期货与指数没有同一分钟的线",
    "vx_empty": "CBOE 没有返回 VIX 月度期货",
    "vx_parse": "CBOE 返回的格式认不出",
}

DISCLAIMER = ("期货报价约晚 10 分钟（Yahoo）；VIX 期货来自 CBOE 官网的延迟报价。只展示，不进评分、不进账本，不是交易建议。")


def _num(x, positive: bool = True) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or (positive and v <= 0):
        return None
    return v


# ── 报价 ────────────────────────────────────────────────────────────────

def all_symbols() -> List[str]:
    return [f["symbol"] for f in INDEX_FUTURES] + [f["cash"] for f in INDEX_FUTURES] \
        + [f["symbol"] for f in OTHER_FUTURES] + [VIX_SPOT]


#: 具体合约的写法：根 + 月份字母 + 两位年份 + 交易所（`ESZ26.CME`）
_CONTRACT_RE = re.compile(r"^([A-Z]{1,3})([FGHJKMNQUVXZ])(\d{2})\.([A-Z]+)$")
#: 股指期货只有季月合约、到期月就是合约月。⚠️ 只给 `INDEX_FUTURES` 用：CL 的到期月比合约月早一个月（实测 CLG27 到期 2027-01-20）
_QUARTER_CODE = {3: "H", 6: "M", 9: "U", 12: "Z"}


def contract_ok(symbol, root: str) -> bool:
    """是不是 `root` 的一张具体合约（带月份与年份）。"""
    m = _CONTRACT_RE.match(str(symbol or ""))
    return bool(m) and m.group(1) == root


def resolve_contract(row: Optional[dict], root: str, seen: Optional[dict], today: str) -> Tuple[Optional[str], Optional[str]]:
    """股指期货这一行该用哪张合约取分钟线 → `(合约代码, 来源)`；来源 `quote` / `expiry` / `last_seen`，都没有 ⇒ `(None, None)`。

    Yahoo 有时把 `underlyingSymbol` 写成不带月份的 `ES.CME`（2026-12-04 收盘后到 12-06，四只都是，v0.45.883）——拿它去取分钟线
    必然失败，四对的升贴水、隐含现货和走势图会整页空着。认不出月份时：
      · 报价里有到期日 ⇒ 按到期月推（股指期货只有季月）；
      · 到期日也没有 ⇒ 沿用本进程上次见到的那张，**只在它离到期还远时**（> `last_seen_min_days` 天）：临近到期那几天
        报价可能已经换月，拿旧合约的收盘基差去配新合约的价，隐含现货会凭空差出一个季度的持有成本（约 0.8%）；
      · 都没有 ⇒ None，页面写「没写当前合约」，不发注定失败的请求。
    `seen` = 上次见到的 `{"symbol", "expiry"}`。"""
    if not row:
        return None, None
    if row.get("contract_symbol"):
        return row["contract_symbol"], "quote"
    exp, raw = row.get("expiry"), str(row.get("contract_raw") or "")
    if exp and exp >= today and _QUARTER_CODE.get(int(exp[5:7])) and re.match(rf"^{root}\.[A-Z]+$", raw):
        return f"{root}{_QUARTER_CODE[int(exp[5:7])]}{exp[2:4]}.{raw.split('.')[1]}", "expiry"
    if not exp and seen and seen.get("expiry"):
        left = (datetime.fromisoformat(seen["expiry"]) - datetime.fromisoformat(today)).days
        if left > RULES["last_seen_min_days"]:
            return seen["symbol"], "last_seen"
    return None, None


def quote_row(q: dict) -> dict:
    """Yahoo 报价的一项 → 页面要的字段。合约写法去掉交易所后缀（`ESZ26.CME` → `ESZ26`），原样另存（取分钟线用）。
    只认带月份的具体合约；写成 `ES.CME` 这种的不当合约，原文留在 `contract_raw`（由 `resolve_contract` 决定怎么办）。"""
    raw = q.get("underlyingSymbol") if q.get("quoteType") == "FUTURE" else None
    contract = raw if raw and contract_ok(raw, str(q.get("symbol") or "").upper().split("=")[0]) else None
    delay = _num(q.get("exchangeDataDelayedBy"), positive=False)
    return {"price": _num(q.get("regularMarketPrice")), "prev_close": _num(q.get("regularMarketPreviousClose")),
            "time": _num(q.get("regularMarketTime")), "state": q.get("marketState"),
            "delay_min": delay, "name": q.get("shortName") or q.get("longName"),
            "contract_symbol": contract, "contract": contract.split(".")[0] if contract else None, "contract_raw": raw,
            "expiry": str(q.get("expireIsoDate") or "")[:10] or None, "exchange": q.get("exchange"),
            "type": q.get("quoteType")}


def fetch_quotes(symbols: Iterable[str], yf_data=None) -> Tuple[Optional[Dict[str, dict]], dict]:
    """`({Yahoo 代码（大写）: quote_row}, {reason, retry_after_sec?})`。一个请求。`yf_data` 只给测试注入（注入时不过限流闸）。"""
    syms = list(dict.fromkeys(symbols))
    gated: Callable = lambda fn, what: fn()   # noqa: E731
    try:
        if yf_data is None:
            from yfinance.data import YfData  # noqa: PLC0415
            yf_data = YfData()
            try:
                import yf_gate  # noqa: PLC0415
                gated = yf_gate.gated_call
            except Exception:  # noqa: BLE001 - 闸门不可得不阻断（与 sector_map / price_ohlc 同）
                pass

        def call():
            r = yf_data.get(QUOTE_URL, params={"symbols": ",".join(syms)}, timeout=20)
            code = getattr(r, "status_code", 200)
            if code == 429:
                raise RuntimeError("Too Many Requests")      # 闸门按这句话认限流并进冷却
            if code != 200:
                raise RuntimeError(f"http_{code}")
            return r.json()
        js = gated(call, "futures.quote")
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


def quote_status(q: Optional[dict], now_ts: float) -> dict:
    """一只期货此刻算不算在交易：看最后成交离现在多久（期货近 23 小时连续交易，不能用股票的 09:30–16:00）。
    不写死 CME 假日表——休市时最后成交自然就旧了。"""
    if not q or q.get("time") is None:
        return {"live": False, "lag_sec": None}
    lag = max(0.0, now_ts - q["time"])
    return {"live": lag <= RULES["live_lag_max_sec"], "lag_sec": round(lag, 0)}


def change(q: Optional[dict]) -> Tuple[Optional[float], Optional[float]]:
    """(涨跌点数, 涨跌幅 %)，对 Yahoo 的 `regularMarketPreviousClose`。缺一个就都没有。"""
    if not q or q.get("price") is None or q.get("prev_close") is None:
        return None, None
    d = q["price"] - q["prev_close"]
    return d, d / q["prev_close"] * 100


# ── 分钟线 ──────────────────────────────────────────────────────────────

def bars_from_history(hist) -> List[dict]:
    """yfinance 分钟线 DataFrame → `[{ts, et, close, open, high, low}]`，按时刻升序。`et` = 美东 `YYYY-MM-DD HH:MM`
    （显式换到美东，不信索引自带的时区）；`ts` = epoch 秒。四个价有一个缺 / 非正 / 高低颠倒的行跳过。"""
    cols = getattr(hist, "columns", ())
    if hist is None or not hasattr(hist, "index") or any(f not in cols for f in ("Open", "High", "Low", "Close")):
        return []
    out: Dict[int, dict] = {}
    for ts, o, hi, lo, c in zip(hist.index, hist["Open"], hist["High"], hist["Low"], hist["Close"]):
        try:
            when = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
            if when.tzinfo is None:            # 没带时区的不猜
                continue
            et = when.astimezone(ET)
        except (AttributeError, TypeError, ValueError):
            continue
        o, hi, lo, c = _num(o), _num(hi), _num(lo), _num(c)
        if None in (o, hi, lo, c) or hi < lo:
            continue
        key = int(et.timestamp())
        out[key] = {"ts": key, "et": et.strftime("%Y-%m-%d %H:%M"), "open": round(o, 4), "high": round(max(hi, o, c), 4),
                    "low": round(min(lo, o, c), 4), "close": round(c, 4)}
    return [out[k] for k in sorted(out)]


def _fetch_history(yf_module, symbol: str, ensure: Callable[[], None]):
    import yf_daily  # noqa: PLC0415
    ensure()
    # source 必须是字面量（守卫按字面量核对注册表）；分钟线不做「最近一场缺没缺」的日历判断，末根由 drop_forming 处理
    hist, _ = yf_daily.history(yf_module.Ticker(symbol), source="alphabot_futures_minute", interval="1m",
                               auto_adjust=False, prepost=True, period=RULES["bars_period"])
    return bars_from_history(hist)


def fetch_bars(symbol: str, *, yf_module=None) -> Tuple[List[dict], dict]:
    """`(分钟线, {n, reason, retry_after_sec?})`。`symbol` 是具体合约（`ESZ26.CME`）或指数（`^GSPC`）。永不抛。"""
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
            return [], {"n": 0, "reason": "rate_limited", "retry_after_sec": BL._retry_after()}
        return [], {"n": 0, "reason": "fetch_error", "detail": type(exc).__name__}
    return rows, {"n": len(rows), "reason": None if rows else "no_bars"}


def forming_cut_sec(q: Optional[dict], default: Optional[float] = None) -> float:
    """「多晚以内的那根算没收完」：报价自报的延迟（分钟 → 秒；0 就是 0，不当缺失）+ 余量。没写延迟 ⇒ `default`
    （缺省按期货实测的 10 分钟）。指数这边自报延迟：^GSPC / ^NDX / ^DJI 是 0、^RUT 是 15（2026-12-04 实测）。"""
    dm = (q or {}).get("delay_min")
    base = dm * 60 if isinstance(dm, (int, float)) else (RULES["default_delay_sec"] if default is None else default)
    return base + RULES["forming_margin_sec"]


def drop_forming(bars: List[dict], now_ts: float, delay_sec: float) -> Tuple[List[dict], int]:
    """丢掉还没收完的分钟：一根在 `ts + 60` 才收完；报价晚 `delay_sec` 秒，所以「此刻」按 `now − delay` 算。"""
    cut = now_ts - max(0.0, delay_sec)
    kept = [b for b in bars if b["ts"] + 60 <= cut]
    return kept, len(bars) - len(kept)


def session_start(last_et: datetime) -> datetime:
    """`last_et`（美东）所在那一场期货的开始：之前最近的那个 18:00（美东）。周末打开时传最后一根的时刻，
    得到的是周五那一场（周四 18:00 开始）。"""
    hh, mm = (int(x) for x in RULES["session_open_et"].split(":"))
    start = last_et.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return start if start <= last_et else start - timedelta(days=1)


def session_slice(bars: List[dict]) -> List[dict]:
    """只留最后一根所在的那一场（从它之前最近的 18:00 起）。"""
    if not bars:
        return []
    start = session_start(datetime.fromtimestamp(bars[-1]["ts"], ET)).timestamp()
    return [b for b in bars if b["ts"] >= start]


# ── 基差 ────────────────────────────────────────────────────────────────

def _by_minute(bars: List[dict]) -> Dict[str, dict]:
    return {b["et"]: b for b in bars}


def cash_close(cash_bars: List[dict], before_date: Optional[str] = None) -> Optional[dict]:
    """指数最近一个收盘：最后一个交易日（早于 `before_date`，给了的话）的最后一根。返回 `{date, et, close}`。
    16:00 那根是官方收盘价；提前收盘日最后一根是 13:00——按数据认，不查日历。"""
    days = sorted({b["et"][:10] for b in cash_bars if before_date is None or b["et"][:10] < before_date})
    if not days:
        return None
    last = [b for b in cash_bars if b["et"][:10] == days[-1]][-1]
    return {"date": days[-1], "et": last["et"], "close": last["close"]}


def close_basis(fut_bars: List[dict], cash_bars: List[dict], before_date: Optional[str] = None,
                close_of: Optional[Callable[[str], Optional[str]]] = None) -> dict:
    """现货收盘那一刻的基差：期货取指数收盘那一分钟的**前一分钟**那根的收盘（= 收盘那一刻的价），没有就往前最多
    `close_basis_window_min` 分钟找。两种「还判不了」⇒ `close_pending`（不往前找、调用方不缓存）：
    · 指数最后一根不在收盘那一分钟（`close_of(日期)` 给 `HH:MM`，按日历，提前收盘日是 13:00）：收盘前取的线、或延迟源
      还没送到收盘（^RUT 报价自报晚 15 分钟，收盘后一刻钟内分钟线只到 15:4x——那一根不是收盘价）；
    · 期货分钟线还没走过收盘那一分钟（期货晚约 10 分钟）。
    `close_of` 为 None 或判不了 ⇒ 不核对收盘时刻（只靠数据）。返回 `{basis, fut_price, fut_et, cash_close, cash_date, cash_et}` 或 `{reason}`。"""
    cc = cash_close(cash_bars, before_date)
    if cc is None:
        return {"reason": "no_cash_close"}
    want = close_of(cc["date"]) if close_of else None
    if want and cc["et"][11:16] != want:
        return {"reason": "close_pending", "cash_date": cc["date"], "cash_close": None}
    if not fut_bars or fut_bars[-1]["et"] <= cc["et"]:
        # 期货分钟线还没走过收盘那一分钟：「往前找几分钟」此时会把收盘前的某根当成收盘价，必须等
        return {"reason": "close_pending", "cash_date": cc["date"], "cash_close": cc["close"]}
    at = datetime.strptime(cc["et"], "%Y-%m-%d %H:%M")
    fm = _by_minute(fut_bars)
    for k in range(1, int(RULES["close_basis_window_min"]) + 1):
        b = fm.get((at - timedelta(minutes=k)).strftime("%Y-%m-%d %H:%M"))
        if b is not None:
            return {"reason": None, "basis": round(b["close"] - cc["close"], 4), "fut_price": b["close"], "fut_et": b["et"],
                    "cash_close": cc["close"], "cash_date": cc["date"], "cash_et": cc["et"]}
    return {"reason": "no_fut_at_close", "cash_date": cc["date"], "cash_close": cc["close"]}


def live_basis(fut_bars: List[dict], cash_bars: List[dict], day: str) -> dict:
    """现货盘中：`day` 这天两边都有的最近一分钟，期货收盘 − 指数收盘。返回 `{basis, et, fut_price, cash_price}` 或 `{reason}`。"""
    cm = {b["et"]: b for b in cash_bars if b["et"][:10] == day}
    fm = _by_minute(fut_bars)
    common = sorted(set(cm) & set(fm))
    if not common:
        return {"reason": "no_common_minute"}
    k = common[-1]
    return {"reason": None, "basis": round(fm[k]["close"] - cm[k]["close"], 4), "et": k,
            "fut_price": fm[k]["close"], "cash_price": cm[k]["close"]}


def implied_cash(fut_price: Optional[float], cb: dict) -> dict:
    """盘外：按收盘基差把期货现价折算成现货（假定隔夜基差不变）。返回 `{price, change, change_pct}`，判不了是空 dict。"""
    if fut_price is None or cb.get("reason") is not None or cb.get("basis") is None or not cb.get("cash_close"):
        return {}
    px = fut_price - cb["basis"]
    return {"price": round(px, 2), "change": round(px - cb["cash_close"], 2),
            "change_pct": round((px / cb["cash_close"] - 1) * 100, 3)}


# ── VIX 期货（CBOE）──────────────────────────────────────────────────────

def _http_get(url: str) -> bytes:
    """固定的公开 https 地址；代理沿用本进程环境（`alphabot.outbound` 启动时设好的），urllib 自己读代理变量。"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310
        return r.read()


def _mmddyyyy(s) -> Optional[str]:
    try:
        return datetime.strptime(str(s), "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def parse_vx(js: dict) -> Tuple[List[dict], dict]:
    """CBOE `get_quotes_combined` → 月度合约按到期日升序 `[{symbol, expiry, last, prev_settle, change, volume, prev_oi}]`
    与 `{updated_ct, updated_et, n_weekly_skipped}`。只留 `VX/` 开头的（月度）；`0.0` 记缺失。"""
    rows, weekly = [], 0
    for r in (js or {}).get("data") or []:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "")
        if not sym.startswith("VX/"):
            weekly += sym.startswith("VX")
            continue
        exp = _mmddyyyy(r.get("expiration"))
        if exp is None:
            continue
        last, prev = _num(r.get("last_price")), _num(r.get("prev_settlement"))
        rows.append({"symbol": sym, "expiry": exp, "last": last, "prev_settle": prev,
                     "change": round(last - prev, 4) if last is not None and prev is not None else None,
                     "volume": _num(r.get("volume"), positive=False), "prev_oi": _num(r.get("prev_open_int"), positive=False)})
    rows.sort(key=lambda x: x["expiry"])
    upd = (js or {}).get("lastUpdate")
    upd_et = None
    try:
        dt = datetime.fromisoformat(str(upd))
        upd_et = (dt if dt.tzinfo else dt.replace(tzinfo=CT)).astimezone(ET).isoformat(timespec="seconds")
    except ValueError:
        pass
    return rows, {"updated_ct": upd, "updated_et": upd_et, "n_weekly_skipped": weekly}


def fetch_vx(http_get: Optional[Callable[[str], bytes]] = None) -> Tuple[Optional[dict], dict]:
    """`({rows, updated_ct, updated_et, n_weekly_skipped}, {reason})`。永不抛。"""
    try:
        raw = (http_get or _http_get)(VX_URL)
        js = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception as exc:  # noqa: BLE001
        return None, {"reason": "fetch_error", "detail": f"{type(exc).__name__}: {str(exc)[:80]}"}
    if not isinstance(js, dict):
        return None, {"reason": "vx_parse"}
    rows, meta = parse_vx(js)
    if not rows:
        return None, {"reason": "vx_empty"}
    return {"rows": rows, **meta}, {"reason": None}


def vx_term(spot: Optional[float], rows: List[dict]) -> dict:
    """VIX 现货与前两个月度合约的关系（只算差，不下结论）。价用最新成交，没有就用上一结算并标出来。
    形态：M1 与 M2 差在 ±1% 以内算持平（与扫描侧 `vix_term_structure` 的 2% 不同：这里只是个展示标签，阈值写在这）。"""
    def px(r):
        return (r["last"], "last") if r.get("last") is not None else (r.get("prev_settle"), "prev_settle")
    out: dict = {"flat_band_pct": 1.0}
    if len(rows) >= 1:
        p1, s1 = px(rows[0])
        out.update(m1=p1, m1_basis=s1, m1_symbol=rows[0]["symbol"])
        if spot is not None and p1 is not None:
            out["m1_minus_spot"] = round(p1 - spot, 3)
    if len(rows) >= 2:
        p2, s2 = px(rows[1])
        out.update(m2=p2, m2_basis=s2, m2_symbol=rows[1]["symbol"])
        if out.get("m1") is not None and p2 is not None:
            gap = (p2 / out["m1"] - 1) * 100
            out["m2_vs_m1_pct"] = round(gap, 2)
            out["shape"] = "flat" if abs(gap) <= out["flat_band_pct"] else ("contango" if gap > 0 else "backwardation")
    return out


def public_rules() -> dict:
    return {"reasons": dict(REASONS), "quote_ttl_live_sec": RULES["quote_ttl_live_sec"],
            "quote_ttl_idle_sec": RULES["quote_ttl_idle_sec"], "bars_ttl_selected_sec": RULES["bars_ttl_selected_sec"],
            "bars_ttl_other_sec": RULES["bars_ttl_other_sec"], "live_lag_max_sec": RULES["live_lag_max_sec"],
            "close_basis_window_min": RULES["close_basis_window_min"], "session_open_et": RULES["session_open_et"],
            "index_futures": [dict(f) for f in INDEX_FUTURES], "other_futures": [dict(f) for f in OTHER_FUTURES]}


def utc_iso(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(ET).isoformat(timespec="seconds") if ts else None

