"""Alpha Bot · 价格页日 K 线上的事件标记（v0.45.834）。纯函数。

要回答的问题：「这根大阳线 / 大阴线那天发生了什么？卖的 put 到期前有没有事？」——把几类**排了期的**事件按日期
标在日 K 线上，未来的列在图下。

事件与来源（本模块不取数，全部由 `alphabot/service.py` 读好了传进来）：
  · 财报 earnings：每日扫描里 ChronosBee 记的 Yahoo 财报日历（经 `earnings_calendar.from_swarm_entry` 读，
    全仓财报日唯一入口）；
  · 除息 exdiv：过去的取自日线自带的股息记录（`price_ohlc.dividends_from_history`，随 K 线一起取回来的，不另发请求）；
    还没到的（以及日线没取到时）取自同一份扫描里 ChronosBee 的催化剂表中「Ex-Dividend Date」那条——⚠️ 本机在 UTC 以西时
    那个日期**早一天**，读每份扫描记录时按它自己的扫描日加回（v0.45.883，见 `exdiv_shift` / `day_shift`）；
  · FOMC / CPI / 非农 / GDP 初值：仓库里抄自官方日程的硬编码表 `economic_calendar`（不推算）；
  · 月度期权到期 opex：每月第三个周五，那天休市就往前挪到上一个交易日（休市判据由 service 注入 `is_trading_day`）。

取自扫描记录的日期（财报；日线没带股息记录时的除息）只认「**事前最后一次写了日期的观测**仍写着这一天」（`confirmed`）：
Yahoo 日历早期给的是估计日，后来会挪；把历次观测里出现过的日期取并集，会把挪走了的旧估计也画上去。
所以一个日期 D 只有在「D 当天或之前、最近一份**写了日期**的扫描」里还写着 D，且那份扫描离 D 不超过
`RULES["confirm_window_days"]` 个日历日，才算这只票在 D 有这件事。空表不算「改了日期」：扫描在它记下的那天就把那一行当过期丢掉
（`days_until` < 0；NVDA 2026-09-09），限流的日子又整天是空表（JNJ 2026-08-14 起），空表若算数，这些真实除息日都会丢。

判不了 ≠ 没有：
  · 票不在每日扫描名单里（指数、临时查的票）⇒ 财报与接下来的除息「判不了」，不是「没有」（过去的除息日日线里有，照标）；
  · 扫描记录比 K 线短 ⇒ 记录开始之前的那段写明判不了（除息在日线盖住整段时不用写）；
  · 读不了的扫描文件照实计数（不当成空的一天）。
落在窗口里、但那天没有 K 线的事件（休市 / 日线缺那根）不能画，计数并列出，不悄悄丢掉。

只陈述日期，不做解读：财报时段（盘前 / 盘后）Yahoo 日历不给 ⇒ 反应可能在那根，也可能在下一根；宏观事件只写
是哪一类、哪一天。**只展示**：不进账本、不进评分、不进任何交易决定。

本模块不读写文件、不联网、不看时钟：今天、扫描观测、宏观日程、休市判据都由调用方传入。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

RULES = {
    # 财报 / 除息：事前最后一次「写了日期」的观测离事件日最多几个日历日（再远就当「事前没看到」，不画）。
    # 21 而不是更短：限流加漏扫会让一两周没有观测（JNJ 2026-08-24 除息：08-13 还写着、08-14 整天空表、之后到 08-24 没有扫描）
    "confirm_window_days": 21,
    # 图下「接下来」：最近一次观测离今天超过这么多日历日 ⇒ 当「记录过旧、判不了」
    "upcoming_stale_days": 10,
    # 图下「接下来」列多远（日历日）
    "lookahead_days": 45,
}

# 类别：键 → (页面上的名字, 图上的一个字母)。顺序 = 同一天多件事时的排列顺序
KINDS: Dict[str, Tuple[str, str]] = {
    "earnings": ("财报", "E"),
    "exdiv": ("除息", "D"),
    "fomc": ("FOMC 利率决议", "F"),
    "cpi": ("CPI", "C"),
    "nfp": ("非农", "N"),
    "gdp": ("GDP 初值", "G"),
    "opex": ("月度期权到期", "O"),
}
MACRO_KINDS = ("fomc", "cpi", "nfp", "gdp")

# 固定的「这个标记怎么读」（服务端给，页面照搬）
#: 扫描记的除息日为什么早一天、怎么加回：见 `exdiv_shift`
EXDIV_SHIFT_NOTE = "已加回一天：扫描按本机时区换算这个日期，早了一天"
#: 扫描日 `(起, 止)`：记的除息 / 派息日**本来就对**、而从记录里又推不出当时时区的两段（不加回）。
#: 2026-05-28 ~ 07-06 这台电脑在东八区（扫描写下的本机钟比文件的 UTC 修改时刻早 8 小时，与那段时间提交的时区一致）；
#: 2026-10-12 是次日重放写回的（10 只票 16 个日期都比前后两天的记录晚一天，有真值可对的 3 只全对）
EXDIV_AS_RECORDED = (("2026-05-28", "2026-07-06"), ("2026-10-12", "2026-10-12"))
#: 这天起的扫描记录才写了带时区的时刻、推得出当时的时区。更早的（上表那段除外）电脑都在美洲，逐日比对过，固定加一天——
#: 不按「本机此刻的时区」猜，免得电脑换到东八区后这些天又退回早一天
OFFSET_RECORDED_SINCE = "2026-09-04"

NOTES = {
    "earnings": "财报日取自扫描时记下的 Yahoo 财报日历，只画「事前最后一次记录仍写着这一天」的；"
                "Yahoo 不给盘前 / 盘后，所以股价的反应可能在这一根，也可能在下一根。",
    "exdiv": "已经过去的除息日取自日线自带的股息记录（Yahoo，按交易所日期）；还没到的取自扫描里的 Yahoo 日历"
             "（扫描按本机时区换算日期，本机在 UTC 以西就会早一天，这里已加回）。除息那天开盘价会按股息下调，这一根的跌幅里有一部分是股息。",
    "macro": "FOMC / CPI / 非农 / GDP 是官方事先排定的发布日（仓库里抄自美联储、BLS、BEA 的日程表）；"
             "CPI、非农、GDP 在开盘前 8:30 发布，FOMC 在下午 2:00 发布。",
    "opex": "月度期权到期 = 每月第三个周五（那天休市就提前到上一个交易日）；3、6、9、12 月这天也是股指期货与期权同时到期的季度到期日。",
}

REASONS = {
    "not_in_scan": "这只票不在每日扫描名单里，扫描没有它的财报 / 除息记录——判不了，不是没有",
    "no_scan_files": "没有找到每日扫描结果，财报 / 除息判不了",
    "demo": "演示模式不读扫描记录",
    "macro_failed": "宏观日程表读取失败",
}


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _iso(d: date) -> str:
    return d.isoformat()


# ─────────────────────────────────────────────── 扫描观测 → 每天每只票的日期表

def exdiv_shift(utcoffset: Optional[timedelta]) -> int:
    """在 UTC 偏移为 `utcoffset` 的机器上，扫描记的除息日 / 派息日要加回几天。

    Yahoo 给的是那一天的 **UTC 零点**（2026-12-24 实测 T：`exDividendDate` = 2027-01-11 00:00 UTC），yfinance 1.2.0
    （`scrapers/quote.py` 的 `datetime.fromtimestamp(...).date()`）按**本机时区**换成日期 ⇒ 本机在 UTC 以西就早一天
    （温哥华：T 被记成 2027-01-10，周日）。财报日也走同一段换算，但 Yahoo 给的是带钟点的时刻：本机在美洲时换完日期不变，不用加；
    在东八区，盘后公布的会记成次日（05-28 ~ 07-06 的记录里 8 只票如此；后来的扫描已写回对的日子，页面上没有因此画错的）。
    ⚠️ 只在展示时加回，**不改扫描的取数**：`days_until` 会进 Chronos 分（评分冻结期）。yfinance 哪天改对了，
    `tests/test_alphabot_price_events.py` 里直接跑它解析代码的那条会红，到时把这里拿掉。"""
    return 1 if utcoffset is not None and utcoffset < timedelta(0) else 0


def scan_utcoffset(results) -> Optional[timedelta]:
    """那次扫描时本机的 UTC 偏移，从记录自己推：OracleBee 在同一刻写下本机钟 `_snapshot_timestamp` 与带时区的
    `quote_set.fetched_at`，相减取多数（个别票事后补过、对不上）。推不出（2026-09-04 以前没有后一个字段，或那天期权链全没取到）
    ⇒ None。`results` = 那天的整份扫描结果。"""
    seen: Dict[int, int] = {}
    for entry in (results or {}).values():
        det = ((entry.get("agent_details") or {}).get("OracleBeeEcho") or {}) if isinstance(entry, dict) else {}
        det = det.get("details") if isinstance(det, dict) else None
        if not isinstance(det, dict):
            continue
        try:
            local = datetime.fromisoformat(str(det.get("_snapshot_timestamp")))
            aware = datetime.fromisoformat(str((det.get("quote_set") or {}).get("fetched_at")))
        except (ValueError, AttributeError):
            continue
        if local.tzinfo is not None or aware.tzinfo is None:
            continue
        diff = local - aware.astimezone(timezone.utc).replace(tzinfo=None)
        quarters = round(diff.total_seconds() / 900)
        if abs(quarters) <= 14 * 4:                       # 时区偏移最多 ±14 小时；再大就不是同一刻写的
            seen[quarters] = seen.get(quarters, 0) + 1
    return timedelta(minutes=15 * max(seen, key=lambda q: seen[q])) if seen else None


def day_shift(scan_day: str, results, now_offset: Optional[timedelta]) -> int:
    """**这一份**扫描记录的除息 / 派息日要加回几天。⚠️ 别拿「本机此刻的时区」套所有日子（v0.45.883 复查查出）：
    换过时区、事后重放过的日子会被加错。先从记录自己推；推不出时，登记过「本来就对」的不加，记录里还没有那个时刻的老日子固定加一天，
    其余按本机此刻的时区。
    ⚠️ 哪天扫描那边把日期取对了（冻结队列里登记着），从那天起的记录就不能再加、更早的照旧加：两处要同一次改。"""
    off = scan_utcoffset(results)
    if off is None:
        if any(a <= scan_day <= b for a, b in EXDIV_AS_RECORDED):
            return 0
        if scan_day < OFFSET_RECORDED_SINCE:
            return 1
        off = now_offset
    return exdiv_shift(off)


def shift_day(s: str, days: int) -> str:
    return _iso(_d(s) + timedelta(days=days)) if days else s


def exdiv_dates(entry) -> Optional[List[str]]:
    """一只票的蜂群结果 → ChronosBee 催化剂里的除息日（可能为空表）；蜂失败 / 没有这份明细 ⇒ None（这一天没观测）。
    **原样返回扫描记的日期**，加回在 `day_observations` 里按扫描日做。"""
    if not isinstance(entry, dict):
        return None
    agent = (entry.get("agent_details") or {}).get("ChronosBeeHorizon")
    if not isinstance(agent, dict) or agent.get("error"):
        return None
    det = agent.get("details")
    if not isinstance(det, dict) or not isinstance(det.get("catalysts"), list):
        return None
    out = set()
    for c in det["catalysts"]:
        if isinstance(c, dict) and c.get("type") == "dividend" and str(c.get("event") or "").strip().lower() == "ex-dividend date":
            s = str(c.get("date") or "")[:10]
            try:
                out.add(_iso(_d(s)))
            except ValueError:
                continue
    return sorted(out)


def day_observations(raw: Mapping, earnings_of: Callable[[object], Optional[Mapping]], exdiv_shift_days: int = 0) -> Dict[str, Dict]:
    """一天的扫描结果 → `{票: {"earnings": 日期表或 None, "exdiv": 日期表或 None, "exdiv_shifted": 有没有加回}}`。
    None = 这一天这只票没有有效观测。`earnings_of` = `earnings_calendar.from_swarm_entry`（由 service 注入）。
    `exdiv_shift_days` = 这一份记录的除息日要加回几天（`day_shift`）：在这里就换成真日期，后面比对用的都是同一种口径。"""
    n = int(exdiv_shift_days)
    out: Dict[str, Dict] = {}
    for t, entry in (raw or {}).items():
        if not isinstance(t, str) or not isinstance(entry, dict):
            continue
        obs, div = earnings_of(entry), exdiv_dates(entry)
        out[t] = {"earnings": list(obs.get("dates") or []) if isinstance(obs, Mapping) else None,
                  "exdiv": None if div is None else [shift_day(x, n) for x in div], "exdiv_shifted": bool(n)}
    return out


def series_for(days: Sequence[Tuple[str, Mapping]], ticker: str, kind: str) -> List[Tuple[str, Optional[List[str]]]]:
    """`[(扫描日, day_observations 的结果)]` → 这只票这一类的 `[(扫描日, 日期表或 None)]`（票当天不在 ⇒ None）。"""
    return [(day, (obs.get(ticker) or {}).get(kind)) for day, obs in days]


def confirmed(series: Sequence[Tuple[str, Optional[List[str]]]], start: str, end: str,
              window_days: int = RULES["confirm_window_days"]) -> List[Dict]:
    """`[start, end]` 内「事前最后一次写了日期的观测仍写着这一天」的事件日 → `[{date, observed_on, listed}]`。

    `listed` = 那次观测里一共写了几个日期（Yahoo 偶尔给一个区间的两端，>1 时页面写明）。
    没有观测（None）与空表都跳过：前者是那天没记录，后者是扫描把当天的当过期丢了、或那天整天没取到日历，都不是「日期改了」。"""
    obs = sorted((d, v) for d, v in series if v)
    cands = sorted({x for _, v in obs for x in v if start <= x <= end})
    out = []
    for e in cands:
        prior = [(d, v) for d, v in obs if d <= e]
        if not prior:
            continue
        d, v = prior[-1]
        if e in v and (_d(e) - _d(d)).days <= int(window_days):
            out.append({"date": e, "observed_on": d, "listed": len(v)})
    return out


def latest_upcoming(series: Sequence[Tuple[str, Optional[List[str]]]], today: str,
                    window_days: int = RULES["upcoming_stale_days"],
                    confirm_days: int = RULES["confirm_window_days"]) -> Tuple[Optional[str], List[str]]:
    """最近一次观测里 ≥ today 的日期 → `(观测日, 日期表)`；最近一次观测离今天超过 `window_days` ⇒ `(观测日, [])`
    且由调用方写「记录过旧」。一次观测都没有 ⇒ `(None, [])`。

    最近一次是**空表**时与 `confirmed` 同一口径（空表不算改期，成因见模块说明）：退回最近一次
    写了日期的观测，只收离那次观测 ≤ `confirm_days` 天的日期（到那天 `confirmed` 也会画上它）。v0.45.834 二次检查：
    原先空表直接当「接下来没有」，JNJ 除息前十来天「接下来」一栏一直是空的（实测扫描记录里 68 次）。"""
    obs = [(d, v) for d, v in series if v is not None and d <= today]
    if not obs:
        return None, []
    d, v = max(obs)
    if (_d(today) - _d(d)).days > int(window_days):
        return d, []
    if v:
        return d, sorted(x for x in v if x >= today)
    filled = [(d0, v0) for d0, v0 in obs if v0]
    if filled:
        d0, v0 = max(filled)
        keep = sorted(x for x in v0 if x >= today and (_d(x) - _d(d0)).days <= int(confirm_days))
        if keep:
            return d0, keep
    return d, []


# ─────────────────────────────────────────────── 月度期权到期

def third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def monthly_expiries(start: str, end: str, is_open: Callable[[date], bool]) -> List[Dict]:
    """`[start, end]` 内的月度期权到期日。第三个周五休市 ⇒ 往前挪到上一个交易日（`shifted_from` 记原日期）。"""
    s, e = _d(start), _d(end)
    y, m = s.year, s.month
    out = []
    while (y, m) <= (e.year, e.month):
        f = third_friday(y, m)
        d = f
        for _ in range(7):
            if is_open(d):
                break
            d -= timedelta(days=1)
        if s <= d <= e:
            out.append({"date": _iso(d), "quarterly": m in (3, 6, 9, 12),
                        **({"shifted_from": _iso(f)} if d != f else {})})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


# ─────────────────────────────────────────────── 拼装

def _item(kind: str, date_s: str, detail: str) -> Dict:
    name, letter = KINDS[kind]
    return {"kind": kind, "date": date_s, "name": name, "letter": letter, "detail": detail}


def _earn_detail(c: Mapping) -> str:
    s = f"扫描 {c['observed_on']} 记的 Yahoo 财报日"
    return s + ("（那次记录写的是一个区间的两端，这是其中一端）" if c.get("listed", 1) > 1 else "")


def _div_detail(c: Mapping, shifted: bool) -> str:
    return f"扫描 {c['observed_on']} 记的 Yahoo 除息日" + (f"（{EXDIV_SHIFT_NOTE}）" if shifted else "")


def _opex_detail(x: Mapping) -> str:
    s = "季度到期日（股指期货与期权同日到期）" if x.get("quarterly") else "每月第三个周五"
    return s + (f"；{x['shifted_from']} 休市，提前到这一天" if x.get("shifted_from") else "")


def build(*, bar_dates: Sequence[str], today: str, scan_days: Optional[Sequence[Tuple[str, Mapping]]],
          ticker: str, macro: Optional[Iterable[Mapping]], is_open: Callable[[date], bool],
          scan_reason: Optional[str] = None, unreadable: Optional[Mapping[str, str]] = None,
          macro_reason: Optional[str] = None, macro_health: Optional[Mapping] = None,
          dividends: Optional[Mapping] = None) -> Dict:
    """拼出页面要的整块。

    bar_dates：K 线上的交易日（升序 ISO）；scan_days：`[(扫描日, day_observations 结果)]` 升序（除息日已按各自的扫描日加回），
    None ⇒ 判不了（原因 `scan_reason`）；
    dividends：日线自带的股息记录（`price_ohlc.dividends_from_history`），None ⇒ 没取到，过去的除息日退回扫描记录；
    macro：`economic_calendar.get_upcoming_events` 的行（`{type, date, event}`），None ⇒ 判不了（原因 `macro_reason`）。"""
    bars = sorted(set(bar_dates))
    if not bars:
        return {"available": False, "reason": "no_bars"}
    first, last = bars[0], bars[-1]
    horizon = _iso(_d(today) + timedelta(days=int(RULES["lookahead_days"])))
    end = max(last, horizon)
    items: List[Dict] = []
    notes: Dict[str, str] = {"opex": NOTES["opex"]}
    status: Dict[str, Dict] = {}

    # 财报 / 除息
    in_scan = False
    if scan_days is None:
        reason = scan_reason or "no_scan_files"
        for k in ("earnings", "exdiv"):
            status[k] = {"ok": False, "reason": reason, "reason_zh": REASONS.get(reason, reason)}
    else:
        in_scan = any(ticker in obs for _, obs in scan_days)
        if not in_scan:
            for k in ("earnings", "exdiv"):
                status[k] = {"ok": False, "reason": "not_in_scan", "reason_zh": REASONS["not_in_scan"]}
        else:
            for k in ("earnings", "exdiv"):
                ser = series_for(scan_days, ticker, k)
                # 哪几天的除息日加回过（财报日不加，见 `exdiv_shift`）：只影响说明文字
                moved = {d for d, obs in scan_days if (obs.get(ticker) or {}).get("exdiv_shifted")} if k == "exdiv" else set()
                seen = [d for d, v in ser if v is not None]
                past = confirmed(ser, first, today)
                obs_day, nxt = latest_upcoming(ser, today)
                got = [_item(k, c["date"], _div_detail(c, c["observed_on"] in moved) if k == "exdiv" else _earn_detail(c)) for c in past]
                # 今天之后：只用最近一次观测（还没发生，没有「事前最后一次」可言）
                got += [_item(k, x, f"扫描 {obs_day} 记的 Yahoo 日历（{EXDIV_SHIFT_NOTE + '；' if obs_day in moved else ''}还没到，日期可能再变）")
                        for x in nxt if x > today and x <= end]
                if k == "exdiv":
                    # 日线管到哪天，就以日线为准；扫描记的只补它之后的
                    got = [it for it in got if not dividends or it["date"] > dividends["to"]]
                    for it in got:
                        if not is_open(_d(it["date"])):
                            it["detail"] += "；那天休市，日期存疑"
                items += got
                st = {"ok": True, "observed_from": seen[0] if seen else None, "latest_observation": obs_day}
                if seen and seen[0] > first and not (k == "exdiv" and dividends and dividends["from"] <= first):
                    st["gap_note"] = f"扫描记录从 {seen[0]} 开始，之前的{KINDS[k][0]}日判不了"
                if obs_day and not nxt and (_d(today) - _d(obs_day)).days > int(RULES["upcoming_stale_days"]):
                    st["stale_note"] = f"这只票最近一次有效记录是 {obs_day}，离今天太久，接下来的{KINDS[k][0]}日判不了"
                status[k] = st
            notes["earnings"], notes["exdiv"] = NOTES["earnings"], NOTES["exdiv"]
    if dividends:
        items += [_item("exdiv", d, f"日线自带的股息记录：每股 {v:g} 美元") for d, v in sorted(dividends["rows"].items())
                  if first <= d <= end]
        notes["exdiv"] = NOTES["exdiv"]
        if not status["exdiv"]["ok"]:           # 扫描里没有这只票，但日线有：过去的照画，接下来的照实说判不了
            why = status["exdiv"]["reason_zh"]
            status["exdiv"] = {"ok": True, "source": "daily_bars",
                               "horizon_note": f"过去的除息日取自日线（到 {dividends['to']}），之后的判不了（{why}）"}

    # 宏观
    if macro is None:
        r = macro_reason or "macro_failed"
        status["macro"] = {"ok": False, "reason": r, "reason_zh": REASONS.get(r, r)}
    else:
        for ev in macro:
            k, ds = ev.get("type"), str(ev.get("date") or "")
            if k in MACRO_KINDS and first <= ds <= end:
                items.append(_item(k, ds, "官方日程表上的发布日"))
        status["macro"] = {"ok": True}
        if macro_health and macro_health.get("status") not in (None, "ok"):
            # `last_date` 是最短那张表的表尾，未必是 binding 表的：要报 binding 表自己的（同 economic_calendar 的节流键）
            bt = macro_health.get("binding_table")
            own = ((macro_health.get("per_table") or {}).get(bt) or {}).get("last_date") or macro_health.get("last_date")
            status["macro"]["horizon_note"] = f"宏观日程表需要续抄（{bt} 表只到 {own}），更远的发布日没有"
        notes["macro"] = NOTES["macro"]

    # 月度到期
    items += [_item("opex", x["date"], _opex_detail(x)) for x in monthly_expiries(first, end, is_open)]

    order = list(KINDS)
    items.sort(key=lambda it: (it["date"], order.index(it["kind"])))
    bar_set = set(bars)
    on_chart: Dict[str, List[Dict]] = {}
    unplaced, upcoming = [], []
    for it in items:
        if it["date"] in bar_set:
            on_chart.setdefault(it["date"], []).append(it)
        elif it["date"] > last:
            if it["date"] <= horizon:
                upcoming.append(it)
        elif it["date"] >= first:
            unplaced.append(it)       # 窗口内、但那天没有 K 线
    return {"available": True, "ticker": ticker, "today": today, "first_bar": first, "last_bar": last,
            "horizon": horizon, "on_chart": [{"date": d, "items": v} for d, v in sorted(on_chart.items())],
            "upcoming": upcoming, "unplaced": unplaced, "status": status, "notes": notes,
            "unreadable": dict(unreadable or {}),
            "kinds": {k: {"name": n, "letter": l} for k, (n, l) in KINDS.items()},
            "rules": dict(RULES)}
