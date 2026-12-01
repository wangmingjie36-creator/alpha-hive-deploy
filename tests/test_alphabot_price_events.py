"""Alpha Bot 价格页日 K 线事件标记（v0.45.834）的守卫。全部离线：扫描结果写进 tmp 目录，日线 / 今天注入。

每组回答一句「谁会红」：
  · 财报 / 除息只认「事前最后一次写了日期的观测」：挪走了的旧估计不画；空表（Yahoo 提前拿掉）不算改期；
    离事件太远的观测不算（`TestConfirmed`）；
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


def _days(spec):
    """{扫描日: {票: 观测}} → build 要的 `[(日期, day_observations)]`。"""
    return [(d, PE.day_observations(v, EC.from_swarm_entry)) for d, v in sorted(spec.items())]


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


def _build(scan=None, ticker="AAA", **kw):
    args = dict(bar_dates=BARS, today=TODAY, scan_days=_days(scan or {}), ticker=ticker, macro=MACRO, is_open=_open)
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


# ─────────────────────────────── 接口

class TestService:
    def _svc(self, tmp_path, bars=None, **kw):
        bars = BARS if bars is None else bars
        return AlphaBotService(bars_fn=lambda t: {"available": True, "source": "test",
                                                  "bars": [{"date": d, "close": 100.0} for d in bars]},
                               ohlc_fn=lambda t: ({}, {"n": 0}), compare_root=tmp_path,
                               now_fn=lambda: datetime.fromisoformat(f"{TODAY}T15:00:00"), **kw)

    def test_reads_scan_files_and_counts_unreadable(self, tmp_path):
        _write(tmp_path, "2026-09-10", {"AAA": _entry(earn=["2026-09-18"], exdiv=["2026-09-14"])})
        (tmp_path / ".swarm_results_2026-09-11.json").write_text("{坏", encoding="utf-8")
        svc = self._svc(tmp_path)
        out = svc.price_events("AAA")
        assert out["available"] and _kinds_on(out, "2026-09-18") == ["earnings", "opex"]
        assert _kinds_on(out, "2026-09-14") == ["exdiv"]
        assert list(out["unreadable"]) == ["2026-09-11"] and svc.stats["price_events_unreadable"] == 1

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
