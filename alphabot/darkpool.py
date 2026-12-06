"""「暗池」页（v0.45.857）：个股的场外成交 / 真暗池（ATS）成交 / 卖空成交量，全部来自 FINRA 公开接口。用户 2026-12-04 要的：
顶栏单独一页，四项都要——每日场外成交占比、每日卖空成交比例、每周真暗池占比、成交最多的几家暗池。

两份数据，口径不一样，页面上分开写、不混称（2026-12-04 实测对账，见 `tests/test_alphabot_darkpool.py` 头注）：

· **每日（Reg SHO 日数据）** `regShoDaily`：每个交易日当晚就有，三个 TRF（NQTRF 纳斯达克 / NYTRF 纽交所 / NCTRF 芝加哥）各一行，
  相加 = FINRA 官网日文件 `CNMSshvol<日期>.txt` 的那一行（AAPL 12-04 两边都是 9,920,359.05）。**它不是全部场外量**：
  AAPL 11-09 那周日数据五天合计 6,050 万股，而周数据「暗池 + 其他场外」= 8,439 万股，日数据只覆盖约七成。所以页面写
  「场外成交（Reg SHO 口径）」，并按这只票自己最近一周现算「日数据覆盖周数据场外量的 X%」（`coverage`），不写成「暗池占比」。
  卖空成交比例 = 卖空成交量 ÷ 同一份 Reg SHO 量（不是 ÷ 全市场成交量）；它**不是空头仓位**——做市商接买单时多是先卖空，
  所以几乎所有股票都在 30%~60%，别读成「很多人在做空」。
· **每周（OTC Transparency）** `weeklySummary`：`ATS_W_SMBL` = 真暗池（另类交易系统）、`OTC_W_SMBL` = 其他场外（批发商内部化等），
  两者不重叠、可以相加（AAPL 11-09 那周 15.6% + 30.1% = 45.7%，与常见的「苹果约 45% 在场外」一致）。**晚 3~5 周**才公布
  （T1 大票约 3 周、T2 约 5 周），页面写数据里的周起始日与 `initialPublishedDate`，不写死「晚几周」。`ATS_W_SMBL_FIRM` 是逐家暗池，
  各家相加必须等于 `ATS_W_SMBL` 的合计（实测分毫不差），对不上整张表不给。

代码写法三处不一样：周数据 `BRK.B`、日数据 `BRK/B`、Yahoo `BRK-B`（实测）。本模块一律用 `BRK.B` 当规范写法。

分母（全市场成交量）是 Yahoo 日线成交量（`yf_daily` 来源 `alphabot_darkpool_volume`）：按日期内连接；占比不在 (0, 1] 的那天
不画、写原因；窗口里有拆股的、拆股前那几天不画（Yahoo 成交量按拆股调整过，FINRA 是原始股数）；一天缺了 NQTRF 那行（约九成的量
在它那里）记「不全」不画——否则图上会出现一个假的断崖。

只展示：不进评分、不进账本、不写盘（每只票一次就能按日期范围取到，内存缓存就够）。演示模式不取。
"""
from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from alphabot import beta_long as BL   # 限流判据（_rate_limited / _retry_after）与期指页、板块页同一份

API_BASE = "https://api.finra.org/data/group/otcMarket/name/"
DAILY_DATASET = "regShoDaily"
WEEKLY_DATASET = "weeklySummary"
ATS, OTC, ATS_FIRM = "ATS_W_SMBL", "OTC_W_SMBL", "ATS_W_SMBL_FIRM"
MAIN_FACILITY = "NQTRF"          # 大票约九成的 Reg SHO 量在纳斯达克 TRF；缺了它那天的数就是残的

RULES = {
    "daily_days": 60,             # 图上画最近多少个交易日
    "daily_lookback_days": 100,   # 日数据按日历日往回取多少天（够 60 个交易日 + 节假日）
    "weekly_lookback_days": 182,  # 周数据往回取多少天（约 26 周）
    "avg_days": 20,               # 「近 20 日均值」
    "venues_top": 10,             # 逐家暗池表列几家
    "page_limit": 5000,           # FINRA 单次上限（record-max-limit 实测 5000）
    "http_timeout_sec": 30,
    "daily_ttl_sec": 1800,        # 日数据当晚才出、出了不变；半小时再问一次足够
    "weekly_ttl_sec": 6 * 3600,   # 周数据一周才更一次
    "volume_ttl_sec": 1800,
    "fail_ttl_sec": 300,          # 失败后这段时间不再去撞（「刷新」也不破）
    "venues_tol_shares": 1.0,     # 逐家相加 vs 合计的容差（股）
}

REASONS = {
    "demo": "演示模式不取 FINRA 数据",
    "rate_limited": "被限流了，冷却后再试",
    "fetch_error": "取数失败",
    "http_error": "FINRA 返回错误",
    "truncated": "返回行数超过单次上限，数据不全",
    "empty": "FINRA 没有这只票的数据（代码不对，或不在 FINRA 的统计范围）",
    "no_fetcher": "没有可用的取数函数",
    "no_volume": "取不到 Yahoo 成交量，算不了占比",
    "incomplete_facilities": "这天缺了纳斯达克 TRF 那一行，数不全",
    "bad_row": "这天的数不合理（负数 / 非数 / 卖空量大于总量）",
    "no_cons_volume": "这天 Yahoo 没有成交量",
    "share_out_of_range": "算出来的占比不在 0~100% 之间，口径对不上",
    "split_in_window": "这段时间里拆过股：Yahoo 成交量按拆股调过、FINRA 是原始股数，拆股前的不能比",
    "week_incomplete": "这周 Yahoo 成交量缺了交易日，周合计不全",
    "week_partial": "这周只有暗池或只有其他场外一项",
    "exchange_negative": "暗池 + 其他场外超过了全市场成交量，口径对不上",
    "venues_mismatch": "逐家暗池相加与暗池合计对不上，整张表不给",
    "venues_empty": "FINRA 这一周没有给这只票的逐家暗池明细",
}

DISCLAIMER = ("数据来自 FINRA 公开接口：每日数是 Reg SHO 口径的场外成交（不是全部场外，更不全是暗池），每周数分真暗池（ATS）与其他场外、"
              "晚 3~5 周公布。卖空成交比例不是空头仓位。只展示，不进评分，不构成投资建议。")

CAVEATS = (
    "「场外」≠「暗池」：场外成交大多是批发商（如 Citadel Securities、Virtu）内部撮合散户单，真暗池（ATS）只是其中一部分。",
    "每日的场外数是 Reg SHO 口径，比周数据的全部场外量少一截（页面按这只票最近一周现算覆盖了多少），看趋势，别拿绝对值。",
    "卖空成交比例高不代表看空：做市商接买单时多是先卖空再回补，所以几乎所有股票都在 30%~60%。",
    "每周数据晚 3~5 周才公布；没有成交方身份、也没有买卖方向，看不出「暗池里在买还是在卖」。",
    "每周数据含盘前盘后的场外成交；分母（Yahoo 日线成交量）含不含盘前盘后没核实——若不含，每周的占比会略偏高（待验证）。",
)

_SYM_OK = re.compile(r"^[A-Z]{1,6}(\.[A-Z]{1,2})?$")


# ─────────────────────────────────────────── 代码写法
def norm_symbol(raw) -> Optional[str]:
    """规范写法 `BRK.B`；`brk-b` / `BRK/B` / ` nvda ` 都认。不合法 ⇒ None。"""
    s = str(raw or "").strip().upper().replace("-", ".").replace("/", ".")
    return s if _SYM_OK.match(s) else None


def daily_symbol(sym: str) -> str:
    return sym.replace(".", "/")


def yahoo_symbol(sym: str) -> str:
    return sym.replace(".", "-")


# ─────────────────────────────────────────── 取数（永不抛）
def _post(dataset: str, body: dict, timeout: float) -> Tuple[list, dict]:
    """POST 到 FINRA 公开接口；204 = 没数据（空表）。代理沿用本进程环境（与 futures._http_get 同）。HTTP 错误原样抛。"""
    req = urllib.request.Request(API_BASE + dataset, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - 固定的公开 https 地址
        raw = r.read()
        headers = {k.lower(): v for k, v in r.headers.items()}
    if not raw.strip():
        return [], headers
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("FINRA 返回的不是列表")
    return data, headers


def _query(dataset: str, body: dict, post: Optional[Callable] = None) -> Tuple[Optional[list], dict]:
    """`(行 | None, {reason, ...})`。截断（record-total > 返回行数）⇒ None + `truncated`，不拿半份当全份。"""
    post = post or _post
    try:
        rows, headers = post(dataset, body, RULES["http_timeout_sec"])
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            return None, {"reason": "rate_limited", "detail": "http_429"}
        return None, {"reason": "http_error", "detail": f"http_{exc.code}"}
    except Exception as exc:  # noqa: BLE001 - 取不到只是这页没数，页面照实写
        return None, {"reason": "fetch_error", "detail": type(exc).__name__}
    try:
        total = int((headers or {}).get("record-total"))
    except (TypeError, ValueError):
        total = None
    if total is not None and total > len(rows):
        return None, {"reason": "truncated", "detail": f"{len(rows)}/{total}"}
    return rows, {"reason": None}


def _range(field: str, start: str, end: str) -> list:
    return [{"fieldName": field, "startDate": start, "endDate": end}]


def _eq(field: str, value: str) -> dict:
    return {"compareType": "EQUAL", "fieldName": field, "fieldValue": value}


def fetch_daily(sym: str, start: str, end: str, post: Optional[Callable] = None) -> Tuple[Optional[list], dict]:
    return _query(DAILY_DATASET, {"limit": RULES["page_limit"],
                                  "compareFilters": [_eq("securitiesInformationProcessorSymbolIdentifier", daily_symbol(sym))],
                                  "dateRangeFilters": _range("tradeReportDate", start, end)}, post)


def fetch_weekly(sym: str, start: str, end: str, post: Optional[Callable] = None) -> Tuple[Optional[dict], dict]:
    """`({"ats": 行, "otc": 行} | None, meta)`：两类各一个请求，任一失败整份算失败（只有一半没法算占比）。"""
    out = {}
    for key, typ in (("ats", ATS), ("otc", OTC)):
        rows, meta = _query(WEEKLY_DATASET, {"limit": RULES["page_limit"],
                                             "compareFilters": [_eq("issueSymbolIdentifier", sym), _eq("summaryTypeCode", typ)],
                                             "dateRangeFilters": _range("weekStartDate", start, end)}, post)
        if rows is None:
            return None, meta
        out[key] = rows
    return out, {"reason": None}


def fetch_venues(sym: str, week: str, post: Optional[Callable] = None) -> Tuple[Optional[list], dict]:
    return _query(WEEKLY_DATASET, {"limit": RULES["page_limit"],
                                   "compareFilters": [_eq("issueSymbolIdentifier", sym), _eq("summaryTypeCode", ATS_FIRM),
                                                      _eq("weekStartDate", week)]}, post)


def fetch_volume(sym: str, *, yf_module=None) -> Tuple[Optional[dict], dict]:
    """Yahoo 日线成交量：`({"volume": {日期: 股数}, "splits": [日期...]}, meta)`。永不抛；限流按闸门冷却剩余。"""
    ensure: Callable[[], None] = lambda: None  # noqa: E731
    try:
        if yf_module is None:
            import yfinance as yf_module  # noqa: PLC0415
            try:
                from yf_gate import ensure  # noqa: PLC0415
            except Exception:  # noqa: BLE001 - 闸门不可得不阻断（与 futures / sector_map 同）
                pass
        hist = _fetch_history(yf_module, yahoo_symbol(sym), ensure)
    except Exception as exc:  # noqa: BLE001
        if BL._rate_limited(exc):
            return None, {"reason": "rate_limited", "retry_after_sec": BL._retry_after()}
        return None, {"reason": "fetch_error", "detail": type(exc).__name__}
    out = volume_from_history(hist)
    if not out["volume"]:
        return None, {"reason": "no_volume"}
    return out, {"reason": None}


def _fetch_history(yf_module, symbol: str, ensure: Callable[[], None]):
    import yf_daily  # noqa: PLC0415
    ensure()
    # source 必须是字面量（守卫按字面量核对注册表）。末根：盘中那根成交量没收完，但 FINRA 当天的数收盘后才出，
    # 内连接时那天只有在 FINRA 也有数（= 已收盘）时才用得上，所以不按日历丢
    hist, _ = yf_daily.history(yf_module.Ticker(symbol), source="alphabot_darkpool_volume", interval="1d",
                               auto_adjust=False, period="1y")
    return hist


def volume_from_history(hist) -> dict:
    """DataFrame → `{"volume": {YYYY-MM-DD: 股数}, "splits": [YYYY-MM-DD...]}`。成交量 ≤ 0 / 非数的那天不收。"""
    vol, splits = {}, []
    if hist is None or getattr(hist, "empty", True):
        return {"volume": vol, "splits": splits}
    cols = set(getattr(hist, "columns", []))
    for idx, row in hist.iterrows():
        d = idx.date().isoformat() if hasattr(idx, "date") else str(idx)[:10]
        v = _num(row.get("Volume")) if "Volume" in cols else None
        if v is not None and v > 0:
            vol[d] = v
        s = _num(row.get("Stock Splits")) if "Stock Splits" in cols else None
        if s is not None and s > 0 and s != 1:
            splits.append(d)
    return {"volume": vol, "splits": sorted(splits)}


# ─────────────────────────────────────────── 解析（纯）
def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def parse_daily(rows: Sequence[dict]) -> List[dict]:
    """按日期合并三个 TRF。每天：`{date, total, short, exempt, facilities, ok, reason}`。
    `ok=False` 的那天（缺 NQTRF / 有坏数）照样列出，只是不参与占比与均值——缺失要看得见。"""
    by: Dict[str, dict] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        d = str(r.get("tradeReportDate") or "")[:10]
        try:
            date.fromisoformat(d)
        except ValueError:
            continue
        day = by.setdefault(d, {"date": d, "total": 0.0, "short": 0.0, "exempt": 0.0, "facilities": [], "bad": False})
        t, s, e = _num(r.get("totalParQuantity")), _num(r.get("shortParQuantity")), _num(r.get("shortExemptParQuantity"))
        if t is None or s is None or t < 0 or s < 0 or (e is not None and e < 0):
            day["bad"] = True
            continue
        day["total"] += t
        day["short"] += s
        day["exempt"] += e or 0.0
        fac = str(r.get("reportingFacilityCode") or "?")
        if fac not in day["facilities"]:
            day["facilities"].append(fac)
    out = []
    for d in sorted(by):
        day = by.pop(d)
        bad = day.pop("bad")
        day["facilities"].sort()
        if bad or day["short"] > day["total"] * 1.000001 or day["total"] <= 0:
            day.update(ok=False, reason="bad_row")
        elif MAIN_FACILITY not in day["facilities"]:
            day.update(ok=False, reason="incomplete_facilities")
        else:
            day.update(ok=True, reason=None)
        out.append(day)
    return out


def parse_weekly(raw: dict) -> List[dict]:
    """`{"ats": 行, "otc": 行}` → 按周起始日升序：`{week, ats, ats_trades, otc, otc_trades, tier, published}`。
    同一周同一类出现多行（不同 tier）就相加。"""
    by: Dict[str, dict] = {}
    for key in ("ats", "otc"):
        for r in (raw or {}).get(key) or []:
            if not isinstance(r, dict):
                continue
            w = str(r.get("weekStartDate") or "")[:10]
            q = _num(r.get("totalWeeklyShareQuantity"))
            n = _num(r.get("totalWeeklyTradeCount"))
            if not w or q is None or q < 0:
                continue
            row = by.setdefault(w, {"week": w, "ats": None, "ats_trades": None, "otc": None, "otc_trades": None,
                                    "tier": None, "published": None})
            row[key] = (row[key] or 0.0) + q
            row[f"{key}_trades"] = (row[f"{key}_trades"] or 0.0) + (n or 0.0)
            row["tier"] = row["tier"] or r.get("tierIdentifier")
            pub = str(r.get("initialPublishedDate") or "")[:10] or None
            if pub and (row["published"] is None or pub > row["published"]):
                row["published"] = pub
    return [by[w] for w in sorted(by)]


def parse_venues(rows: Sequence[dict], ats_total: Optional[float], top: Optional[int] = None) -> Tuple[Optional[dict], Optional[str]]:
    """逐家暗池。各家相加必须等于这一周的暗池合计（`venues_tol_shares` 以内），对不上 ⇒ `(None, "venues_mismatch")`。"""
    top = RULES["venues_top"] if top is None else top
    items = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        q = _num(r.get("totalWeeklyShareQuantity"))
        if q is None or q < 0:
            return None, "venues_mismatch"
        items.append({"mpid": r.get("MPID"), "name": _venue_name(r.get("marketParticipantName"), r.get("MPID")),
                      "shares": q, "trades": _num(r.get("totalWeeklyTradeCount"))})
    if not items:
        return None, "empty"
    total = sum(i["shares"] for i in items)
    if ats_total is None or abs(total - ats_total) > RULES["venues_tol_shares"]:
        return None, "venues_mismatch"
    items.sort(key=lambda i: -i["shares"])
    for i in items:
        i["pct"] = i["shares"] / total * 100 if total > 0 else None
        i["avg_size"] = i["shares"] / i["trades"] if i["trades"] else None
    return {"count": len(items), "total": total, "top": items[:top],
            "rest_shares": sum(i["shares"] for i in items[top:])}, None


def _venue_name(name, mpid) -> str:
    """FINRA 的名字前面重复了一遍 MPID（`UBSA UBS ATS`），去掉。"""
    s = str(name or "").strip()
    m = str(mpid or "").strip()
    if m and s.upper().startswith(m.upper() + " "):
        s = s[len(m) + 1:].strip()
    return s or m or "?"


# ─────────────────────────────────────────── 拼分母 / 算占比（纯）
def join_daily(days: List[dict], vol: Optional[dict]) -> List[dict]:
    """每天补 `cons`（Yahoo 成交量）、`offex_pct`（Reg SHO 场外量 ÷ 全市场）、`short_pct`（卖空 ÷ Reg SHO 量）。
    不能算的写 `pct_reason`；卖空比例只要这天的 FINRA 数本身没问题就能算（不依赖 Yahoo）。"""
    volume = (vol or {}).get("volume") or {}
    last_split = max((vol or {}).get("splits") or [], default=None)
    out = []
    for d in days:
        row = dict(d, cons=volume.get(d["date"]), offex_pct=None, short_pct=None, pct_reason=None)
        if not d["ok"]:
            row["pct_reason"] = d["reason"]
            out.append(row)
            continue
        row["short_pct"] = d["short"] / d["total"] * 100
        if vol is None:
            row["pct_reason"] = "no_volume"
        elif last_split and d["date"] < last_split:
            row["pct_reason"] = "split_in_window"
        elif not row["cons"]:
            row["pct_reason"] = "no_cons_volume"
        else:
            share = d["total"] / row["cons"]
            if 0 < share <= 1:
                row["offex_pct"] = share * 100
            else:
                row["pct_reason"] = "share_out_of_range"
        out.append(row)
    return out


def week_days(week: str) -> List[str]:
    d0 = date.fromisoformat(week)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(5)]


def join_weekly(weeks: List[dict], vol: Optional[dict], is_trading: Callable[[str], bool]) -> List[dict]:
    """每周补 `cons`（这周各交易日 Yahoo 成交量之和，缺一天就不算）、`ats_pct` / `otc_pct` / `exch_pct`（剩下的 = 交易所）。
    暗池 + 其他场外超过全市场 ⇒ 不给（不把交易所那份截成 0）。"""
    volume = (vol or {}).get("volume") or {}
    last_split = max((vol or {}).get("splits") or [], default=None)
    out = []
    for w in weeks:
        row = dict(w, cons=None, ats_pct=None, otc_pct=None, exch_pct=None, pct_reason=None)
        tdays = [d for d in week_days(w["week"]) if is_trading(d)]
        if w["ats"] is None or w["otc"] is None:
            row["pct_reason"] = "week_partial"
        elif vol is None:
            row["pct_reason"] = "no_volume"
        elif last_split and w["week"] < last_split:
            row["pct_reason"] = "split_in_window"
        elif not tdays or any(d not in volume for d in tdays):
            row["pct_reason"] = "week_incomplete"
        else:
            cons = sum(volume[d] for d in tdays)
            row["cons"] = cons
            off = w["ats"] + w["otc"]
            if off > cons:
                row["pct_reason"] = "exchange_negative"
            else:
                row.update(ats_pct=w["ats"] / cons * 100, otc_pct=w["otc"] / cons * 100,
                           exch_pct=(cons - off) / cons * 100)
        out.append(row)
    return out


def coverage(days: List[dict], week: Optional[dict], is_trading: Callable[[str], bool]) -> Optional[dict]:
    """这只票最近一周：日数据（Reg SHO）五天合计 ÷ 周数据「暗池 + 其他场外」。那周有一天日数据不全 ⇒ None。"""
    if not week or week.get("ats") is None or week.get("otc") is None:
        return None
    off = week["ats"] + week["otc"]
    tdays = [d for d in week_days(week["week"]) if is_trading(d)]
    by = {d["date"]: d for d in days}
    if off <= 0 or not tdays or any(d not in by or not by[d]["ok"] for d in tdays):
        return None
    s = sum(by[d]["total"] for d in tdays)
    return {"week": week["week"], "daily_sum": s, "weekly_offex": off, "pct": s / off * 100}


def avg(rows: Sequence[dict], key: str, n: int) -> Tuple[Optional[float], int]:
    """最近 `n` **行**（= 交易日）里有数的那些的均值，连同用了几天：`(均值 | None, 天数)`。
    先截行再挑有数的——反过来（取最近 n 个有数的）缺几天时窗口会悄悄往前伸，「近 20 日」就不是近 20 日了。"""
    vals = [r[key] for r in list(rows)[-n:] if r.get(key) is not None]
    return (sum(vals) / len(vals) if vals else None), len(vals)


def public_rules() -> dict:
    return dict(RULES)


def utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")
