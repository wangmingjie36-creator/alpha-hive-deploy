"""纳斯达克网站期权链 → `cboe_options.quote_held` 同形的报价（v0.45.841）。给接货页「此刻浮动」当兜底；v0.45.854 起也给接货账本**收盘盯市**、v0.45.855 起给**盘中自动买回**当备用源。

为什么有它
----------
2026-12-01 用户截图：接货页「此刻浮动」里 XOM 那一行写「这只票的报价没取到」。实测 CBOE 的 XOM 文件最后成交停在
11-24（`stale_vintage`，与 11 月那批停更的票同一现象，见 auto-memory `alpha-hive-cboe-stale-intraday.md`）；
同一时刻 `api.nasdaq.com/api/quote/{T}/option-chain` 给得出这张合约的 bid / ask。用户定：「改，只限此刻浮动」。

⚠️ 适用范围（用户定的，别扩）
  · `AlphaBotService._wheel_quote`（接货页「此刻浮动」，只显示、不写账本）；CBOE 取得到就不碰它。
  · v0.45.854（用户 2026-12-03 定「把纳斯达克也接到账本盯市上」）：`sell_put_wheel._default_fallback_quote`——接货账本收盘盯市，
    CBOE 整条链陈旧 / 没返回 / 判不了日期时给**持仓那几张合约**盯市，腿上记 `mark_source`。**只盯市**：
    v0.45.855（用户同日定「把自动买回也接上纳斯达克」）：`sell_put_wheel._fallback_buyback`——盘中那一轮判 put 自动买回，
    同一判据：`session_live` 且日期是今天、要有标的现价（只在那一场进行中给），否则不平。
    接货账本的**开仓、到期结算仍只认 CBOE**（预注册 §2.2 / §2.3 / §6）。要再扩先问用户。
  · 卖权账本、溢价页、日报**仍只认 CBOE**（预注册的数据源，换源 = 版本变 = 样本截断）。

这个接口的已知短处（照实说，不当成和 CBOE 同等可靠）
  · 网站自己用的**非公开**接口：要浏览器 User-Agent，格式随时可能变 ⇒ 解析不出就如实返回原因，不猜。
  · 每行合约**没有自己的报价时间**；只有页头一个「LAST TRADE: $x (AS OF DEC 1, 2026 10:51 AM ET)」。
    这个时刻的日期不是此刻应有的交易会话（`cboe_options.session_date_at`，与 CBOE 同一判据）⇒ `stale_vintage`，整份不用。
  · 缺的值写成 `"--"` ⇒ 当缺失（None），**不当 0**；mid 判据由调用方用账本同一个 `mark_of`。
  · 标的现价只在那一场还在进行时给（盘中的最新成交）；收盘后页头的价可能是盘后价，不拿来顶 ⇒ `price_unavailable`
    （与 `quote_held` 同语义：报价照给、现价不给）。
  · 合约用 `drillDownURL` 末段认（形如 `nvda--261211c00160000`，即补了「-」的 OCC 符号），不靠「Dec 11」这种不带年份的列。

联网走 urllib（读环境里的代理变量；Alpha Bot 启动时 `alphabot/outbound.py` 已按探活结果设好）。永不抛。
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
URL = "https://api.nasdaq.com/api/quote/{t}/option-chain"
#: 先按股票问；纳斯达克说「Symbol not exists」再按 ETF 问（NVDL 这类 ETF 用 assetclass=etf）
ASSET_CLASSES = ("stocks", "etf")
TIMEOUT_SEC = 20
MAX_BODY_BYTES = 4_000_000
SOURCE = "nasdaq"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130 Safari/537.36")

_AS_OF = re.compile(r"\$\s*([0-9][0-9,]*\.?[0-9]*)\s*\(AS OF\s+([A-Z]{3})\s+(\d{1,2}),\s*(\d{4})\s+(\d{1,2}):(\d{2})\s*(AM|PM)\s*ET\)",
                    re.IGNORECASE)
#: v0.45.855：收盘后过一阵页头只剩日期「LAST TRADE: $161.36 (AS OF DEC 3, 2026)」（2026-12-03 实测：16:12 ET 还带
#: 「3:18 PM ET」，16:49 ET 已只剩日期）。日期照样能核对是不是这一场；时刻没有就记空、不编一个。
_AS_OF_DATE = re.compile(r"\$\s*([0-9][0-9,]*\.?[0-9]*)\s*\(AS OF\s+([A-Z]{3})\s+(\d{1,2}),\s*(\d{4})\s*\)", re.IGNORECASE)
_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
_DRILL = re.compile(r"([a-z0-9.]+)-*(\d{6})([cp])(\d{8})$", re.IGNORECASE)


def _num(v) -> Optional[float]:
    """纳斯达克的数是字符串（"1,234.50" / "--" / None）。缺失、非数、非正有限值以外的一律 None（不当 0）。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(str(v).replace(",", "").replace("$", "").strip())
    except ValueError:
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def parse_last_trade(text: Optional[str]) -> Optional[tuple]:
    """「LAST TRADE: $163.315 (AS OF DEC 1, 2026 10:51 AM ET)」→ (价, 美东 aware datetime)；解析不了 None。"""
    m = _AS_OF.search(text or "")
    if not m:
        return None
    px, mon, day, year, hh, mm, ap = m.groups()
    month = _MONTHS.get(mon.upper())
    if month is None:
        return None
    h = int(hh) % 12 + (12 if ap.upper() == "PM" else 0)
    try:
        ts = datetime(int(year), month, int(day), h, int(mm), tzinfo=ET)
    except ValueError:
        return None
    return _num(px), ts


def parse_last_trade_date(text: Optional[str]) -> Optional[tuple]:
    """「LAST TRADE: $161.36 (AS OF DEC 3, 2026)」（只有日期，收盘后一阵起的格式）→ (价, date)；解析不了 None。"""
    m = _AS_OF_DATE.search(text or "")
    if not m:
        return None
    px, mon, day, year = m.groups()
    month = _MONTHS.get(mon.upper())
    if month is None:
        return None
    try:
        return _num(px), date(int(year), month, int(day))
    except ValueError:
        return None


def drill_symbol(url: Optional[str]) -> Optional[tuple]:
    """`/market-activity/.../nvda--261211c00160000` → ("NVDA", "261211", 160.0)（只认形状，不认看涨 / 看跌）。"""
    m = _DRILL.search(str(url or "").rstrip("/").rsplit("/", 1)[-1])
    if not m:
        return None
    root, ymd, _cp, strike = m.groups()
    return root.upper(), ymd, int(strike) / 1000.0


def _http_get(url: str) -> bytes:
    import urllib.request  # noqa: PLC0415
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:  # noqa: S310 - 固定的公开 https 地址
        return r.read(MAX_BODY_BYTES + 1)


def chain_url(ticker: str, asset_class: str, expiry: str) -> str:
    return (f"{URL.format(t=ticker.upper())}?assetclass={asset_class}&limit=1000&fromdate={expiry}&todate={expiry}"
            "&excode=oprac&callput=callput&money=all&type=all")


def _fetch_json(ticker: str, expiry: str, get: Callable[[str], bytes]) -> tuple:
    """→ (data | None, 原因 | None, 用的 assetclass)。"""
    last_reason = None
    for ac in ASSET_CLASSES:
        try:
            body = get(chain_url(ticker, ac, expiry))
        except Exception as exc:  # noqa: BLE001 - 网络 / HTTP 错：如实带原因返回
            code = getattr(exc, "code", None)
            if code == 400:       # 纳斯达克对「这个 assetclass 下没有这只票」回 400 + Symbol not exists
                last_reason = "nasdaq_symbol_not_found"
                continue
            return None, f"nasdaq_fetch_error:{type(exc).__name__}{f':{code}' if code else ''}", ac
        if len(body) > MAX_BODY_BYTES:
            return None, "nasdaq_body_too_large", ac
        try:
            js = json.loads(body)
        except ValueError:
            return None, "nasdaq_bad_json", ac
        data = (js or {}).get("data") if isinstance(js, dict) else None
        if not data:
            last_reason = "nasdaq_symbol_not_found"
            continue
        return data, None, ac
    return None, last_reason or "nasdaq_symbol_not_found", None


def quote_held(ticker: str, symbols: List[str], *, now_et: Optional[datetime] = None,
               http_get: Optional[Callable[[str], bytes]] = None) -> dict:
    """`cboe_options.quote_held` 同形：`{available, reason, underlying_price, underlying_price_source, session_live,
    vintage_date, payload_last_trade_time, expected_date, quotes, source}`。合约报价形如 `{bid, ask, last, oi, volume}`。

    任何一个到期日的链取不到 / 判不了日期 / 日期不是此刻那一场 ⇒ 整份不可得（quotes 全 None），不拼半份。"""
    import cboe_options as CB  # noqa: PLC0415 - 只借 OCC 解析与「此刻应有的会话日期」判据（与 CBOE 同一口径）
    base = {"available": False, "reason": None, "underlying_price": None, "underlying_price_source": None,
            "session_live": None, "vintage_date": None, "payload_last_trade_time": None, "expected_date": None,
            "quotes": {s: None for s in symbols}, "source": SOURCE}
    if not symbols:
        return {**base, "reason": "no_symbols"}
    parsed = {s: CB._parse_occ(s) for s in symbols}
    bad = [s for s, p in parsed.items() if p is None or not s.upper().startswith(ticker.upper().replace("-", ""))]
    if bad:
        return {**base, "reason": "nasdaq_bad_symbol"}
    now = (now_et or datetime.now(ET)).astimezone(ET)
    expected = CB.session_date_at(now)
    get = http_get or _http_get
    quotes: Dict[str, Optional[dict]] = dict(base["quotes"])
    vintage, stamp, px, timed = None, None, None, True
    for expiry in sorted({p[0] for p in parsed.values()}):
        data, why, _ac = _fetch_json(ticker, expiry, get)
        if data is None:
            return {**base, "reason": why}
        lt = parse_last_trade(data.get("lastTrade"))
        if lt is not None:
            px, ts = lt
            vintage, stamp = ts.date().isoformat(), ts.replace(tzinfo=None).isoformat()
        else:
            ld = parse_last_trade_date(data.get("lastTrade"))
            if ld is None:
                return {**base, "reason": "nasdaq_as_of_unparsable"}
            px, d = ld
            vintage, stamp, timed = d.isoformat(), d.isoformat(), False     # 只有日期：时刻记空，不编
        if expected is None:
            # 交易日历不可用：判不了这份是不是此刻那一场 ⇒ 不用（兜底源不跟 CBOE 一样 fail-open：它本来就是第二选择）
            return {**base, "reason": "vintage_unverifiable", "vintage_date": vintage}
        if vintage != expected:
            return {**base, "reason": "stale_vintage", "vintage_date": vintage, "expected_date": expected,
                    "payload_last_trade_time": stamp}
        rows = ((data.get("table") or {}).get("rows")) or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            d = drill_symbol(row.get("drillDownURL"))
            if d is None:
                continue
            _root, ymd, strike = d
            for s, (exp, cp, k) in parsed.items():
                if exp != expiry or exp[2:].replace("-", "") != ymd or abs(k - strike) > 1e-6:
                    continue
                side = "p_" if cp == "P" else "c_"
                quotes[s] = {"bid": _num(row.get(side + "Bid")), "ask": _num(row.get(side + "Ask")),
                             "last": _num(row.get(side + "Last")), "oi": _num(row.get(side + "Openinterest")),
                             "volume": _num(row.get(side + "Volume"))}
    live = CB._raw_session_live(vintage, now)
    out = {**base, "available": True, "session_live": live, "vintage_date": vintage,
           "payload_last_trade_time": stamp, "quotes": quotes}
    if live and timed and px is not None and px > 0:      # 只有日期的页头判不了那个价是不是此刻的 ⇒ 不给现价
        out.update({"underlying_price": px, "underlying_price_source": "nasdaq_last_trade"})
    else:
        out["reason"] = "price_unavailable"
    return out
