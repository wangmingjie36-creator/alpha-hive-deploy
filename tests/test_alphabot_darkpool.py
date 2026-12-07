"""Alpha Bot「暗池」页（v0.45.857）：`alphabot/darkpool.py` + `service.darkpool` + `GET /api/darkpool/{代码}`。全离线（取数全部注入）。

口径的来历（2026-12-04 实测对账，写在这里免得以后改口径时没有依据）：
· 日数据三个 TRF 相加 = FINRA 官网日文件那一行：AAPL 12-04 两边都是 9,920,359.05。
· 周数据「暗池 + 其他场外」可以相加：AAPL 11-09 那周 2,884 万 + 5,556 万 = 8,439 万股，占 Yahoo 那周 1.849 亿股的 45.7%
  （常见说法「苹果约 45% 在场外」）；同一周日数据五天合计 6,050 万 = 周数据的 72% ⇒ 日数据**不是**全部场外，只叫「Reg SHO 口径」。
  各票覆盖率不同（12-06 扫描名单 + 5 只 ETF 共 35 只实测：CVX 52%、ABBV 64% … VKTX 98%），所以页面按票现算、不写死。
· 逐家暗池相加 = 暗池合计（AAPL 11-09：33 家合计 28,838,115，分毫不差）。
· 代码写法：周数据 `BRK.B`、日数据 `BRK/B`、Yahoo `BRK-B`（其余写法 FINRA 回 204）。
"""
from __future__ import annotations

import ast
import inspect
import io
import re
import urllib.error
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from alphabot import darkpool as DP
from alphabot import synthetic as syn
from alphabot.service import AlphaBotService, BadRequest

REPO = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")


def _et(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=ET)


def drow(d, fac, total, short, exempt=0.0, sym="AAPL"):
    return {"tradeReportDate": d, "reportingFacilityCode": fac, "totalParQuantity": total, "shortParQuantity": short,
            "shortExemptParQuantity": exempt, "securitiesInformationProcessorSymbolIdentifier": sym}


def day3(d, total=10_000_000.0, short_frac=0.5):
    """一天三个 TRF：NQTRF 占九成。"""
    parts = (("NQTRF", 0.9), ("NYTRF", 0.08), ("NCTRF", 0.02))
    return [drow(d, f, total * k, total * k * short_frac) for f, k in parts]


def wrow(week, q, n=1000, tier="T1", pub="2026-11-30"):
    return {"weekStartDate": week, "totalWeeklyShareQuantity": q, "totalWeeklyTradeCount": n, "tierIdentifier": tier,
            "initialPublishedDate": pub}


def frow(mpid, name, q, n=100):
    return {"MPID": mpid, "marketParticipantName": name, "totalWeeklyShareQuantity": q, "totalWeeklyTradeCount": n}


def weekday_trading(d: str) -> bool:
    return datetime.fromisoformat(d).weekday() < 5 and d not in {"2026-11-26"}       # 感恩节


# ── 代码写法 ───────────────────────────────────────────────────────────────

class TestSymbols:
    @pytest.mark.parametrize("raw,want", [("aapl", "AAPL"), (" nvda ", "NVDA"), ("BRK-B", "BRK.B"), ("brk/b", "BRK.B"),
                                          ("BRK.B", "BRK.B")])
    def test_norm(self, raw, want):
        assert DP.norm_symbol(raw) == want

    @pytest.mark.parametrize("raw", ["", None, "12!", "TOOLONGX", "A.B.C", "BRK.BBB", "../x"])
    def test_reject(self, raw):
        assert DP.norm_symbol(raw) is None

    def test_three_spellings(self):
        assert DP.daily_symbol("BRK.B") == "BRK/B" and DP.yahoo_symbol("BRK.B") == "BRK-B"
        assert DP.daily_symbol("AAPL") == "AAPL" == DP.yahoo_symbol("AAPL")


# ── 解析 ───────────────────────────────────────────────────────────────────

class TestParseDaily:
    def test_merges_three_facilities(self):
        days = DP.parse_daily(day3("2026-12-04", 9_920_359.05, 0.486) + day3("2026-12-03"))
        assert [d["date"] for d in days] == ["2026-12-03", "2026-12-04"]
        d = days[1]
        assert d["ok"] and d["facilities"] == ["NCTRF", "NQTRF", "NYTRF"]
        assert d["total"] == pytest.approx(9_920_359.05) and d["short"] == pytest.approx(9_920_359.05 * 0.486)

    def test_missing_main_facility_is_incomplete_not_dropped(self):
        rows = [r for r in day3("2026-12-04") if r["reportingFacilityCode"] != "NQTRF"]
        (d,) = DP.parse_daily(rows)
        assert d["ok"] is False and d["reason"] == "incomplete_facilities"

    @pytest.mark.parametrize("bad", [{"totalParQuantity": -1}, {"shortParQuantity": float("nan")},
                                     {"shortParQuantity": 9e9}, {"totalParQuantity": "x"}])
    def test_bad_rows(self, bad):
        rows = day3("2026-12-04")
        rows[0] = {**rows[0], **bad}
        (d,) = DP.parse_daily(rows)
        assert d["ok"] is False and d["reason"] == "bad_row"

    def test_ignores_junk(self):
        assert DP.parse_daily([None, {"tradeReportDate": "nope"}, 3]) == []


class TestParseWeekly:
    def test_sorted_and_split(self):
        w = DP.parse_weekly({"ats": [wrow("2026-11-09", 28_838_115, 547_640), wrow("2026-10-26", 100)],
                             "otc": [wrow("2026-11-09", 55_555_547.16), wrow("2026-10-26", 200)]})
        assert [x["week"] for x in w] == ["2026-10-26", "2026-11-09"]
        assert w[1]["ats"] == 28_838_115 and w[1]["otc"] == pytest.approx(55_555_547.16) and w[1]["tier"] == "T1"
        assert w[1]["ats_trades"] == 547_640 and w[1]["published"] == "2026-11-30"

    def test_partial_week_keeps_none(self):
        (w,) = DP.parse_weekly({"ats": [wrow("2026-11-09", 5)], "otc": []})
        assert w["ats"] == 5 and w["otc"] is None


class TestVenues:
    def test_sum_must_match(self):
        rows = [frow("UBSA", "UBSA UBS ATS", 60, 10), frow("INCR", "INCR INTELLIGENT CROSS LLC", 30), frow("X", "X", 10)]
        t, why = DP.parse_venues(rows, 100, top=2)
        assert why is None and t["count"] == 3 and t["total"] == 100 and t["rest_shares"] == 10
        assert [v["name"] for v in t["top"]] == ["UBS ATS", "INTELLIGENT CROSS LLC"]
        assert t["top"][0]["pct"] == pytest.approx(60) and t["top"][0]["avg_size"] == pytest.approx(6)

    def test_mismatch_rejects_whole_table(self):
        rows = [frow("A", "A", 60), frow("B", "B", 30)]
        assert DP.parse_venues(rows, 100) == (None, "venues_mismatch")
        assert DP.parse_venues(rows, None) == (None, "venues_mismatch")
        assert DP.parse_venues([frow("A", "A", -1)], -1) == (None, "venues_mismatch")
        assert DP.parse_venues([], 0) == (None, "empty")


# ── 拼分母 ─────────────────────────────────────────────────────────────────

class TestJoin:
    def test_daily_share_and_short(self):
        days = DP.parse_daily(day3("2026-12-04", 9_920_359.05, 0.486))
        (r,) = DP.join_daily(days, {"volume": {"2026-12-04": 34_364_000}, "splits": []})
        assert r["offex_pct"] == pytest.approx(28.87, abs=0.01) and r["short_pct"] == pytest.approx(48.6)

    def test_daily_out_of_range_not_plotted(self):
        days = DP.parse_daily(day3("2026-12-04", 50.0))
        (r,) = DP.join_daily(days, {"volume": {"2026-12-04": 40.0}, "splits": []})
        assert r["offex_pct"] is None and r["pct_reason"] == "share_out_of_range" and r["short_pct"] is not None

    def test_daily_without_volume_keeps_short_ratio(self):
        days = DP.parse_daily(day3("2026-12-04"))
        (r,) = DP.join_daily(days, None)
        assert r["offex_pct"] is None and r["pct_reason"] == "no_volume" and r["short_pct"] == pytest.approx(50)
        (r,) = DP.join_daily(days, {"volume": {}, "splits": []})
        assert r["pct_reason"] == "no_cons_volume"

    def test_days_before_a_split_not_compared(self):
        days = DP.parse_daily(day3("2026-12-01") + day3("2026-12-04"))
        vol = {"volume": {"2026-12-01": 3e7, "2026-12-04": 3e7}, "splits": ["2026-12-03"]}
        a, b = DP.join_daily(days, vol)
        assert a["pct_reason"] == "split_in_window" and b["offex_pct"] is not None

    def test_incomplete_day_not_plotted(self):
        rows = [r for r in day3("2026-12-04") if r["reportingFacilityCode"] != "NQTRF"]
        (r,) = DP.join_daily(DP.parse_daily(rows), {"volume": {"2026-12-04": 3e7}, "splits": []})
        assert r["offex_pct"] is None and r["short_pct"] is None and r["pct_reason"] == "incomplete_facilities"

    def test_weekly_holiday_week_uses_trading_days_only(self):
        w = DP.parse_weekly({"ats": [wrow("2026-11-23", 10)], "otc": [wrow("2026-11-23", 30)]})
        vol = {"volume": {d: 25.0 for d in ("2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27")}, "splits": []}
        (r,) = DP.join_weekly(w, vol, weekday_trading)
        assert r["cons"] == 100 and r["ats_pct"] == 10 and r["otc_pct"] == 30 and r["exch_pct"] == 60

    def test_weekly_missing_day_and_negative_exchange(self):
        w = DP.parse_weekly({"ats": [wrow("2026-11-09", 10)], "otc": [wrow("2026-11-09", 30)]})
        vol = {"volume": {d: 10.0 for d in DP.week_days("2026-11-09")[:4]}, "splits": []}
        assert DP.join_weekly(w, vol, weekday_trading)[0]["pct_reason"] == "week_incomplete"
        vol = {"volume": {d: 5.0 for d in DP.week_days("2026-11-09")}, "splits": []}
        r = DP.join_weekly(w, vol, weekday_trading)[0]
        assert r["pct_reason"] == "exchange_negative" and r["exch_pct"] is None      # 不截成 0
        w2 = DP.parse_weekly({"ats": [wrow("2026-11-09", 10)], "otc": []})
        assert DP.join_weekly(w2, vol, weekday_trading)[0]["pct_reason"] == "week_partial"

    def test_avg_is_over_the_last_n_days_not_the_last_n_values(self):
        """第二轮检查：缺几天时「近 3 日均」不许悄悄往前伸去凑满 3 个数。"""
        rows = [{"x": 10.0}, {"x": 20.0}, {"x": None}, {"x": 40.0}]
        assert DP.avg(rows, "x", 3) == (30.0, 2)            # 最近 3 天里 2 天有数；不是 (10+20+40)/3
        assert DP.avg(rows, "x", 1) == (40.0, 1)
        assert DP.avg([{"x": None}], "x", 5) == (None, 0)

    def test_coverage(self):
        days = DP.parse_daily([r for d in DP.week_days("2026-11-09") for r in day3(d, 12_099_000.0)])
        wk = DP.parse_weekly({"ats": [wrow("2026-11-09", 28_838_115)], "otc": [wrow("2026-11-09", 55_555_547)]})[0]
        c = DP.coverage(days, wk, weekday_trading)
        assert c["pct"] == pytest.approx(60_495_000 / 84_393_662 * 100)
        assert DP.coverage(days[:4], wk, weekday_trading) is None          # 缺一天不算
        assert DP.coverage(days, None, weekday_trading) is None


# ── 取数外壳 ───────────────────────────────────────────────────────────────

class TestQuery:
    def test_truncated_is_not_taken_as_complete(self):
        rows, meta = DP._query("x", {}, post=lambda ds, b, t: ([{}, {}], {"record-total": "3"}))
        assert rows is None and meta["reason"] == "truncated"

    @pytest.mark.parametrize("code,reason", [(429, "rate_limited"), (500, "http_error"), (403, "http_error")])
    def test_http_errors(self, code, reason):
        def post(ds, b, t):
            raise urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b""))
        assert DP._query("x", {}, post)[1]["reason"] == reason

    def test_other_errors_never_raise(self):
        def post(ds, b, t):
            raise TimeoutError
        assert DP._query("x", {}, post) == (None, {"reason": "fetch_error", "detail": "TimeoutError"})

    def test_weekly_half_failure_is_failure(self):
        calls = []

        def post(ds, body, t):
            typ = body["compareFilters"][1]["fieldValue"]
            calls.append(typ)
            if typ == DP.OTC:
                raise TimeoutError
            return [wrow("2026-11-09", 1)], {}
        assert DP.fetch_weekly("AAPL", "a", "b", post)[0] is None and calls == [DP.ATS, DP.OTC]

    def test_request_bodies_use_each_sources_spelling(self):
        seen = []

        def post(ds, body, t):
            seen.append((ds, body))
            return [], {}
        DP.fetch_daily("BRK.B", "2026-08-01", "2026-12-04", post)
        DP.fetch_weekly("BRK.B", "2026-06-01", "2026-12-04", post)
        DP.fetch_venues("BRK.B", "2026-11-09", post)
        assert seen[0][0] == "regShoDaily" and seen[0][1]["compareFilters"][0]["fieldValue"] == "BRK/B"
        assert seen[0][1]["dateRangeFilters"][0] == {"fieldName": "tradeReportDate", "startDate": "2026-08-01", "endDate": "2026-12-04"}
        assert all(b["compareFilters"][0]["fieldValue"] == "BRK.B" for _, b in seen[1:])
        assert seen[3][1]["compareFilters"][2] == {"compareType": "EQUAL", "fieldName": "weekStartDate", "fieldValue": "2026-11-09"}

    def test_volume_from_history(self):
        import pandas as pd
        idx = pd.DatetimeIndex(["2026-12-03", "2026-12-04"], tz=ET)
        df = pd.DataFrame({"Volume": [3.1e7, 0], "Stock Splits": [0.0, 4.0]}, index=idx)
        assert DP.volume_from_history(df) == {"volume": {"2026-12-03": 3.1e7}, "splits": ["2026-12-04"]}


# ── 注册 ───────────────────────────────────────────────────────────────────

class TestRegistry:
    def test_reason_codes_two_way(self):
        src = inspect.getsource(DP) + (REPO / "alphabot" / "service.py").read_text(encoding="utf-8").split(
            "# ── 暗池页（v0.45.857）", 1)[1].split("    def _flow_stock_part", 1)[0]
        used = set(re.findall(r'"reason":\s*"([a-z_]+)"', src)) | set(re.findall(r'\breason="([a-z_]+)"', src)) \
            | set(re.findall(r'(?:return|\.update\()\s*\(?None, "([a-z_]+)"', src)) \
            | set(re.findall(r'reason="([a-z_]+)"', src)) | set(re.findall(r'"pct_reason"\] = "([a-z_]+)"', src)) \
            | set(re.findall(r'REASONS\["([a-z_]+)"\]', src))
        assert used and used <= set(DP.REASONS), used - set(DP.REASONS)
        assert set(DP.REASONS) <= used, set(DP.REASONS) - used

    def test_yf_daily_source_registered_and_literal(self):
        import yf_daily
        assert "alphabot_darkpool_volume" in yf_daily.SOURCES
        assert 'source="alphabot_darkpool_volume"' in inspect.getsource(DP)
        assert inspect.getsource(DP).count(".history(") == 1

    def test_does_not_import_scan_or_sell_modules(self):
        tree = ast.parse(inspect.getsource(DP))
        mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} \
            | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not mods & {"alphabot.sector_map", "cboe_options", "sell_strike_selector", "alphabot.service"}, mods

    def test_never_writes_disk(self):
        src = inspect.getsource(DP)
        assert not re.search(r"(?<![\w.])open\(", src), "darkpool 不该自己开文件"           # urlopen 不算
        assert "write_text" not in src and "write_bytes" not in src and "atomic" not in src

    def test_nav_route_server_help(self):
        st = REPO / "alphabot" / "static"
        assert 'data-nav="darkpool"' in (st / "index.html").read_text(encoding="utf-8")
        assert 'page === "darkpool"' in (st / "app.js").read_text(encoding="utf-8")
        srv = (REPO / "alphabot" / "server.py").read_text(encoding="utf-8")
        assert 'Route("/api/darkpool/{symbol}"' in srv
        assert "@api\n    def darkpool(request)" in srv
        page = (st / "pages" / "darkpool.js").read_text(encoding="utf-8")
        assert "setInterval" not in page and "setTimeout" not in page          # 不自动刷新
        help_src = (st / "pages" / "help.js").read_text(encoding="utf-8")
        assert '["darkpool", "暗池"' in help_src
        assert "helpLink(\"darkpool\")" in page
        assert "if (r.available) setPref(PREF_KEY" in page                     # 查不到的代码不记成「上次看的」
        # 第三轮检查：没给代码时借的「上次看的标的」可能是指数（`_SPX`）⇒ 不合写法的退到 NVDA，判据与服务端同一条正则
        app = (st / "app.js").read_text(encoding="utf-8")
        m = re.search(r"/\^\[A-Z\]\{1,6\}\(\\\.\[A-Z\]\{1,2\}\)\?\$/\.test\(remembered\) \? remembered : \"NVDA\"", app)
        assert m, "app.js 的暗池缺省代码判据不见了"
        assert DP._SYM_OK.pattern == r"^[A-Z]{1,6}(\.[A-Z]{1,2})?$"            # 两边写的是同一条；改一边要改另一边
        assert DP.norm_symbol("_SPX") is None


# ── 服务 ───────────────────────────────────────────────────────────────────

class Harness:
    """FINRA 三个数据集 + Yahoo 成交量全部注入；按请求体回数据、记下每次请求。"""

    def __init__(self, tmp_path, now="2026-12-06 10:00"):
        self.t = 1000.0
        self.now = _et(now)
        self.dir = tmp_path
        self.posts = []
        self.vol_calls = 0
        self.weeks = ["2026-10-26", "2026-11-02", "2026-11-09"]
        self.days = [d for w in ("2026-11-09", "2026-11-16", "2026-11-23", "2026-11-30") for d in DP.week_days(w)
                     if weekday_trading(d)] + ["2026-12-04"]
        self.days = sorted(set(self.days))
        self.venue_total_delta = 0.0
        self.fail = set()

    def post(self, ds, body, timeout):
        f = {c["fieldName"]: c["fieldValue"] for c in body.get("compareFilters", [])}
        self.posts.append((ds, f.get("summaryTypeCode") or "daily", f))
        if ds in self.fail or f.get("summaryTypeCode") in self.fail:
            raise TimeoutError
        if ds == "regShoDaily":
            return [r for d in self.days for r in day3(d, 1e7, 0.5)], {}
        typ = f["summaryTypeCode"]
        if typ == DP.ATS:
            return [wrow(w, 2e7) for w in self.weeks], {}
        if typ == DP.OTC:
            return [wrow(w, 4e7) for w in self.weeks], {}
        return [frow("UBSA", "UBSA UBS ATS", 1.2e7), frow("INCR", "INCR INTELLIGENT CROSS", 8e6 + self.venue_total_delta)], {}

    def volume(self, sym):
        self.vol_calls += 1
        return {"volume": {d: 3e7 for w in ("2026-10-26", "2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23", "2026-11-30")
                           for d in DP.week_days(w) if weekday_trading(d)} | {"2026-12-04": 3e7}, "splits": []}, {"reason": None}

    def svc(self, **kw):
        return AlphaBotService(bars_fn=lambda t: {"available": True, "source": "demo", "bars": syn.demo_bars(t, "2026-09-01")},
                               state_dir=self.dir, clock=lambda: self.t, now_fn=lambda: self.now,
                               darkpool_post_fn=self.post, darkpool_volume_fn=self.volume, **kw)


class TestService:
    def test_shape(self, tmp_path):
        hz = Harness(tmp_path)
        r = hz.svc().darkpool("aapl")
        assert r["available"] and r["symbol"] == "AAPL"
        d, w = r["daily"], r["weekly"]
        assert d["latest"]["date"] == "2026-12-04" and d["latest"]["offex_pct"] == pytest.approx(100 / 3)
        assert d["avg_short_pct"] == pytest.approx(50) and d["n_unusable"] == 0
        lw = w["latest"]
        assert lw["week"] == "2026-11-09" and lw["ats_pct"] == pytest.approx(2e7 / 1.5e8 * 100)
        assert lw["exch_pct"] == pytest.approx(60)
        v = w["venues"]
        assert v["available"] and v["week"] == "2026-11-09" and v["count"] == 2 and v["top"][0]["name"] == "UBS ATS"
        assert r["coverage"]["pct"] == pytest.approx(5e7 / 6e7 * 100)
        assert r["caveats"] and r["disclaimer"] and set(r["reasons"]) == set(DP.REASONS)

    def test_cached_and_refresh_floor(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc()
        svc.darkpool("AAPL")
        n = len(hz.posts)
        assert n == 4 and hz.vol_calls == 1                       # 日 + 暗池周 + 其他场外周 + 逐家
        svc.darkpool("AAPL")
        assert len(hz.posts) == n and hz.vol_calls == 1
        hz.t += 30
        svc.darkpool("AAPL", refresh=True)                        # 不足一分钟：刷新也不重取
        assert len(hz.posts) == n
        hz.t += 60
        svc.darkpool("AAPL", refresh=True)
        assert len(hz.posts) == 2 * n and hz.vol_calls == 2
        assert svc.stats["darkpool_fetches"] == 8 and svc.stats["darkpool_cache_hits"] >= 5

    def test_failure_cooldown_not_broken_by_refresh(self, tmp_path):
        hz = Harness(tmp_path)
        hz.fail = {"regShoDaily"}
        svc = hz.svc()
        r = svc.darkpool("AAPL")
        assert r["daily"]["failed"]["reason"] == "fetch_error" and r["daily"]["failed"]["reason_zh"]
        assert r["weekly"]["available"]                           # 一块失败不挡别的
        n = sum(1 for p in hz.posts if p[1] == "daily")
        hz.t += 120
        svc.darkpool("AAPL", refresh=True)
        assert sum(1 for p in hz.posts if p[1] == "daily") == n   # 冷却 300 秒内不发
        hz.t += 200
        hz.fail = set()
        r = svc.darkpool("AAPL")
        assert r["daily"]["failed"] is None and r["daily"]["available"]

    def test_failed_refresh_keeps_old_value_and_says_so(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc()
        svc.darkpool("AAPL")
        hz.t += 7 * 3600
        hz.fail = {DP.ATS}
        r = svc.darkpool("AAPL")
        assert r["weekly"]["available"] and r["weekly"]["failed"]["reason"] == "fetch_error"
        assert r["weekly"]["age_sec"] == 7 * 3600

    def test_headline_reads_each_take_their_own_latest_day(self, tmp_path):
        """第二轮检查：最新一天 Yahoo 没有成交量 ⇒ 场外占比的读数退到上一个能算的日子，卖空比例照用最新一天。"""
        hz = Harness(tmp_path)
        full = hz.volume

        def vol(sym):
            v, meta = full(sym)
            v["volume"].pop("2026-12-04")
            return v, meta
        hz.volume = vol
        d = hz.svc().darkpool("AAPL")["daily"]
        assert d["latest"]["date"] == "2026-12-04" and d["latest"]["offex_pct"] is None
        assert d["latest_offex"]["date"] == "2026-12-03" and d["latest_offex"]["offex_pct"] is not None
        assert d["avg_short_n"] == 19 and d["avg_offex_n"] == 18 and d["n_unusable"] == 1    # 夹具共 19 个交易日

    def test_week_without_venue_rows_is_not_called_unknown_symbol(self, tmp_path):
        hz = Harness(tmp_path)
        real = hz.post
        hz.post = lambda ds, body, t: ([], {}) if any(c["fieldValue"] == DP.ATS_FIRM for c in body["compareFilters"]) else real(ds, body, t)
        r = hz.svc().darkpool("AAPL")
        v = r["weekly"]["venues"]
        assert r["weekly"]["available"] and v["available"] is False
        assert v["failed"]["reason"] == "venues_empty" and "这只票的数据" not in v["failed"]["reason_zh"]

    def test_venue_mismatch_rejects_table(self, tmp_path):
        hz = Harness(tmp_path)
        hz.venue_total_delta = 5.0
        v = hz.svc().darkpool("AAPL")["weekly"]["venues"]
        assert v["available"] is False and v["reason"] == "venues_mismatch" and "top" not in v

    def test_class_share_spellings_reach_finra(self, tmp_path):
        hz = Harness(tmp_path)
        assert hz.svc().darkpool("brk-b")["symbol"] == "BRK.B"
        daily = [f for ds, typ, f in hz.posts if typ == "daily"]
        weekly = [f for ds, typ, f in hz.posts if typ != "daily"]
        assert daily[0]["securitiesInformationProcessorSymbolIdentifier"] == "BRK/B"
        assert all(f["issueSymbolIdentifier"] == "BRK.B" for f in weekly)

    def test_unknown_symbol_all_empty(self, tmp_path):
        hz = Harness(tmp_path)
        hz.post = lambda ds, body, t: ([], {})
        hz.volume = lambda s: (None, {"reason": "no_volume"})
        r = hz.svc().darkpool("ZZZZQ")
        assert r["available"] is False
        assert r["daily"]["failed"]["reason"] == "empty" and r["weekly"]["failed"]["reason"] == "empty"
        assert r["volume"]["failed"]["reason"] == "no_volume"

    def test_bad_symbol_demo_no_fetcher(self, tmp_path):
        hz = Harness(tmp_path)
        with pytest.raises(BadRequest):
            hz.svc().darkpool("12!")
        assert AlphaBotService(demo=True, state_dir=tmp_path / "d").darkpool("AAPL")["reason"] == "demo"
        svc = AlphaBotService(bars_fn=lambda t: {"available": False, "bars": []}, state_dir=tmp_path / "x")
        r = svc.darkpool("AAPL")
        assert r["available"] is False and r["reason"] == "no_fetcher"

    def test_nothing_written_to_state_dir(self, tmp_path):
        hz = Harness(tmp_path / "s")
        hz.svc().darkpool("AAPL")
        assert not (tmp_path / "s").exists() or not any((tmp_path / "s").rglob("*darkpool*"))
