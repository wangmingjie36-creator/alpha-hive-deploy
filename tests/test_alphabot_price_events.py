"""Alpha Bot 价格页日 K 线事件标记（v0.45.834）的守卫。全部离线：扫描结果写进 tmp 目录，日线 / 今天注入。

每组回答一句「谁会红」：
  · 财报 / 除息只认「事前最后一次写了日期的观测」：挪走了的旧估计不画；空表（扫描当过期丢掉 / 那天没取到）不算改期；
    离事件太远的观测不算（`TestConfirmed`）；
  · 除息日不早一天：过去的以日线自带的股息记录为准，还没到的把扫描少记的那一天加回；财报日不加（`TestExdivDay`）；
  · 月度到期：第三个周五、休市往前挪（2026-06-19 六月节是真例子）、季度月标出（`TestMonthlyExpiry`）；
  · 判不了 ≠ 没有：不在扫描名单的票、没有扫描文件、读不了的文件、记录比 K 线短、宏观表坏了（`TestUnknownIsNotNone`）；
  · 不悄悄丢：窗口内没有 K 线那天的事件计数列出；今天之后的只进「接下来」（`TestPlacement`）；
  · 接口：与 /api/bars 分开、失败计 stats、不影响 K 线（`TestService`）；
  · 纯度与接线：模块不读写文件 / 不联网 / 不看时钟；页面、帮助页、charts.js 的标记（`TestPurityAndWiring`）。
"""
from __future__ import annotations

import ast
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

import earnings_calendar as EC
import is_trading_day as ITD
from alphabot import price_events as PE
from alphabot.service import AlphaBotService

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "alphabot" / "static"
TODAY = "2026-09-30"


def _open(d: date) -> bool:
    return ITD.is_trading_day(d)[0]


def _trading_days(start: str, end: str):
    d, out = date.fromisoformat(start), []
    while d <= date.fromisoformat(end):
        if _open(d):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _entry(earn=None, exdiv=None, chronos_error=False):
    """一只票的蜂群结果。earn=None ⇒ 没有财报观测；exdiv=None ⇒ 没有催化剂表。"""
    det = {}
    if earn is not None:
        det[EC.FIELD] = {"schema": EC.SCHEMA, "available": True, "dates": list(earn), "fetched_at": "x"}
    if exdiv is not None:
        det["catalysts"] = [{"event": "Ex-Dividend Date", "date": d, "type": "dividend"} for d in exdiv] + \
                           [{"event": "Dividend Date", "date": "2026-12-31", "type": "dividend"}]
    agent = {"error": "boom"} if chronos_error else {"details": det}
    return {"agent_details": {"ChronosBeeHorizon": agent}}


def _write(root: Path, day: str, tickers: dict):
    (root / f".swarm_results_{day}.json").write_text(json.dumps(tickers), encoding="utf-8")


def _days(spec, shift=0):
    """{扫描日: {票: 观测}} → build 要的 `[(日期, day_observations)]`。"""
    return [(d, PE.day_observations(v, EC.from_swarm_entry, shift)) for d, v in sorted(spec.items())]


# ─────────────────────────────── 事前最后一次观测

class TestConfirmed:
    def test_moved_estimate_is_not_drawn(self):
        # 早期估计 09-10，后来挪到 09-17：只画 09-17
        ser = [("2026-08-20", ["2026-09-10"]), ("2026-09-03", ["2026-09-17"]), ("2026-09-16", ["2026-09-17"])]
        got = [c["date"] for c in PE.confirmed(ser, "2026-08-01", TODAY)]
        assert got == ["2026-09-17"]

    def test_empty_list_is_not_a_reschedule(self):
        # 实测形状（JNJ 2026-08-24）：事件前 10 天起空表 ⇒ 仍认最后一次写了日期的那份
        ser = [("2026-08-13", ["2026-08-24"]), ("2026-08-14", []), ("2026-08-24", [])]
        got = PE.confirmed(ser, "2026-08-01", TODAY)
        assert [(c["date"], c["observed_on"]) for c in got] == [("2026-08-24", "2026-08-13")]

    def test_observation_too_far_before_is_not_enough(self):
        far = (date(2026, 9, 17) - timedelta(days=PE.RULES["confirm_window_days"] + 1)).isoformat()
        assert PE.confirmed([(far, ["2026-09-17"])], "2026-08-01", TODAY) == []
        near = (date(2026, 9, 17) - timedelta(days=PE.RULES["confirm_window_days"])).isoformat()
        assert [c["date"] for c in PE.confirmed([(near, ["2026-09-17"])], "2026-08-01", TODAY)] == ["2026-09-17"]

    def test_missing_observation_days_are_skipped(self):
        ser = [("2026-09-10", ["2026-09-17"]), ("2026-09-15", None)]
        assert [c["date"] for c in PE.confirmed(ser, "2026-08-01", TODAY)] == ["2026-09-17"]

    def test_union_would_have_drawn_the_old_estimate(self):
        # 变异对照：若改成「出现过就算」，09-10 会被画上——这条断言证明上面的测试有牙
        ser = [("2026-08-20", ["2026-09-10"]), ("2026-09-03", ["2026-09-17"])]
        union = sorted({x for _, v in ser for x in v})
        assert "2026-09-10" in union
        assert "2026-09-10" not in [c["date"] for c in PE.confirmed(ser, "2026-08-01", TODAY)]

    def test_range_listing_is_flagged(self):
        got = PE.confirmed([("2026-09-10", ["2026-09-17", "2026-09-18"])], "2026-08-01", TODAY)
        assert {c["listed"] for c in got} == {2}

    def test_exdiv_reads_only_ex_dividend_rows(self):
        assert PE.exdiv_dates(_entry(exdiv=["2026-09-09"])) == ["2026-09-09"]       # 「Dividend Date」那条不算
        assert PE.exdiv_dates(_entry(earn=["2026-09-01"])) is None                     # 没有催化剂表 = 没观测
        assert PE.exdiv_dates(_entry(exdiv=["2026-09-09"], chronos_error=True)) is None


# ─────────────────────────────── 月度到期

class TestMonthlyExpiry:
    def test_third_friday(self):
        assert PE.third_friday(2026, 9) == date(2026, 9, 18)
        assert PE.third_friday(2026, 5) == date(2026, 5, 15)

    def test_juneteenth_2026_shifts_to_thursday(self):
        # 2026-06-19 是第三个周五且是六月节休市（以 is_trading_day 为准，不靠手算）
        assert not _open(date(2026, 6, 19))
        got = PE.monthly_expiries("2026-06-01", "2026-06-30", _open)
        assert got == [{"date": "2026-06-18", "quarterly": True, "shifted_from": "2026-06-19"}]

    def test_quarterly_flag(self):
        got = {x["date"]: x["quarterly"] for x in PE.monthly_expiries("2026-07-01", "2026-12-31", _open)}
        assert got == {"2026-07-17": False, "2026-08-21": False, "2026-09-18": True,
                       "2026-10-16": False, "2026-11-20": False, "2026-12-18": True}


# ─────────────────────────────── 拼装

BARS = _trading_days("2026-07-01", TODAY)
MACRO = [{"type": "fomc", "date": "2026-09-16", "event": "FOMC"}, {"type": "cpi", "date": "2026-10-14", "event": "CPI"},
         {"type": "nfp", "date": "2026-12-31", "event": "far"}]


def _build(scan=None, ticker="AAA", shift=0, **kw):
    args = dict(bar_dates=BARS, today=TODAY, scan_days=_days(scan or {}, shift), ticker=ticker, macro=MACRO, is_open=_open)
    args.update(kw)
    return PE.build(**args)


def _kinds_on(out, day):
    return [it["kind"] for e in out["on_chart"] if e["date"] == day for it in e["items"]]


class TestPlacement:
    def test_same_day_events_merge_into_one_mark(self):
        out = _build({"2026-09-10": {"AAA": _entry(earn=["2026-09-18"])}})
        assert _kinds_on(out, "2026-09-18") == ["earnings", "opex"]
        assert _kinds_on(out, "2026-09-16") == ["fomc"]

    def test_future_goes_to_upcoming_not_chart(self):
        out = _build({"2026-09-29": {"AAA": _entry(earn=["2026-10-20"], exdiv=["2026-10-05"])}})
        up = [(i["date"], i["kind"]) for i in out["upcoming"]]
        assert ("2026-10-05", "exdiv") in up and ("2026-10-20", "earnings") in up and ("2026-10-14", "cpi") in up
        assert ("2026-12-31", "nfp") not in up                  # 超出 lookahead 不列
        assert all(e["date"] <= BARS[-1] for e in out["on_chart"])

    def test_event_on_a_day_without_bar_is_counted_not_dropped(self):
        bars = [d for d in BARS if d != "2026-09-16"]           # 日线缺了 FOMC 那根
        out = _build(bar_dates=bars)
        assert [(i["date"], i["kind"]) for i in out["unplaced"]] == [("2026-09-16", "fomc")]

    def test_page_text_is_from_server(self):
        out = _build({"2026-09-10": {"AAA": _entry(earn=["2026-09-18"])}})
        assert out["notes"]["earnings"] == PE.NOTES["earnings"] and "盘后" in PE.NOTES["earnings"]
        assert out["kinds"]["earnings"] == {"name": "财报", "letter": "E"}


class TestUnknownIsNotNone:
    def test_ticker_not_in_scan(self):
        out = _build({"2026-09-10": {"BBB": _entry(earn=["2026-09-18"])}}, ticker="SPX")
        for k in ("earnings", "exdiv"):
            assert out["status"][k]["ok"] is False and out["status"][k]["reason"] == "not_in_scan"
            assert "不是没有" in out["status"][k]["reason_zh"]
        assert _kinds_on(out, "2026-09-16") == ["fomc"]          # 宏观 / 到期照画

    def test_no_scan_files(self):
        out = _build(scan_days=None, scan_reason="no_scan_files")
        assert out["status"]["earnings"]["reason"] == "no_scan_files"

    def test_records_shorter_than_chart_say_so(self):
        out = _build({"2026-09-10": {"AAA": _entry(earn=["2026-09-18"])}})
        assert "2026-09-10" in out["status"]["earnings"]["gap_note"]

    def test_stale_latest_observation_says_so(self):
        out = _build({"2026-08-01": {"AAA": _entry(earn=["2026-08-10"])}})
        assert "2026-08-01" in out["status"]["earnings"]["stale_note"]

    def test_macro_failure_only_drops_macro(self):
        out = _build({"2026-09-10": {"AAA": _entry(earn=["2026-09-18"])}}, macro=None, macro_reason="macro_failed")
        assert out["status"]["macro"]["ok"] is False
        assert _kinds_on(out, "2026-09-18") == ["earnings", "opex"]

    def test_calendar_horizon_warning_passed_through(self):
        out = _build(macro_health={"status": "stale", "binding_table": "gdp", "last_date": "2026-10-28"})
        assert "gdp" in out["status"]["macro"]["horizon_note"]

    def test_horizon_note_uses_the_binding_tables_own_end(self):
        """`last_date` 是最短那张表的表尾；binding 表自己的表尾在 `per_table` 里（二次检查实测两者不同）。"""
        out = _build(macro_health={"status": "stale", "binding_table": "fomc", "last_date": "2027-10-28",
                                   "per_table": {"fomc": {"last_date": "2028-01-26"}}})
        assert "fomc 表只到 2028-01-26" in out["status"]["macro"]["horizon_note"]

    def test_empty_latest_table_does_not_hide_a_known_upcoming_date(self):
        """二次检查实测（JNJ 08-13 写着 08-24 除息、08-14 起空表）：空表不算改期，「接下来」照样列出 08-24。"""
        ser = [("2026-08-13", ["2026-08-24"]), ("2026-08-14", [])]
        assert PE.latest_upcoming(ser, "2026-08-14") == ("2026-08-13", ["2026-08-24"])
        far = [("2026-07-01", ["2026-08-24"]), ("2026-08-14", [])]          # 离那次观测超过确认窗口 ⇒ 到时也画不上，不列
        assert PE.latest_upcoming(far, "2026-08-14") == ("2026-08-14", [])
        assert PE.latest_upcoming([("2026-08-14", [])], "2026-08-14") == ("2026-08-14", [])


# ─────────────────────────────── 除息日（v0.45.883：此前每一个都早一天）

class TestExdivDay:
    @pytest.mark.parametrize("hours,want", [(-8, 1), (-7, 1), (-5, 1), (0, 0), (8, 0)])
    def test_only_west_of_utc_is_a_day_early(self, hours, want):
        assert PE.exdiv_shift(timedelta(hours=hours)) == want
        assert PE.exdiv_shift(None) == 0

    @pytest.mark.parametrize("tz", ["America/Vancouver", "America/New_York", "UTC", "Asia/Shanghai"])
    def test_against_yfinances_own_parser(self, monkeypatch, tz):
        """直接跑 yfinance 的解析代码：喂 Yahoo 真给过的数（T：2027-01-11 的 UTC 零点），在各时区里「它的结果 + 加回」都得是 01-11。
        yfinance 哪天改成不看本机时区 ⇒ 西边的时区这条变红，到时把 `exdiv_shift` 拿掉。"""
        import time

        from yfinance.scrapers.quote import Quote
        q = Quote.__new__(Quote)
        q._fetch = lambda modules: {"quoteSummary": {"result": [{"calendarEvents": {
            "exDividendDate": 1799625600, "dividendDate": 1801440000, "earnings": {}}}]}}
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        try:
            q._fetch_calendar()
            shift = PE.exdiv_shift(datetime.now().astimezone().utcoffset())
        finally:
            monkeypatch.undo()
            time.tzset()
        got = {k: PE.shift_day(q._calendar[k].isoformat(), shift) for k in ("Ex-Dividend Date", "Dividend Date")}
        assert got == {"Ex-Dividend Date": "2027-01-11", "Dividend Date": "2027-02-01"}

    SCAN = {"2026-09-10": {"AAA": _entry(earn=["2026-09-18"], exdiv=["2026-09-13"])},          # 真除息日 09-14（周一），扫描记成周日
            "2026-09-29": {"AAA": _entry(earn=["2026-10-20"], exdiv=["2026-10-05"])}}           # 真除息日 10-06

    def test_scan_dates_are_moved_back_a_day_but_earnings_are_not(self):
        out = _build(self.SCAN, shift=1)
        assert _kinds_on(out, "2026-09-14") == ["exdiv"] and not _kinds_on(out, "2026-09-13")
        assert "earnings" in _kinds_on(out, "2026-09-18"), "Yahoo 给财报的是带钟点的时刻，换完日期不变，不能跟着挪"
        up = {i["kind"]: (i["date"], i["detail"]) for i in out["upcoming"]}
        assert up["exdiv"][0] == "2026-10-06" and PE.EXDIV_SHIFT_NOTE in up["exdiv"][1] and up["earnings"][0] == "2026-10-20"

    def test_an_ex_date_equal_to_today_or_the_first_bar_is_not_lost(self):
        """先换成真日期再比：今天除息的那只，扫描记的是昨天；窗口第一根同理。"""
        out = _build({"2026-09-28": {"AAA": _entry(exdiv=["2026-09-29"])}, "2026-07-01": {"AAA": _entry(exdiv=["2026-06-30"])}}, shift=1)
        assert "exdiv" in _kinds_on(out, TODAY)
        first = _build({"2026-06-26": {"AAA": _entry(exdiv=["2026-06-30"])}}, shift=1)
        assert "exdiv" in _kinds_on(first, BARS[0])

    DIV = {"rows": {"2026-07-10": 0.27, "2026-09-15": 0.3}, "from": "2025-09-30", "to": TODAY}

    def test_daily_bars_win_for_the_past(self):
        """日线管到哪天就以日线为准：扫描说 09-14、日线说 09-15 ⇒ 只画 09-15；日线之后的仍取扫描。"""
        out = _build(self.SCAN, dividends=self.DIV, shift=1)
        assert [e["date"] for e in out["on_chart"] for i in e["items"] if i["kind"] == "exdiv"] == ["2026-07-10", "2026-09-15"]
        det = next(i["detail"] for e in out["on_chart"] if e["date"] == "2026-07-10" for i in e["items"] if i["kind"] == "exdiv")
        assert det == "日线自带的股息记录：每股 0.27 美元"
        assert [i["date"] for i in out["upcoming"] if i["kind"] == "exdiv"] == ["2026-10-06"]
        assert "gap_note" not in out["status"]["exdiv"] and "gap_note" in out["status"]["earnings"], "日线覆盖整段 ⇒ 除息没有判不了的一截"

    def test_ticker_outside_the_scan_still_gets_its_past_ex_dates(self):
        out = _build({"2026-09-10": {"BBB": _entry()}}, dividends=self.DIV | {"to": "2026-09-29"})
        assert "exdiv" in _kinds_on(out, "2026-07-10")
        st = out["status"]
        assert st["exdiv"]["ok"] and "（到 2026-09-29），之后的判不了" in st["exdiv"]["horizon_note"], "写明管到哪天：今天除不除息也不知道"
        assert st["earnings"]["ok"] is False and st["earnings"]["reason"] == "not_in_scan"

    def test_no_dividend_record_is_unknown_not_none(self):
        out = _build({"2026-09-10": {"BBB": _entry()}}, dividends=None)
        assert out["status"]["exdiv"]["ok"] is False

    def test_a_date_that_lands_on_a_closed_day_is_flagged(self):
        out = _build({"2026-09-29": {"AAA": _entry(exdiv=["2026-10-09"])}}, shift=1)      # 加回后是周六
        x = next(i for i in out["upcoming"] if i["kind"] == "exdiv")
        assert x["date"] == "2026-10-10" and "日期存疑" in x["detail"]


def _stamped(entry, local, aware):
    """给一只票的结果加上 OracleBee 同一刻写下的两个时刻。"""
    entry["agent_details"]["OracleBeeEcho"] = {"details": {"_snapshot_timestamp": local, "quote_set": {"fetched_at": aware}}}
    return entry


class TestShiftIsPerScanDay:
    """v0.45.883 复查查出：拿「看页面这一刻的时区」给所有日子一律加一天，会把本来就对的记录加错（2026-10-12 那份是次日重放的、
    5 月底到 7 月初这台电脑在东八区），机器再换一次时区还会整批翻转。"""
    WEST, EAST = timedelta(hours=-7), timedelta(hours=8)

    @pytest.mark.parametrize("local,aware,want", [
        ("2026-12-24T15:05:12.533196", "2026-12-24T17:05:12.532714-05:00", timedelta(hours=-7)),
        ("2026-06-16T04:05:12", "2026-06-15T16:05:12-04:00", timedelta(hours=8)),
        ("2026-12-24T15:05:12", "2026-12-24T17:05:12", None),                    # 后一个没带时区：推不出
        ("2026-12-24T15:05:12", None, None), (None, "2026-12-24T17:05:12-05:00", None),
        ("2026-12-26T15:05:12", "2026-12-24T17:05:12-05:00", None)])             # 差了两天：不是同一刻写的
    def test_offset_from_the_record_itself(self, local, aware, want):
        assert PE.scan_utcoffset({"AAA": _stamped(_entry(), local, aware)}) == want

    def test_majority_wins_and_junk_is_ignored(self):
        day = {f"T{i}": _stamped(_entry(), "2026-12-24T15:05:12", "2026-12-24T17:05:12-05:00") for i in range(3)}
        day |= {"ODD": _stamped(_entry(), "2026-12-24T05:50:00", "2026-12-24T17:05:12-05:00"), "X": None, "_meta": 3,
                "ERR": {"agent_details": {"OracleBeeEcho": {"error": "x"}}}, "STR": {"agent_details": {"OracleBeeEcho": {"details": "x"}}}}
        assert PE.scan_utcoffset(day) == self.WEST
        assert PE.scan_utcoffset({}) is None and PE.scan_utcoffset(None) is None

    def test_a_trip_does_not_flip_old_or_new_records(self):
        west = {"AAA": _stamped(_entry(), "2026-12-24T15:05:12", "2026-12-24T17:05:12-05:00")}
        east = {"AAA": _stamped(_entry(), "2027-06-16T04:05:12", "2027-06-15T16:05:12-04:00")}
        for now in (self.WEST, self.EAST, timedelta(0), None):
            assert PE.day_shift("2026-12-24", west, now) == 1 and PE.day_shift("2027-06-15", east, now) == 0

    def test_known_days_recorded_right_are_left_alone(self):
        plain = {"AAA": _entry()}
        for day in ("2026-05-28", "2026-06-15", "2026-07-06", "2026-10-12"):
            assert PE.day_shift(day, plain, self.WEST) == 0, day
        for day in ("2026-05-27", "2026-07-07", "2026-10-09", "2026-10-13"):
            assert PE.day_shift(day, plain, self.WEST) == 1, day
        # 记录里还没有那个时刻的老日子：逐日比对过、电脑都在美洲 ⇒ 固定加一天，不随本机此刻的时区翻转
        for day in ("2026-05-27", "2026-07-07", "2026-08-10", "2026-09-03"):
            assert PE.day_shift(day, plain, self.EAST) == 1, day
        assert PE.day_shift("2026-09-24", plain, self.EAST) == 0, "之后仍推不出、又没登记：只能按本机此刻的时区"

    def test_the_note_only_appears_where_a_day_was_added(self):
        days = _days({"2026-09-10": {"AAA": _entry(exdiv=["2026-09-13"])}}, 1) + _days({"2026-09-29": {"AAA": _entry(exdiv=["2026-10-06"])}}, 0)
        out = _build(scan_days=days)
        past = next(i for e in out["on_chart"] if e["date"] == "2026-09-14" for i in e["items"] if i["kind"] == "exdiv")
        up = next(i for i in out["upcoming"] if i["kind"] == "exdiv")
        assert PE.EXDIV_SHIFT_NOTE in past["detail"] and up["date"] == "2026-10-06" and PE.EXDIV_SHIFT_NOTE not in up["detail"]


# ─────────────────────────────── 接口

class TestService:
    def _svc(self, tmp_path, bars=None, ohlc=None, offset=0, **kw):
        bars = BARS if bars is None else bars
        svc = AlphaBotService(bars_fn=lambda t: {"available": True, "source": "test",
                                                  "bars": [{"date": d, "close": 100.0} for d in bars]},
                               ohlc_fn=ohlc or (lambda t: ({}, {"n": 0})), compare_root=tmp_path,
                               now_fn=lambda: datetime.fromisoformat(f"{TODAY}T15:00:00"), **kw)
        svc.scan_utcoffset_fn = lambda: timedelta(hours=offset)        # 别读跑测试这台机器的时区
        return svc

    def test_reads_scan_files_and_counts_unreadable(self, tmp_path):
        _write(tmp_path, "2026-09-10", {"AAA": _entry(earn=["2026-09-18"], exdiv=["2026-09-14"])})
        (tmp_path / ".swarm_results_2026-09-11.json").write_text("{坏", encoding="utf-8")
        svc = self._svc(tmp_path)
        out = svc.price_events("AAA")
        assert out["available"] and _kinds_on(out, "2026-09-18") == ["earnings", "opex"]
        assert _kinds_on(out, "2026-09-14") == ["exdiv"]
        assert list(out["unreadable"]) == ["2026-09-11"] and svc.stats["price_events_unreadable"] == 1

    def test_machine_west_of_utc_adds_the_day_back(self, tmp_path):
        _write(tmp_path, "2026-09-10", {"AAA": _entry(earn=["2026-09-18"], exdiv=["2026-09-13"])})
        out = self._svc(tmp_path, offset=-7).price_events("AAA")
        assert _kinds_on(out, "2026-09-14") == ["exdiv"] and "earnings" in _kinds_on(out, "2026-09-18")

    def test_each_file_uses_its_own_offset(self, tmp_path):
        _write(tmp_path, "2026-09-10", {"AAA": _stamped(_entry(exdiv=["2026-09-14"]), "2026-09-11T05:15:00", "2026-09-10T17:15:00-04:00")})
        _write(tmp_path, "2026-09-29", {"AAA": _stamped(_entry(exdiv=["2026-10-05"]), "2026-09-29T14:15:00", "2026-09-29T17:15:00-04:00")})
        out = self._svc(tmp_path, offset=8).price_events("AAA")
        assert _kinds_on(out, "2026-09-14") == ["exdiv"], "那次在东八区跑的：记的就是对的"
        assert [i["date"] for i in out["upcoming"] if i["kind"] == "exdiv"] == ["2026-10-06"], "这次在西边跑的：加回一天"

    @pytest.mark.parametrize("tz,sign", [("America/Vancouver", -1), ("UTC", 0), ("Asia/Shanghai", 1)])
    def test_default_offset_is_this_machines(self, tmp_path, monkeypatch, tz, sign):
        """上面都注入了偏移；生产里靠这个缺省值，写错了除息日就全部退回早一天。"""
        import time
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        try:
            got = AlphaBotService(bars_fn=lambda t: {}, compare_root=tmp_path).scan_utcoffset_fn()
        finally:
            monkeypatch.undo()
            time.tzset()
        assert (got > timedelta(0)) - (got < timedelta(0)) == sign

    def test_dividends_from_the_same_daily_request_are_used(self, tmp_path):
        """过去的除息日随日线一起回来，不另发请求；按「票 + 当天」记，换一只票不串。
        页面先要 K 线、再要事件；K 线还没取过时退回扫描记录（事件接口自己不打网）。"""
        calls = []

        def ohlc(t):
            calls.append(t)
            return {BARS[0]: {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}}, {
                "n": 1, "reason": None, "dividends": {"rows": {"2026-07-10": 0.27} if t == "AAA" else {}, "from": BARS[0], "to": TODAY}}
        svc = self._svc(tmp_path, ohlc=ohlc, offset=-7)
        _write(tmp_path, "2026-09-10", {"AAA": _entry(exdiv=["2026-09-13"])})
        assert _kinds_on(svc.price_events("AAA"), "2026-09-14") == ["exdiv"] and calls == []
        svc.bars("AAA"), svc.bars("BBB")
        a, b = svc.price_events("AAA"), svc.price_events("BBB")
        assert _kinds_on(a, "2026-07-10") == ["exdiv"] and not _kinds_on(a, "2026-09-14"), "日线管得到的日子以日线为准"
        assert not _kinds_on(b, "2026-07-10") and calls == ["AAA", "BBB"]

    def test_cache_rereads_only_changed_files(self, tmp_path):
        _write(tmp_path, "2026-09-10", {"AAA": _entry(earn=["2026-09-18"])})
        svc = self._svc(tmp_path)
        assert _kinds_on(svc.price_events("AAA"), "2026-09-18")[0] == "earnings"
        _write(tmp_path, "2026-09-10", {"AAA": _entry(earn=["2026-09-25"])})    # 改了 ⇒ 重读
        assert _kinds_on(svc.price_events("AAA"), "2026-09-25")[0] == "earnings"

    def test_events_do_not_refetch_ohlc(self, tmp_path):
        """二次检查实测：事件标记经 `bars()` 拼开高低，开高低失败不缓存 ⇒ 每开一次页面多打一次 Yahoo、重复计失败。"""
        calls = []

        def ohlc(t):
            calls.append(t)
            return None, {"reason": "rate_limited"}
        svc = AlphaBotService(bars_fn=lambda t: {"available": True, "source": "test",
                                                  "bars": [{"date": d, "close": 100.0} for d in BARS]},
                              ohlc_fn=ohlc, compare_root=tmp_path, now_fn=lambda: datetime.fromisoformat(f"{TODAY}T15:00:00"))
        svc.bars("AAA")
        svc.price_events("AAA")
        svc.price_events("AAA")
        assert calls == ["AAA"] and svc.stats["ohlc_failures"] == 1

    def test_no_scan_dir_is_unknown_not_none(self, tmp_path):
        out = self._svc(tmp_path / "nope").price_events("AAA")
        assert out["status"]["earnings"]["reason"] == "no_scan_files"

    def test_bars_unavailable(self, tmp_path):
        svc = AlphaBotService(bars_fn=lambda t: {"available": False, "reason": "x"}, compare_root=tmp_path)
        assert svc.price_events("AAA") == {"available": False, "ticker": "AAA", "reason": "bars_unavailable"}

    def test_failure_is_counted_and_isolated(self, tmp_path, monkeypatch):
        svc = self._svc(tmp_path)
        monkeypatch.setattr(PE, "build", lambda **kw: (_ for _ in ()).throw(RuntimeError("x")))
        out = svc.price_events("AAA")
        assert out["available"] is False and out["reason"] == "exception:RuntimeError"
        assert svc.stats["price_events_failures"] == 1
        assert svc.bars("AAA")["available"] is True                # K 线不受影响

    def test_route(self, tmp_path):
        from starlette.testclient import TestClient
        from alphabot.server import create_app
        _write(tmp_path, "2026-09-10", {"AAA": _entry(earn=["2026-09-18"])})
        c = TestClient(create_app(self._svc(tmp_path), port=8765), base_url="http://127.0.0.1:8765")
        r = c.get("/api/price-events/AAA")
        assert r.status_code == 200 and r.json()["available"] is True


# ─────────────────────────────── 纯度与接线

ALLOWED_IMPORTS = {"__future__", "typing", "datetime"}
FORBIDDEN = {"open", "Path", "os", "time", "requests", "urlopen", "__import__", "earnings_calendar",
             "economic_calendar", "is_trading_day"}
CLOCK_ATTRS = {"now", "today", "utcnow"}      # 模块里 `today` 是参数名（由调用方传入），所以只拦「去看时钟」的属性调用


def _violations(src: str):
    out = []
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Import):
            out += [a.name for a in n.names if a.name.split(".")[0] not in ALLOWED_IMPORTS]
        elif isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] not in ALLOWED_IMPORTS:
            out.append(n.module)
        elif isinstance(n, ast.Name) and n.id in FORBIDDEN:
            out.append(n.id)
        elif isinstance(n, ast.Attribute) and (n.attr in FORBIDDEN or n.attr in CLOCK_ATTRS):
            out.append(n.attr)
    return out


class TestPurityAndWiring:
    SRC = ROOT / "alphabot" / "price_events.py"

    def test_module_is_pure(self):
        assert _violations(self.SRC.read_text(encoding="utf-8")) == []

    @pytest.mark.parametrize("inject", ["import os\n", "import earnings_calendar\n", "x = open('f')\n",
                                        "y = date.today()\n"])
    def test_purity_has_teeth(self, inject):
        assert _violations(self.SRC.read_text(encoding="utf-8") + inject)

    def test_page_fetches_events_separately_and_keeps_rules(self):
        tk = (STATIC / "pages" / "ticker.js").read_text(encoding="utf-8")
        assert "/api/price-events/" in tk and "events: ev.on_chart" in tk
        assert "setTimeout" not in tk and "style=" not in tk         # 既有守卫的不变式（盘中图另有模块）
        ch = (STATIC / "charts.js").read_text(encoding="utf-8")
        body = ch.split("export function candles(")[1].split("\nexport function ")[0]
        assert "events = []" in body and 'name: "事件"' in body
        assert "c.pos" not in body.split('name: "事件"')[1].split("hasVol ?")[0]    # 事件没有方向：不用涨跌色

    def test_help_explains_markers_and_unknown(self):
        hp = (STATIC / "pages" / "help.js").read_text(encoding="utf-8")
        assert "K 线底下的小方块" in hp and "不是没有" in hp and "下一根" in hp

    def test_letters_unique(self):
        letters = [l for _, l in PE.KINDS.values()]
        assert len(set(letters)) == len(letters)
