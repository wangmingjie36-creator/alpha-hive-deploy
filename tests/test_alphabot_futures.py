"""Alpha Bot「期指」页（v0.45.856）：`alphabot/futures.py` 的纯函数 + `service.futures` 的缓存 / 基差 / 失败路径。

全部离线：取数函数一律注入（注入了日线而没给期指取数 ⇒ `no_fetcher`，测试里不许悄悄出网）。时刻一律注入。
数字取自 2026-12-03 实测：ES 15:59 那根 7414.0、SPX 收盘 7405.98 ⇒ 收盘基差 +8.02；16:00 那根是 7418.0（不该被选中）。
"""
from __future__ import annotations

import ast
import inspect
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphabot import futures as FU
from alphabot import synthetic as syn
from alphabot.service import AlphaBotService, BadRequest

ET = ZoneInfo("America/New_York")
REPO = Path(__file__).resolve().parents[1]


def _et(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=ET)


def _bar(s: str, close: float) -> dict:
    ts = int(_et(s).timestamp())
    return {"ts": ts, "et": s, "open": close, "high": close, "low": close, "close": close}


def _minutes(start: str, n: int, price: float, step: float = 0.0, skip=()) -> list:
    t0 = _et(start)
    out = []
    for i in range(n):
        s = (t0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M")
        if s not in skip:
            out.append(_bar(s, round(price + step * i, 4)))
    return out


# ── 分钟线 ─────────────────────────────────────────────────────────────────

class TestBarsFromHistory:
    def test_crosses_midnight_and_converts_to_et(self):
        idx = pd.DatetimeIndex(["2026-12-03 23:58", "2026-12-03 23:59", "2026-12-04 00:00"]).tz_localize(ET)
        idx = idx.tz_convert("America/Chicago")                    # 索引带别的时区也要显式换到美东
        df = pd.DataFrame({"Open": [1.0, 2, 3], "High": [1.0, 2, 3], "Low": [1.0, 2, 3], "Close": [1.0, 2, 3]}, index=idx)
        rows = FU.bars_from_history(df)
        assert [r["et"] for r in rows] == ["2026-12-03 23:58", "2026-12-03 23:59", "2026-12-04 00:00"]
        assert rows[0]["ts"] < rows[-1]["ts"]

    def test_bad_rows_skipped_and_naive_index_not_guessed(self):
        idx = pd.DatetimeIndex(["2026-12-03 10:00", "2026-12-03 10:01"]).tz_localize(ET)
        df = pd.DataFrame({"Open": [1.0, 0.0], "High": [1.0, 1], "Low": [1.0, 1], "Close": [1.0, 1]}, index=idx)
        assert len(FU.bars_from_history(df)) == 1
        naive = df.copy()
        naive.index = naive.index.tz_localize(None)
        assert FU.bars_from_history(naive) == []
        assert FU.bars_from_history(None) == []


class TestSession:
    def test_session_starts_at_previous_1800(self):
        assert FU.session_start(_et("2026-12-04 00:27")) == _et("2026-12-03 18:00")
        assert FU.session_start(_et("2026-12-03 18:00")) == _et("2026-12-03 18:00")
        assert FU.session_start(_et("2026-12-03 16:59")) == _et("2026-12-02 18:00")

    def test_weekend_slice_is_fridays_session(self):
        bars = _minutes("2026-12-03 17:50", 30, 100) + _minutes("2026-12-04 16:30", 29, 101)   # 周五 16:58 收尾
        sl = FU.session_slice(bars)
        assert sl[0]["et"] == "2026-12-03 18:00" and sl[-1]["et"] == "2026-12-04 16:58"

    def test_drop_forming_respects_delay(self):
        bars = _minutes("2026-12-04 00:00", 21, 100)              # 到 00:20
        now = _et("2026-12-04 00:30").timestamp()
        kept, dropped = FU.drop_forming(bars, now, 600)            # 此刻按 00:20 算 ⇒ 00:20 那根还没收完，00:19 刚收完
        assert kept[-1]["et"] == "2026-12-04 00:19" and dropped == 1


# ── 基差 ───────────────────────────────────────────────────────────────────

def _close_day_bars():
    fut = _minutes("2026-12-03 15:50", 30, 7410.0)
    for b in fut:
        if b["et"].endswith("15:59"):
            b["close"] = 7414.0
        if b["et"].endswith("16:00"):
            b["close"] = 7418.0
    cash = _minutes("2026-12-02 15:55", 6, 7402.0) + _minutes("2026-12-03 15:50", 11, 7405.0)
    cash[-1]["close"] = 7405.98                                     # 16:00 那根 = 官方收盘
    return fut, cash


class TestBasis:
    def test_close_basis_uses_the_minute_before_the_cash_close(self):
        fut, cash = _close_day_bars()
        cb = FU.close_basis(fut, cash)
        assert cb["reason"] is None and cb["cash_date"] == "2026-12-03" and cb["cash_et"] == "2026-12-03 16:00"
        assert cb["fut_et"] == "2026-12-03 15:59" and cb["basis"] == pytest.approx(8.02)

    def test_close_basis_falls_back_a_few_minutes_then_gives_up(self):
        fut, cash = _close_day_bars()
        fut2 = [b for b in fut if b["et"] != "2026-12-03 15:59"]
        assert FU.close_basis(fut2, cash)["fut_et"] == "2026-12-03 15:58"
        far = [b for b in fut if b["et"] >= "2026-12-03 16:00"]
        r = FU.close_basis(far, cash)
        assert r["reason"] == "no_fut_at_close" and r["cash_date"] == "2026-12-03"
        assert FU.close_basis(fut, [])["reason"] == "no_cash_close"

    def test_close_basis_before_date_picks_previous_session(self):
        fut = _minutes("2026-12-02 15:55", 10, 7400.0)
        _, cash = _close_day_bars()
        cb = FU.close_basis(fut, cash, before_date="2026-12-03")
        assert cb["cash_date"] == "2026-12-02" and cb["fut_et"] == "2026-12-02 15:59"

    def test_close_pending_until_futures_pass_the_close_minute(self):
        """收盘后十分钟内期货线（晚 10 分钟）还停在 15:5x：不许往前找几分钟把 15:5x 当收盘价（advisor 二次检查）。"""
        fut, cash = _close_day_bars()
        early = [b for b in fut if b["et"] <= "2026-12-03 15:55"]
        r = FU.close_basis(early, cash)
        assert r["reason"] == "close_pending" and "basis" not in r
        at_close = [b for b in fut if b["et"] <= "2026-12-03 16:00"]
        assert FU.close_basis(at_close, cash)["reason"] == "close_pending"
        assert FU.close_basis([b for b in fut if b["et"] <= "2026-12-03 16:01"], cash)["basis"] == pytest.approx(8.02)

    def test_delayed_index_feed_is_not_taken_as_the_close(self):
        """^RUT 自报晚 15 分钟：收盘后一刻钟内它的分钟线只到 15:4x。按日历收盘时刻核对，那一根不许当收盘价。"""
        fut, cash = _close_day_bars()
        rut = [b for b in cash if b["et"] <= "2026-12-03 15:55"]
        assert FU.close_basis(fut, rut)["reason"] is None              # 不核对时刻就会判错——这正是要堵的
        r = FU.close_basis(fut, rut, close_of=lambda d: "16:00")
        assert r["reason"] == "close_pending" and "basis" not in r
        assert FU.close_basis(fut, cash, close_of=lambda d: "16:00")["basis"] == pytest.approx(8.02)
        assert FU.close_basis(fut, cash, close_of=lambda d: None)["basis"] == pytest.approx(8.02)

    def test_forming_cut_zero_delay_is_not_missing(self):
        m = FU.RULES["forming_margin_sec"]
        assert FU.forming_cut_sec({"delay_min": 0.0}) == m
        assert FU.forming_cut_sec({"delay_min": 15.0}, default=0) == 900 + m
        assert FU.forming_cut_sec({}) == FU.RULES["default_delay_sec"] + m
        assert FU.forming_cut_sec(None, default=0) == m

    def test_early_close_is_read_from_the_data(self):
        cash = _minutes("2026-11-27 12:50", 11, 6000.0)            # 最后一根 13:00
        fut = _minutes("2026-11-27 12:50", 30, 6010.0)
        cb = FU.close_basis(fut, cash)
        assert cb["cash_et"] == "2026-11-27 13:00" and cb["fut_et"] == "2026-11-27 12:59"

    def test_live_basis_uses_latest_common_minute_not_latest_quote(self):
        fut = _minutes("2026-12-03 10:00", 10, 7420.0, step=1)     # 晚 10 分钟：只到 10:09
        cash = _minutes("2026-12-03 10:00", 20, 7410.0, step=1)    # 指数到 10:19
        lb = FU.live_basis(fut, cash, "2026-12-03")
        assert lb["et"] == "2026-12-03 10:09" and lb["basis"] == pytest.approx(10.0)
        assert FU.live_basis(fut, cash, "2026-12-04")["reason"] == "no_common_minute"

    def test_implied_cash(self):
        cb = {"reason": None, "basis": 8.02, "cash_close": 7405.98}
        ic = FU.implied_cash(7336.75, cb)
        assert ic["price"] == pytest.approx(7328.73) and ic["change_pct"] == pytest.approx(-1.043, abs=1e-3)
        assert FU.implied_cash(None, cb) == {} and FU.implied_cash(7000, {"reason": "no_bars"}) == {}


# ── 报价 / VIX ─────────────────────────────────────────────────────────────

def _yq(sym, price, prev, t, *, contract=None, expiry=None, state="REGULAR", qt="FUTURE", delay=10):
    return {"symbol": sym, "regularMarketPrice": price, "regularMarketPreviousClose": prev, "regularMarketTime": t,
            "marketState": state, "exchangeDataDelayedBy": delay, "quoteType": qt, "underlyingSymbol": contract,
            "expireIsoDate": expiry, "shortName": sym}


class TestQuotes:
    def test_quote_row_strips_exchange_suffix(self):
        r = FU.quote_row(_yq("ES=F", 7336.75, 7415.5, 1, contract="ESZ26.CME", expiry="2026-12-18T00:00:00Z"))
        assert r["contract"] == "ESZ26" and r["contract_symbol"] == "ESZ26.CME" and r["expiry"] == "2026-12-18"
        idx = FU.quote_row(_yq("^GSPC", 7405.98, 7401.26, 1, qt="INDEX", contract="X"))
        assert idx["contract"] is None and idx["contract_symbol"] is None

    @pytest.mark.parametrize("sym,raw,ok", [
        ("ES=F", "ESZ26.CME", True), ("YM=F", "YMH27.CBT", True), ("RTY=F", "RTYH27.CME", True), ("CL=F", "CLG27.NYM", True),
        ("ES=F", "ES.CME", False), ("ES=F", "ESZ26", False), ("ES=F", "NQZ26.CME", False), ("ES=F", "ESA26.CME", False), ("ES=F", None, False)])
    def test_only_a_dated_contract_of_the_same_root_counts(self, sym, raw, ok):
        r = FU.quote_row(_yq(sym, 1.0, 1.0, 1, contract=raw))
        assert (r["contract_symbol"], r["contract_raw"]) == (raw if ok else None, raw)

    def test_resolve_contract(self):
        def go(raw, exp, seen=None, today="2026-12-05", root="ES"):
            return FU.resolve_contract(FU.quote_row(_yq(f"{root}=F", 1.0, 1.0, 1, contract=raw, expiry=exp)), root, seen, today)
        assert go("ESZ26.CME", "2026-12-18T00:00:00Z") == ("ESZ26.CME", "quote")
        assert go("ES.CME", "2026-12-18T00:00:00Z") == ("ESZ26.CME", "expiry")
        assert go("YM.CBT", "2027-03-19T00:00:00Z", root="YM") == ("YMH27.CBT", "expiry")
        # 换月之后：按报价自己的到期日推到新合约，不拿上次那张（旧合约的收盘基差配新合约的价会错约 0.8%）
        assert go("ES.CME", "2027-03-19T00:00:00Z", {"symbol": "ESZ26.CME", "expiry": "2026-12-18"}, "2026-12-14") == ("ESH27.CME", "expiry")
        # 到期日也没有：离到期还远才沿用上次那张
        seen = {"symbol": "ESZ26.CME", "expiry": "2026-12-18"}
        assert go("ES.CME", None, seen, "2026-12-05") == ("ESZ26.CME", "last_seen")
        assert go("ES.CME", None, seen, "2026-12-09") == (None, None), "临近换月不猜"
        assert go("ES.CME", None) == (None, None) and FU.resolve_contract(None, "ES", seen, "2026-12-05") == (None, None)
        assert go("ES.CME", "2027-01-20T00:00:00Z") == (None, None), "不是季月：认不出就不推"
        assert go(None, "2026-12-18T00:00:00Z") == (None, None)
        # 报价写了到期日、只是推不出是哪张 ⇒ 说明它已经不是上次那张了，不许退回去用旧的
        early = "2026-12-01"
        for raw, exp in ((None, "2027-03-19T00:00:00Z"), ("ES.CME", "2027-01-20T00:00:00Z")):
            assert go(raw, exp, seen, early) == (None, None), (raw, exp)
        # 沿用的界限：离到期恰 10 天不用、11 天才用；上次那张已经过期更不用
        assert go("ES.CME", None, seen, "2026-12-08") == (None, None) and go("ES.CME", None, seen, "2026-12-07") == ("ESZ26.CME", "last_seen")
        assert go("ES.CME", None, seen, "2026-12-21") == (None, None)
        # 报价自己写的到期日已经过了：不拿它推
        assert go("ES.CME", "2026-12-18T00:00:00Z", None, "2026-12-21") == (None, None)

    def test_fetch_quotes_one_request_and_failures(self):
        class R:
            def __init__(self, code, js=None):
                self.status_code, self._js = code, js

            def json(self):
                return self._js
        calls = []

        class D:
            def __init__(self, resp):
                self.resp = resp

            def get(self, url, params=None, timeout=None):
                calls.append(params["symbols"])
                return self.resp
        ok = R(200, {"quoteResponse": {"result": [_yq("ES=F", 1.0, 1.0, 1)]}})
        out, meta = FU.fetch_quotes(FU.all_symbols(), yf_data=D(ok))
        assert meta["reason"] is None and "ES=F" in out and len(calls) == 1
        assert FU.fetch_quotes(["ES=F"], yf_data=D(R(429)))[1]["reason"] == "rate_limited"
        assert FU.fetch_quotes(["ES=F"], yf_data=D(R(500)))[1]["reason"] == "fetch_error"
        assert FU.fetch_quotes(["ES=F"], yf_data=D(R(200, {})))[1]["reason"] == "empty"

    def test_change_and_status(self):
        q = {"price": 101.0, "prev_close": 100.0, "time": 1000.0}
        assert FU.change(q) == (pytest.approx(1.0), pytest.approx(1.0))
        assert FU.change({"price": 1.0}) == (None, None)
        assert FU.quote_status(q, 1000 + 600)["live"] is True
        assert FU.quote_status(q, 1000 + FU.RULES["live_lag_max_sec"] + 1)["live"] is False


VX_JS = {"lastUpdate": "2026-12-03T23:34:35.008497-06:00", "data": [
    {"symbol": "VX/F7", "expiration": "01/20/2027", "last_price": 20.5, "prev_settlement": 19.9164, "volume": 2870, "prev_open_int": 95589},
    {"symbol": "VX49/Z6", "expiration": "12/09/2026", "last_price": 0.0, "prev_settlement": 19.0638, "volume": 0, "prev_open_int": 2},
    {"symbol": "VX/Z6", "expiration": "12/16/2026", "last_price": 19.95, "prev_settlement": 19.0638, "volume": 5274, "prev_open_int": 107854},
    {"symbol": "VX/Q7", "expiration": "08/18/2027", "last_price": 0.0, "prev_settlement": 21.875, "volume": 0, "prev_open_int": 106},
]}


class TestVX:
    def test_parse_keeps_monthlies_sorted_and_zero_is_missing(self):
        rows, meta = FU.parse_vx(VX_JS)
        assert [r["symbol"] for r in rows] == ["VX/Z6", "VX/F7", "VX/Q7"]
        assert rows[-1]["last"] is None and rows[-1]["change"] is None and rows[-1]["prev_settle"] == 21.875
        assert rows[0]["change"] == pytest.approx(0.8862, abs=1e-4)
        assert meta["n_weekly_skipped"] == 1 and meta["updated_et"].startswith("2026-12-04T00:34:35")

    def test_fetch_vx_paths(self):
        import json
        out, meta = FU.fetch_vx(lambda url: json.dumps(VX_JS).encode())
        assert meta["reason"] is None and len(out["rows"]) == 3
        assert FU.fetch_vx(lambda url: b'{"data": []}')[1]["reason"] == "vx_empty"
        assert FU.fetch_vx(lambda url: b"[]")[1]["reason"] == "vx_parse"

        def boom(url):
            raise OSError("x")
        assert FU.fetch_vx(boom)[1]["reason"] == "fetch_error"

    def test_term_shapes(self):
        rows, _ = FU.parse_vx(VX_JS)
        t = FU.vx_term(18.46, rows)
        assert t["m1"] == 19.95 and t["m1_minus_spot"] == pytest.approx(1.49) and t["shape"] == "contango"
        flat = FU.vx_term(None, [{"symbol": "a", "last": 20.0}, {"symbol": "b", "last": 20.1}])
        assert flat["shape"] == "flat" and "m1_minus_spot" not in flat
        back = FU.vx_term(None, [{"symbol": "a", "last": 25.0}, {"symbol": "b", "last": None, "prev_settle": 22.0}])
        assert back["shape"] == "backwardation" and back["m2_basis"] == "prev_settle"


# ── 登记与边界 ─────────────────────────────────────────────────────────────

class TestRegistry:
    def test_reason_codes_two_way(self):
        """模块与服务里写出来的每个原因码都登记了；登记表里每个码都有人用（双向对账）。"""
        src = inspect.getsource(FU) + (REPO / "alphabot" / "service.py").read_text(encoding="utf-8").split(
            "# ── 「期指」页（v0.45.856）", 1)[1].split("# ── 「资金」子页", 1)[0]
        used = set(re.findall(r'"reason":\s*"([a-z_]+)"', src)) | set(re.findall(r'fail\("([a-z_]+)"', src)) \
            | set(re.findall(r'\breason="([a-z_]+)"', src)) | set(re.findall(r'"reason"\] = "([a-z_]+)"', src)) \
            | set(re.findall(r'\{"reason": "([a-z_]+)"\}', src)) \
            | set(re.findall(r'or "([a-z_]+)"', src))
        used -= {"ES"}
        assert used and used <= set(FU.REASONS), used - set(FU.REASONS)
        assert set(FU.REASONS) <= used, set(FU.REASONS) - used

    def test_yf_daily_source_registered_and_literal(self):
        import yf_daily
        assert "alphabot_futures_minute" in yf_daily.SOURCES
        assert 'source="alphabot_futures_minute"' in inspect.getsource(FU)
        assert inspect.getsource(FU).count(".history(") == 1

    def test_does_not_import_scan_or_sell_modules(self):
        tree = ast.parse(inspect.getsource(FU))
        mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} \
            | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not mods & {"alphabot.sector_map", "vix_term_structure", "cboe_options", "sell_strike_selector"}, mods

    def test_nav_route_and_server(self):
        st = REPO / "alphabot" / "static"
        assert 'data-nav="futures"' in (st / "index.html").read_text(encoding="utf-8")
        assert 'page === "futures"' in (st / "app.js").read_text(encoding="utf-8")
        srv = (REPO / "alphabot" / "server.py").read_text(encoding="utf-8")
        assert 'Route("/api/futures"' in srv
        assert "@api\n    def futures(request)" in srv               # 没包 @api ⇒ 返回裸 dict，starlette 当场报错（开发时实测踩过）
        assert "setInterval" not in (st / "pages" / "futures.js").read_text(encoding="utf-8")


# ── 服务 ───────────────────────────────────────────────────────────────────

class Harness:
    def __init__(self, tmp_path, now: str):
        self.t = 1000.0
        self.now = _et(now)
        self.calls = {"quotes": 0, "bars": [], "vx": 0}
        self.quote_fail = None
        self.dir = tmp_path
        self.fut_price = 7336.75

    def quotes(self, syms):
        self.calls["quotes"] += 1
        if self.quote_fail:
            return None, dict(self.quote_fail)
        ts = self.now.timestamp() - 600
        cash_t = _et("2026-12-03 16:39").timestamp()
        out = {}
        for f in FU.INDEX_FUTURES:
            out[f["symbol"]] = FU.quote_row(_yq(f["symbol"], self.fut_price, 7415.5, ts,
                                                contract=f"{f['key']}Z26.CME", expiry="2026-12-18T00:00:00Z"))
            out[f["cash"]] = FU.quote_row(_yq(f["cash"], 7405.98, 7401.26, cash_t, qt="INDEX", state="POSTPOST", delay=0))
        for f in FU.OTHER_FUTURES:
            out[f["symbol"]] = FU.quote_row(_yq(f["symbol"], 80.0, 81.0, ts, contract=f"{f['key']}F27.NYM"))
        out["^VIX"] = FU.quote_row(_yq("^VIX", 18.46, 18.38, cash_t, qt="INDEX", delay=15))
        return out, {"reason": None}

    def bars(self, sym):
        self.calls["bars"].append(sym)
        fut, cash = _close_day_bars()
        cut = self.now.timestamp()                                  # 只给「此刻」之前的线（期货另晚 10 分钟）
        if sym.startswith("^"):
            rows = cash + _minutes("2026-12-04 09:30", 60, 7400.0)
            return [b for b in rows if b["ts"] < cut], {"reason": None}
        night = _minutes("2026-12-03 18:00", 15 * 60 + 30, 7380.0)
        rows = fut + night + _minutes("2026-12-04 09:30", 50, 7408.0)
        return [b for b in rows if b["ts"] < cut - 600], {"reason": None}

    def vx(self):
        self.calls["vx"] += 1
        rows, meta = FU.parse_vx(VX_JS)
        return {"rows": rows, **meta}, {"reason": None}

    def svc(self, **kw):
        return AlphaBotService(bars_fn=lambda t: {"available": True, "source": "demo", "bars": syn.demo_bars(t, "2026-09-01")},
                               state_dir=self.dir, clock=lambda: self.t, now_fn=lambda: self.now,
                               futures_quotes_fn=self.quotes, futures_bars_fn=self.bars, futures_vx_fn=self.vx, **kw)


class CloseHarness(Harness):
    """现货收盘前后：指数分钟线按「此刻」截，期货线另晚 10 分钟。"""

    def bars(self, sym):
        self.calls["bars"].append(sym)
        cut = self.now.timestamp()
        if sym.startswith("^"):
            rows = _minutes("2026-12-03 15:00", 61, 7405.0)
            rows[-1]["close"] = 7405.98
        else:
            rows = _minutes("2026-12-03 15:00", 120, 7413.0)
            for b in rows:
                if b["et"].endswith("15:59"):
                    b["close"] = 7414.0
            cut -= 600
        return [b for b in rows if b["ts"] < cut], {"reason": None}


class TestService:
    def test_page_open_across_the_close_never_freezes_a_pre_close_basis(self, tmp_path):
        hz = CloseHarness(tmp_path, "2026-12-03 15:58")
        svc = hz.svc()
        r = svc.futures("ES")                                       # 盘中：指数线取到 15:57
        assert r["session"]["live"] is True
        hz.now, hz.t = _et("2026-12-03 16:05"), hz.t + 7 * 60
        r = svc.futures("ES")
        es = next(x for x in r["index"] if x["key"] == "ES")
        assert es["basis"]["reason"] == "close_pending" and not es["implied_cash"]
        assert not svc._fut_close_basis                             # 判不了的不许冻结
        hz.now, hz.t = _et("2026-12-03 16:15"), hz.t + 10 * 60      # 期货线走过 16:00 了
        r = svc.futures("ES")
        for x in r["index"]:
            assert x["basis"]["basis"] == pytest.approx(8.02), (x["key"], x["basis"])
            assert x["basis"]["fut_et"] == "2026-12-03 15:59" and x["basis"]["cash_et"] == "2026-12-03 16:00"

    def test_index_bars_fetched_before_the_close_are_refetched(self, tmp_path):
        """收盘前取的指数线还在缓存期内（没选中的三对盘中 5 分钟缓存、闲时 30 分钟）：下一次在 16:12 打开，期货线已走过
        收盘，若沿用缓存，最后一根 15:57 会被当成收盘价并冻结一整晚。"""
        hz = CloseHarness(tmp_path, "2026-12-03 15:58")
        svc = hz.svc()
        svc.futures("ES")
        for when in ("2026-12-03 16:12", "2026-12-03 16:14", "2026-12-03 16:16"):
            hz.now, hz.t = _et(when), hz.t + 120
            r = svc.futures("ES")
            for x in r["index"]:                                    # 判不了可以，判错不行
                b = x["basis"]
                assert b["reason"] == "close_pending" or (b["cash_et"] == "2026-12-03 16:00"
                                                          and b["basis"] == pytest.approx(8.02)), (when, x["key"], b)
        assert all(x["basis"].get("basis") == pytest.approx(8.02) for x in r["index"]), [x["basis"] for x in r["index"]]

    def test_pending_gives_up_after_a_while_instead_of_refetching_all_night(self, tmp_path):
        """指数线一直没有收盘那一分钟（源出了问题）：45 分钟后改报 close_unconfirmed、回到闲时间隔。"""
        hz = CloseHarness(tmp_path, "2026-12-03 16:05")
        real = hz.bars

        def no_close_bar(sym):
            rows, meta = real(sym)
            return ([b for b in rows if b["et"] < "2026-12-03 16:00"] if sym.startswith("^") else rows), meta
        hz.bars = no_close_bar
        svc = hz.svc()
        assert svc.futures("ES")["index"][1]["basis"]["reason"] == "close_pending"
        hz.now, hz.t = _et("2026-12-03 16:50"), hz.t + 45 * 60
        r = svc.futures("ES")
        assert {x["basis"]["reason"] for x in r["index"]} == {"close_unconfirmed"}
        n = len(hz.calls["bars"])
        hz.now, hz.t = _et("2026-12-03 16:52"), hz.t + 120
        svc.futures("ES")
        assert hz.calls["bars"][n:] in ([], ["ESZ26.CME"])          # 不再每分钟重取（选中那只画图按自己的间隔）

    def test_live_basis_skips_the_forming_futures_minute(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 10:30")
        real = hz.bars

        def with_partial(sym):
            rows, meta = real(sym)
            if not sym.startswith("^"):
                rows = rows + [_bar("2026-12-04 10:20", 9999.0)]     # 正在走的那一分钟（晚 10 分钟 + 余量之内）
            return rows, meta
        hz.bars = with_partial
        r = hz.svc().futures("ES")
        for x in r["index"]:
            # 此刻 10:30、晚 10 分钟 + 60 秒余量 ⇒ 10:19 那根也还不算收完
            assert x["basis"]["et"] == "2026-12-04 10:18" and x["basis"]["basis"] == pytest.approx(8.0)
        assert all(p["close"] != 9999.0 for p in r["chart"]["points"])

    def test_selected_bars_slow_down_when_futures_are_halted(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-05 12:00")                  # 周六：期货最后成交是周五
        hz.now_quote = _et("2026-12-04 16:59").timestamp()
        real = hz.quotes

        def stale(syms):
            out, meta = real(syms)
            for f in FU.INDEX_FUTURES:
                out[f["symbol"]]["time"] = hz.now_quote
            return out, meta
        hz.quotes = stale
        svc = hz.svc()
        svc.futures("ES")
        n = hz.calls["bars"].count("ESZ26.CME")
        hz.t += FU.RULES["bars_ttl_selected_sec"] + 1
        svc.futures("ES")
        assert n == 1 and hz.calls["bars"].count("ESZ26.CME") == 1  # 休市时选中那只也按闲时间隔


    def test_overnight_close_basis_and_implied_cash(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        svc = hz.svc()
        r = svc.futures("ES")
        assert r["available"] and r["session"]["live"] is False and r["selected"] == "ES"
        es = next(x for x in r["index"] if x["key"] == "ES")
        assert es["basis"]["mode"] == "close" and es["basis"]["basis"] == pytest.approx(8.02)
        assert es["implied_cash"]["change_pct"] == pytest.approx(-1.043, abs=1e-3)
        assert es["quote"]["contract"] == "ESZ26" and es["quote"]["days_to_expiry"] == 14 and es["quote"]["live"] is True
        ch = r["chart"]
        assert ch["key"] == "ES" and ch["session_start_et"] == "2026-12-03 18:00"
        assert ch["ref"]["price"] == 7414.0 and ch["ref"]["cash_date"] == "2026-12-03"
        assert ch["points"][-1]["et"] <= "2026-12-04 00:29"          # 晚 10 分钟 + 没收完的那根不画
        assert r["vix"]["reason"] is None and r["vix"]["term"]["shape"] == "contango"
        assert {o["key"] for o in r["others"]} == {"CL", "GC", "ZN"}
        assert r["vix_reads"]["contango"]["zh"]

    @staticmethod
    def _undated(hz, expiry):
        """2026-12-04 收盘后到 12-06 实际发生过的形状：四只的合约都写成不带月份的 `ES.CME`。"""
        real = hz.quotes

        def odd(syms):
            out, meta = real(syms)
            for f in FU.INDEX_FUTURES:
                q = _yq(f["symbol"], hz.fut_price, 7415.5, out[f["symbol"]]["time"], contract=f"{f['key']}.CME", expiry=expiry)
                out[f["symbol"]] = FU.quote_row(q)
            return out, meta
        return odd

    def test_undated_contract_is_worked_out_from_the_expiry(self, tmp_path, caplog):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        hz.quotes = self._undated(hz, "2026-12-18T00:00:00Z")
        svc = hz.svc()
        r = svc.futures("ES")
        es = next(x for x in r["index"] if x["key"] == "ES")
        assert es["quote"]["contract"] == "ESZ26" and es["quote"]["contract_from"] == "expiry"
        assert es["basis"]["basis"] == pytest.approx(8.02) and es["implied_cash"] and r["chart"]["points"], "此前四对整页空着"
        assert "ES.CME" not in hz.calls["bars"], "不带月份的代码取不到分钟线，别拿去请求"
        assert svc.stats["futures_contract_odd"] == 4
        svc.futures("ES")
        assert sum("合约写法认不出" in m for m in caplog.messages) == 4, "同一种写法每只只记一次日志"

    def test_undated_without_expiry_reuses_the_last_seen_contract(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        svc = hz.svc()
        svc.futures("ES")                                   # 先见过一次正常的
        svc.futures_quotes_fn = self._undated(hz, None)
        hz.t += FU.RULES["quote_ttl_live_sec"] + 1
        es = next(x for x in svc.futures("ES")["index"] if x["key"] == "ES")
        assert (es["quote"]["contract"], es["quote"]["contract_from"]) == ("ESZ26", "last_seen") and es["basis"]["basis"] == pytest.approx(8.02)

    def test_undated_and_nothing_to_go_on_says_so_and_asks_nothing(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        hz.quotes = self._undated(hz, None)
        es = next(x for x in hz.svc().futures("ES")["index"] if x["key"] == "ES")
        assert es["basis"]["reason"] == "no_contract" and es["quote"]["contract"] is None
        assert not [b for b in hz.calls["bars"] if not b.startswith("^")], "没有可用合约就不发注定失败的请求"

    def test_the_chart_gives_the_same_reason_as_the_table(self, tmp_path):
        """没去取和没取到是两回事：走势图原先写「没取到分钟线」，像是重试会好。"""
        hz = Harness(tmp_path, "2026-12-04 00:40")
        real = hz.quotes
        hz.quotes = self._undated(hz, None)
        ch = hz.svc().futures("ES")["chart"]
        assert ch["reason"] == "no_contract" and ch["points"] == []
        hz2 = Harness(tmp_path, "2026-12-04 00:40")
        hz2.bars = lambda sym: ([], {"reason": "x"})
        assert real and hz2.svc().futures("ES")["chart"]["reason"] == "no_bars"

    def test_close_basis_is_computed_once_per_day(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        svc = hz.svc()
        svc.futures("ES")
        n1 = len(hz.calls["bars"])
        assert n1 == 8                                              # 四对各取一次
        hz.t += FU.RULES["bars_ttl_idle_sec"] + 1
        svc.futures("ES")
        # 收盘基差已定：只有选中那只的期货（画图）再取
        assert hz.calls["bars"][n1:] == ["ESZ26.CME"]

    def test_quotes_cached_and_refresh_floor(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        svc = hz.svc()
        svc.futures()
        svc.futures()
        assert hz.calls["quotes"] == 1
        hz.t += FU.RULES["quote_fail_ttl_sec"] - 1
        svc.futures(refresh=True)
        assert hz.calls["quotes"] == 1                              # 「刷新」也不比一分钟更勤
        hz.t += 2
        svc.futures(refresh=True)
        assert hz.calls["quotes"] == 2

    def test_live_session_uses_same_minute_bars(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 10:30")
        r = hz.svc().futures("NQ")
        assert r["session"]["live"] is True
        nq = next(x for x in r["index"] if x["key"] == "NQ")
        assert nq["basis"]["mode"] == "live" and nq["basis"]["et"] == "2026-12-04 10:18"
        assert nq["basis"]["basis"] == pytest.approx(8.0)
        assert "implied_cash" not in nq
        assert r["chart"]["ref"]["cash_date"] == "2026-12-03"     # 盘中的虚线 = 上一场现货收盘时的期货价

    def test_rate_limited_quotes_without_cache(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        hz.quote_fail = {"reason": "rate_limited", "retry_after_sec": 90}
        svc = hz.svc()
        r = svc.futures()
        assert r["available"] is False and r["reason"] == "rate_limited" and r["reason_zh"]
        svc.futures()
        assert hz.calls["quotes"] == 1                              # 冷却期内不再发

    def test_stale_quotes_kept_when_refresh_fails(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        svc = hz.svc()
        svc.futures()
        hz.quote_fail = {"reason": "fetch_error"}
        hz.t += FU.RULES["quote_ttl_live_sec"] + 1
        r = svc.futures()
        assert r["available"] and r["quotes"]["refresh_failed"]["reason"] == "fetch_error"
        assert r["quotes"]["age_sec"] == FU.RULES["quote_ttl_live_sec"] + 1

    def test_bad_key_demo_and_no_fetcher(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        with pytest.raises(BadRequest):
            hz.svc().futures("XX")
        assert AlphaBotService(demo=True, state_dir=tmp_path / "d").futures()["reason"] == "demo"
        svc = AlphaBotService(bars_fn=lambda t: {"available": False, "bars": []}, state_dir=tmp_path / "x")
        r = svc.futures()
        assert r["available"] is False and r["reason"] == "no_fetcher"

    def test_vx_failure_does_not_block_page(self, tmp_path):
        hz = Harness(tmp_path, "2026-12-04 00:40")
        hz.vx = lambda: (None, {"reason": "vx_empty"})
        r = hz.svc().futures()
        assert r["available"] and r["vix"]["reason"] == "vx_empty" and r["vix"]["reason_zh"]
        assert r["vix"]["spot"]["price"] == 18.46
