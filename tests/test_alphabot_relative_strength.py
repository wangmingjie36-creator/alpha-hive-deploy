"""Alpha Bot 价格页相对 SPY 强弱线（v0.45.839）的守卫。全部离线：取数注入；时钟钉死。

每组回答一句「谁会红」：
  · 比值算对：起点 = 100、个股 +10% / SPY +5% ⇒ 104.76；区间收益与差（`TestMath`）；
  · 不悄悄补：两边按日期交集、单边日子只数窗口内的、还没收盘的那根丢掉并列出、坏值丢掉（`TestAlign`）；
  · 判不了 ≠ 画一条假线：SPY 自己 / 指数 / 一边没取到 / 太短（`TestUnavailable`）；
  · 服务：SPY 全部票共用一份缓存、失败不入缓存、限流带冷却、个股失败就不去取 SPY、注入函数抛了不拖垮（`TestService`）；
  · 纯度与接线（`TestPurityAndWiring`）。
"""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from alphabot import relative_strength as RS

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")


def _days(n: int, start: str = "2026-06-01"):
    d, out = date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _series(days, start_px, end_px):
    n = len(days) - 1
    return {d: start_px + (end_px - start_px) * i / n for i, d in enumerate(days)}


class TestMath:
    def test_start_is_100_and_ratio(self):
        ds = _days(30)
        s = _series(ds, 100.0, 110.0)
        b = _series(ds, 200.0, 210.0)
        out = RS.build(s, b, ticker="NVDA", last_completed=ds[-1])
        assert out["available"] and out["points"][0]["rs"] == 100.0
        assert out["points"][-1]["rs"] == pytest.approx(110 / 105 * 100, abs=1e-3)
        assert out["start"] == ds[0] and out["end"] == ds[-1] and out["n"] == 30

    def test_periods(self):
        ds = _days(80)
        s = {d: 100.0 + i for i, d in enumerate(ds)}
        b = {d: 100.0 for d in ds}
        per = RS.build(s, b, ticker="NVDA", last_completed=ds[-1])["periods"]
        assert [p["days"] for p in per] == [20, 60, 79] and per[-1]["whole"] is True
        p20 = per[0]
        assert p20["start"] == ds[-21]
        assert p20["stock_pct"] == pytest.approx((179 / 159 - 1) * 100, abs=0.01)
        assert p20["bench_pct"] == 0 and p20["diff_pp"] == p20["stock_pct"]

    def test_short_window_only_whole_period(self):
        ds = _days(25)
        per = RS.build(_series(ds, 1, 2), _series(ds, 1, 1.5), ticker="X", last_completed=ds[-1])["periods"]
        assert [p["days"] for p in per] == [20, 24]

    def test_split_free_adjusted_input_has_no_jump(self):
        """复权输入是连续的 ⇒ 线不跳（未复权会在拆股日掉 90%——这正是不用 K 线那份 Twelve Data 收盘的原因）。"""
        ds = _days(40)
        s = {d: 100.0 for d in ds}
        b = {d: 100.0 for d in ds}
        assert {p["rs"] for p in RS.build(s, b, ticker="X", last_completed=ds[-1])["points"]} == {100.0}
        unadj = {d: (100.0 if i < 20 else 10.0) for i, d in enumerate(ds)}
        assert RS.build(unadj, b, ticker="X", last_completed=ds[-1])["points"][-1]["rs"] == 10.0


class TestAlign:
    def test_intersection_and_gaps_counted_inside_window_only(self):
        ds = _days(140)
        s = {d: 10.0 for d in ds}
        b = {d: 20.0 for d in ds}
        del b[ds[-5]]                 # 窗口内 SPY 缺一天
        del s[ds[-7]]                 # 窗口内个股缺一天
        del b[ds[0]]                  # 窗口外（被 120 截掉）——不该算
        out = RS.build(s, b, ticker="X", last_completed=ds[-1])
        assert out["n"] == RS.RULES["max_points"]
        assert out["counts"]["stock_only"] == [ds[-5]] and out["counts"]["bench_only"] == [ds[-7]]
        assert ds[-5] not in {p["date"] for p in out["points"]}

    def test_forming_bar_dropped_and_listed(self):
        ds = _days(30)
        s, b = _series(ds, 1, 2), _series(ds, 1, 1)
        out = RS.build(s, b, ticker="X", last_completed=ds[-2])
        assert out["end"] == ds[-2] and out["counts"]["forming_dropped"] == [ds[-1]]

    def test_bad_values_dropped(self):
        ds = _days(30)
        s = _series(ds, 1, 2)
        s[ds[3]] = float("nan")
        s[ds[4]] = 0.0
        b = _series(ds, 1, 1)
        out = RS.build(s, b, ticker="X", last_completed=ds[-1])
        assert out["n"] == 28 and out["counts"]["bench_only"] == [ds[3], ds[4]]


class TestUnavailable:
    @pytest.mark.parametrize("ticker,stock,bench,reason", [
        ("SPY", None, None, "is_bench"), ("_SPX", None, None, "index_not_supported"),
        ("NVDA", None, {"2026-06-01": 1.0}, "stock_unavailable"), ("NVDA", {"2026-06-01": 1.0}, None, "bench_unavailable"),
    ])
    def test_reasons(self, ticker, stock, bench, reason):
        out = RS.build(stock, bench, ticker=ticker, last_completed="2026-12-01")
        assert out["available"] is False and out["reason"] == reason and reason in out["reasons"]

    def test_too_short(self):
        ds = _days(RS.RULES["min_points"] - 1)
        out = RS.build(_series(ds, 1, 2), _series(ds, 1, 1), ticker="X", last_completed=ds[-1])
        assert out["reason"] == "too_short" and out["n"] == len(ds)


def _svc(fetch, now=datetime(2026, 12, 1, 18, 0, tzinfo=ET), demo=False, tmp=None):
    from alphabot.service import AlphaBotService
    return AlphaBotService(rs_fetch_fn=fetch, now_fn=lambda: now, demo=demo, state_dir=tmp)


class TestService:
    def _fetch(self, calls, fail=None):
        ds = _days(200, "2026-05-01")
        ds = [d for d in ds if d <= "2026-12-01"]

        def fetch(sym):
            calls.append(sym)
            if fail and sym in fail:
                return None, fail[sym]
            return {d: (100.0 + i if sym != "SPY" else 400.0) for i, d in enumerate(ds)}, {"reason": None}
        return fetch

    def test_spy_shared_across_tickers_and_cached(self, tmp_path):
        calls = []
        svc = _svc(self._fetch(calls), tmp=tmp_path)
        a = svc.relative_strength("nvda")
        svc.relative_strength("AMD")
        svc.relative_strength("NVDA")
        assert a["available"] and a["end"] == "2026-12-01"
        assert calls == ["NVDA", "SPY", "AMD"]

    def test_intraday_fetch_is_not_reused_after_the_close(self, tmp_path):
        """二次检查实测：上午取的那份里今天那根是盘中价（当时丢掉、算「还在走」）；收盘后今天算「已收盘」了，
        若沿用上午的缓存，盘中价就被当成收盘画到线尾、算进区间收益。收盘后必须重取（个股与 SPY 都要）。"""
        from alphabot.service import AlphaBotService
        clock = {"now": datetime(2026, 12, 1, 10, 0, tzinfo=ET), "last": 50.0}
        calls = []
        ds = [d for d in _days(200, "2026-05-01") if d <= "2026-12-01"]

        def fetch(sym):
            calls.append(sym)
            r = {d: 100.0 for d in ds}
            if sym != "SPY":
                r["2026-12-01"] = clock["last"]
            return r, {"reason": None}
        svc = AlphaBotService(rs_fetch_fn=fetch, now_fn=lambda: clock["now"], state_dir=tmp_path)
        am = svc.relative_strength("NVDA")
        assert am["end"] == "2026-11-30"
        clock.update(now=datetime(2026, 12, 1, 17, 0, tzinfo=ET), last=100.0)
        pm = svc.relative_strength("NVDA")
        assert calls == ["NVDA", "SPY", "NVDA", "SPY"]
        assert pm["end"] == "2026-12-01" and pm["points"][-1]["rs"] == 100.0
        svc.relative_strength("NVDA")
        assert len(calls) == 4                                       # 收盘后那份照常缓存

    def test_completed_session_cut(self, tmp_path):
        calls = []
        svc = _svc(self._fetch(calls), now=datetime(2026, 12, 1, 11, 0, tzinfo=ET), tmp=tmp_path)
        out = svc.relative_strength("NVDA")
        assert out["end"] == "2026-11-30" and out["counts"]["forming_dropped"] == ["2026-12-01"]

    def test_failure_not_cached_and_rate_limit_surfaced(self, tmp_path):
        calls = []
        svc = _svc(self._fetch(calls, fail={"SPY": {"reason": "rate_limited", "retry_after_sec": 90}}), tmp=tmp_path)
        out = svc.relative_strength("NVDA")
        assert out["reason"] == "rate_limited" and out["retry_after_sec"] == 90 and svc.stats["rs_failures"] == 1
        svc.relative_strength("NVDA")
        assert calls == ["NVDA", "SPY", "SPY"], "失败的 SPY 不入缓存；成功的 NVDA 用缓存"

    def test_stock_failure_skips_bench(self, tmp_path):
        calls = []
        svc = _svc(self._fetch(calls, fail={"NVDA": {"reason": "empty"}}), tmp=tmp_path)
        out = svc.relative_strength("NVDA")
        assert out["reason"] == "stock_unavailable" and out["fetch_reason"] == "empty" and calls == ["NVDA"]

    def test_raising_fetch_is_isolated(self, tmp_path):
        def boom(sym):
            raise RuntimeError("x")
        out = _svc(boom, tmp=tmp_path).relative_strength("NVDA")
        assert out["available"] is False and out["fetch_reason"] == "exception:RuntimeError"

    def test_no_fetch_for_spy_index_demo(self, tmp_path):
        calls = []
        svc = _svc(self._fetch(calls), tmp=tmp_path)
        assert svc.relative_strength("SPY")["reason"] == "is_bench"
        assert svc.relative_strength("SPX")["reason"] == "index_not_supported"
        assert calls == []
        from alphabot.service import AlphaBotService
        demo = AlphaBotService(demo=True, state_dir=tmp_path / "d")
        assert demo.relative_strength("NVDA")["reason"] == "demo"

    def test_api(self, tmp_path):
        from starlette.testclient import TestClient
        from alphabot.server import create_app
        calls = []
        c = TestClient(create_app(_svc(self._fetch(calls), tmp=tmp_path), port=8765), base_url="http://127.0.0.1:8765")
        r = c.get("/api/relative-strength/NVDA").json()
        assert r["available"] and r["bench"] == "SPY" and len(r["points"]) == r["n"]


class TestFetch:
    def test_fetch_closes_uses_adjusted_history_and_reports_errors(self, monkeypatch):
        import pandas as pd
        seen = {}

        class T:
            def __init__(self, sym):
                seen["sym"] = sym

            def history(self, **kw):
                seen.update(kw)
                idx = pd.to_datetime(["2026-11-27", "2026-11-30"])
                return pd.DataFrame({"Close": [1.0, 2.0], "Open": [1, 2], "High": [1, 2], "Low": [1, 2], "Volume": [1, 1]}, index=idx)
        rows, info = RS.fetch_closes("NVDA", yf_module=type("M", (), {"Ticker": T}))
        assert rows == {"2026-11-27": 1.0, "2026-11-30": 2.0} and info == {"reason": None}
        assert seen["auto_adjust"] is True and seen["sym"] == "NVDA"

        class Bad:
            def __init__(self, sym):
                pass

            def history(self, **kw):
                raise ValueError("x")
        assert RS.fetch_closes("NVDA", yf_module=type("M", (), {"Ticker": Bad})) == (None, {"reason": "exception:ValueError"})


class TestPurityAndWiring:
    def test_pure_functions(self):
        tree = ast.parse((ROOT / "alphabot/relative_strength.py").read_text(encoding="utf-8"))
        pure = {"align", "period_returns", "build", "_pct"}
        found = set()
        for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in pure):
            found.add(fn.name)
            for n in ast.walk(fn):
                assert not isinstance(n, (ast.Import, ast.ImportFrom)), fn.name
                if isinstance(n, ast.Call):
                    name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                    assert name not in {"now", "today", "open", "read_text", "write_text", "history", "fetch_closes"}, (fn.name, name)
        assert found == pure

    def test_registered_and_wired(self):
        import yf_daily
        assert "alphabot_relative_strength" in yf_daily.SOURCES
        tk = (ROOT / "alphabot/static/pages/ticker.js").read_text(encoding="utf-8")
        assert 'import { rsPanel } from "./price_rs.js"' in tk and tk.count("rsPanel(rsBox, t, alive)") == 2
        js = (ROOT / "alphabot/static/pages/price_rs.js").read_text(encoding="utf-8")
        assert "/api/relative-strength/" in js and "n.beta" in js
        help_js = (ROOT / "alphabot/static/pages/help.js").read_text(encoding="utf-8")
        assert "相对 SPY 强弱" in help_js and "没扣 β" in help_js
        assert "relative_strength" in (ROOT / "alphabot/CLAUDE.md").read_text(encoding="utf-8")
        assert "β" in RS.NOTES["beta"] and "复权" in RS.NOTES["adjusted"]
