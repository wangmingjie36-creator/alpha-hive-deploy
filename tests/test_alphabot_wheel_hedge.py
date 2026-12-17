"""Alpha Bot 接货页「期权对冲候选」（v0.45.876）的守卫。离线：取链函数一律注入。每组回答一句「谁会红」：

  · 敞口：持股 + 卖出 put / call 按 Delta 折合股数（卖 put 是正的、卖 call 是负的）；任一条折不出 ⇒ 合计不给（`TestExposure`）；
  · 结构：净付 / 到期盈亏 / 回本价 / 被叫走价与手算一致（`TestStructures`）；
  · 不裸卖：已有未到期 call 的持股不出含卖 call 的结构；没接货的 put 不出候选；修复型的卖出张数恰被持股 + 买入 call 盖住（`TestNoNakedCalls`）；
  · 只摆事实：没有推荐 / 排名 / 综合分键名，顺序固定（`TestFactsOnly`）；模块不读写文件、不联网（`TestPurity`）；
  · 服务端：每只票一份链、缓存与最小间隔、失败如实带原因、演示不读账本（`TestService`）；接线（`TestWiring`）。
"""
from __future__ import annotations

import ast
import copy
from pathlib import Path

import pytest

import sell_put_wheel as W
from alphabot import wheel_hedge as H
from alphabot.service import AlphaBotService
from tests.test_alphabot_wheel import STATIC, _state

ROOT = Path(__file__).resolve().parent.parent
AS_OF, EXP = "2026-12-15", "2027-02-13"          # 60 天


def _c(cp, k, bid, ask, delta=None, exp=EXP, oi=5000.0, sym=None):
    return {"symbol": sym or f"T{exp}{cp}{k}", "expiry": exp, "cp": cp, "strike": float(k), "bid": bid, "ask": ask,
            "iv": 0.6, "delta": delta, "oi": oi}


def _chain(contracts=None, spot=100.0, **kw):
    base = [_c("P", 92, 5.0, 5.2), _c("P", 75, 1.5, 1.6), _c("C", 100, 9.0, 9.2), _c("C", 117, 4.0, 4.1),
            _c("C", 130, 2.0, 2.1), _c("C", 135, 1.5, 1.6)]
    return {"underlying_price": spot, "as_of": AS_OF, "vintage_date": AS_OF, "session_live": True,
            "contracts": base if contracts is None else contracts, **kw}


def _lot(basis=128.0, call=None, n=100):
    return {"ticker": "T", "cycle": "T-1", "contracts": 1, "state": "shares", "put": None, "call": call,
            "shares": {"n": n, "assigned_price": 132.0, "basis": basis, "last_price": 100.0}}


def _by(c):
    return {s["id"]: s for s in c["structures"]}


def _pnl(s, pct):
    return next(g["pnl_usd"] for g in s["grid"] if g["spot_pct"] == pct)


class TestStructures:
    def test_hand_computed(self):
        c = H.lot_candidates(_lot(), _chain())
        assert (c["available"], c["expiry"], c["dte"], c["spot"]) == (True, EXP, 60, 100.0)
        s = _by(c)
        assert [s[k]["net_cost_usd"] for k in ("none", "put", "put_spread", "collar", "spread_collar", "repair")] == \
            pytest.approx([0.0, 520.0, 370.0, 320.0, 170.0, 120.0])
        # 跌 40%：股票 −4000；92 put +3200；75 put 卖出 −1500
        assert _pnl(s["none"], -40) == -4000.0
        assert _pnl(s["put"], -40) == pytest.approx(-4000 + 3200 - 520)
        assert _pnl(s["put_spread"], -40) == pytest.approx(-4000 + 3200 - 1500 - 370)
        assert _pnl(s["spread_collar"], -20) == pytest.approx(-2000 + 1200 - 170)
        # 涨 40%：领口在 130 被叫走；修复型 = +4000 + 4000 − 2×2300 − 120
        assert _pnl(s["collar"], 40) == pytest.approx(3000 - 320)
        assert _pnl(s["repair"], 40) == pytest.approx(4000 + 4000 - 2 * 2300 - 120)
        assert _pnl(s["put"], 40) == pytest.approx(4000 - 520), "买 put 不封顶"

    def test_breakeven_and_exit_vs_cost(self):
        s = _by(H.lot_candidates(_lot(basis=128.0), _chain()))
        assert s["none"]["breakeven_vs_cost"] == 128.0 and s["none"]["exit_price"] is None
        assert s["put"]["breakeven_vs_cost"] == pytest.approx(133.2)
        assert s["spread_collar"]["breakeven_vs_cost"] == pytest.approx(129.7)
        assert s["spread_collar"]["exit_vs_cost_usd"] == pytest.approx((130 - 1.7 - 128) * 100)
        # 领口净付 3.2：封顶 126.8 < 成本 128 ⇒ 回不了本，且要标出来
        assert s["collar"]["breakeven_vs_cost"] is None and "exit_below_cost" in s["collar"]["flags"]
        assert "exit_below_cost" not in s["spread_collar"]["flags"]
        # 修复型：S + (S − 100) − 1.2 = 128 ⇒ 114.6（在 117 之前回本）
        assert s["repair"]["breakeven_vs_cost"] == pytest.approx(114.6)
        assert s["repair"]["exit_price"] == pytest.approx(117 + 17 - 1.2)

    def test_already_above_cost(self):
        s = _by(H.lot_candidates(_lot(basis=90.0), _chain()))
        assert s["none"]["breakeven_vs_cost"] == 100.0

    def test_cost_call_is_never_below_cost_or_spot(self):
        c = H.lot_candidates(_lot(basis=131.0), _chain())
        assert [l["strike"] for l in _by(c)["collar"]["legs"]] == [92.0, 135.0]
        low = H.lot_candidates(_lot(basis=90.0), _chain(_chain()["contracts"] + [_c("C", 95, 12.0, 12.2)]))
        assert [l["strike"] for l in _by(low)["collar"]["legs"]] == [92.0, 100.0], "成本低于现价时底线是现价"

    def test_cost_call_too_far_is_unavailable(self):
        s = _by(H.lot_candidates(_lot(basis=110.0), _chain([x for x in _chain()["contracts"] if x["strike"] != 117])))
        assert s["collar"]["reason"] == "no_strike", "最近一档 130 比底线高出现价的 20%，不算「够近」"

    def test_unquoted_or_far_strikes_are_not_used(self):
        rows = [x for x in _chain()["contracts"] if x["strike"] != 92] + [_c("P", 92, 0.0, 5.2), _c("P", 85, 3.0, 3.1)]
        s = _by(H.lot_candidates(_lot(), _chain(rows)))
        assert s["put"]["available"] is False and s["put"]["reason"] == "no_strike"
        assert s["put"]["reason_zh"] == H.REASONS["no_strike"] and s["repair"]["available"] is True

    def test_liquidity_uses_the_ledgers_own_rule(self):
        rows = [dict(x, oi=W.CONFIG["min_oi"] - 1) if x["strike"] == 75 else x for x in _chain()["contracts"]]
        s = _by(H.lot_candidates(_lot(), _chain(rows)))
        assert "illiquid" in s["put_spread"]["flags"] and "illiquid" not in s["put"]["flags"]

    def test_downside_flag(self):
        s = _by(H.lot_candidates(_lot(), _chain()))
        assert "no_downside" in s["repair"]["flags"] and s["none"]["flags"] == []
        assert all("no_downside" not in s[k]["flags"] for k in ("put", "put_spread", "collar", "spread_collar"))


class TestExpiry:
    NEAR = "2027-02-12"       # 59 天

    def test_completeness_before_distance(self):
        thin = [dict(x, expiry="2027-02-13") for x in _chain()["contracts"] if x["cp"] == "P"]
        full = [dict(x, expiry="2027-03-05") for x in _chain()["contracts"]]
        assert H.lot_candidates(_lot(), _chain(thin + full))["expiry"] == "2027-03-05"

    def test_liquid_before_distance(self):
        thin = [dict(x, oi=3.0) for x in _chain()["contracts"]]
        full = [dict(x, expiry="2027-03-05") for x in _chain()["contracts"]]
        assert H.lot_candidates(_lot(), _chain(thin + full))["expiry"] == "2027-03-05"

    @pytest.mark.parametrize("exp, ok", [("2027-01-28", False), ("2027-01-29", True), ("2027-03-15", True), ("2027-03-16", False)])
    def test_window_edges(self, exp, ok):        # 44 / 45 / 90 / 91 天
        c = H.lot_candidates(_lot(), _chain([dict(x, expiry=exp) for x in _chain()["contracts"]]))
        assert c["available"] is ok and (ok or c["reason"] == "no_expiry")

    @pytest.mark.parametrize("day, flag", [("2027-02-13", "earnings_before_expiry"), ("2027-02-14", None),
                                           ("2026-11-17", "earnings_unknown"), (None, "earnings_unknown")])
    def test_earnings(self, day, flag):
        assert H.lot_candidates(_lot(), _chain(), day)["earnings_flag"] == flag, "过去的财报日不能当成「到期前没有财报」"


class TestNoNakedCalls:
    def test_held_call_blocks_every_structure_that_sells_calls(self):
        s = _by(H.lot_candidates(_lot(call={"symbol": "X", "strike": 140.0}), _chain()))
        sells = {sid for sid, _n, spec, _p in H.STRUCTURES if any(cp == "C" and q < 0 for cp, _k, q in spec)}
        assert sells == {"collar", "spread_collar", "repair"}
        for sid, row in s.items():
            assert row["available"] is (sid not in sells)
            assert row["reason"] == ("shares_already_covered" if sid in sells else None)

    def test_held_call_is_carried_to_the_page(self):
        """盈亏表不含已卖出的 call ⇒ 必须带出去给页面写明（否则上涨那几列偏高而没人知道）。"""
        c = H.lot_candidates(_lot(call={"symbol": "X", "strike": 162.5, "expiry": "2027-01-15"}), _chain())
        assert c["held_call"] == {"strike": 162.5, "expiry": "2027-01-15"}
        assert H.lot_candidates(_lot(), _chain())["held_call"] is None
        js = (STATIC / "pages" / "wheel_hedge.js").read_text(encoding="utf-8")
        assert "c.held_call" in js and "num(p.strike, 0)" not in js

    def test_every_spec_is_covered(self):
        for sid, _n, spec, _p in H.STRUCTURES:
            calls = sum(q for cp, _k, q in spec if cp == "C")
            assert calls >= -1, f"{sid}：每 100 股最多净卖 1 张 call"

    def test_unassigned_put_gets_no_candidates(self):
        st = _state()
        st["lots"] = [st["lots"][0]]
        d = H.build(st, {"AAA": (_chain(), None)})
        assert d["candidates"] == [] and [e["ticker"] for e in d["exposures"]] == ["AAA"]


    def test_uncovered_puts_are_named_next_to_the_candidates(self):
        """12-16 实况：NVDA 折合 195 股，而每种结构只管接来的 100 股——不写出来会被读成整只票都有保护。"""
        st, put = _state(), _state()["lots"][0]
        st["lots"] = [_lot(), dict(put, ticker="T")]
        ch = _chain(_chain()["contracts"] + [_c("P", 90, 1, 1.1, delta=-0.95, sym=put["put"]["symbol"])])
        assert H.build(st, {"T": (ch, None)})["candidates"][0]["unassigned_puts"] == {"n": 1, "share_equiv": 95.0}
        assert H.build(st, {"T": (_chain(), None)})["candidates"][0]["unassigned_puts"] == {"n": 1, "share_equiv": None}
        st["lots"] = [_lot()]
        assert H.build(st, {"T": (ch, None)})["candidates"][0]["unassigned_puts"] is None
        assert "unassigned_puts" in (STATIC / "pages" / "wheel_hedge.js").read_text(encoding="utf-8")


class TestExposure:
    def _lots(self):
        return _state()["lots"]

    def test_signs_and_dollars(self):
        put, held = self._lots()
        ch = _chain([_c("P", 90, 1, 1.1, delta=-0.4, sym="AAA270115P00090000"), _c("C", 55, 1, 1.1, delta=0.3, sym="BBB270115C00055000")])
        e = H.exposure([put, held], ch, 100000.0)
        assert [p["share_equiv"] for p in e["parts"]] == [40.0, 100.0, -30.0]
        assert (e["share_equiv"], e["usd"], e["pct_nav"], e["shock_usd"]) == (110.0, 11000.0, 11.0, -1100.0)

    def test_one_unknown_leg_voids_the_total(self):
        put, held = self._lots()
        e = H.exposure([put, held], _chain([_c("P", 90, 1, 1.1, sym="AAA270115P00090000")]), 100000.0)
        assert [p["reason"] for p in e["parts"]] == ["no_delta", None, "contract_missing"]
        assert e["share_equiv"] is None and e["usd"] is None and e["shock_usd"] is None

    def test_no_chain(self):
        e = H.exposure(self._lots(), None, 100000.0)
        assert e["parts"][0]["reason"] == "no_chain" and e["usd"] is None
        assert H.lot_candidates(_lot(), None)["reason"] == "no_chain"


class TestFactsOnly:
    def test_no_recommendation_keys_and_fixed_order(self):
        st = _state()
        st["lots"] = [_lot()]
        d = H.build(st, {"T": (_chain(), None)})
        keys = set()

        def walk(x):
            if isinstance(x, dict):
                keys.update(x)
                [walk(v) for v in x.values()]
            elif isinstance(x, list):
                [walk(v) for v in x]
        walk(d)
        assert not {k for k in keys if any(w in k.lower() for w in ("recommend", "best", "score", "rank", "winner"))}
        assert [s["id"] for s in d["candidates"][0]["structures"]] == [s[0] for s in H.STRUCTURES]

    def test_inputs_are_not_mutated(self):
        st, ch = _state(), _chain()
        st["lots"] = [_lot()]
        before = copy.deepcopy((st, ch))
        H.build(st, {"T": (ch, None)})
        assert (st, ch) == before

    def test_reason_codes_are_registered(self):
        tree = ast.parse((ROOT / "alphabot" / "wheel_hedge.py").read_text(encoding="utf-8"))
        used = {n.args[0].value for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "no" and isinstance(n.args[0], ast.Constant)}
        assert used and used <= set(H.REASONS)


class TestPurity:
    def test_imports_and_no_io(self):
        tree = ast.parse((ROOT / "alphabot" / "wheel_hedge.py").read_text(encoding="utf-8"))
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} \
            | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert mods == {"__future__", "datetime", "typing", "sell_put_wheel", "wheel_spreads"}
        used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "W"}
        assert used == {"CONFIG", "_liquid"}, "只借账本的流动性判据与常量，不碰它的读写入口"


class _Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def _svc(monkeypatch, fetch, clock=None, **kw):
    st = _state()
    st["lots"] = [_lot(), dict(_lot(), cycle="T-2"), st["lots"][0]]
    monkeypatch.setattr(W, "load_state", lambda: st)
    s = AlphaBotService(fetch_fn=fetch, bars_fn=lambda t: {"available": False, "bars": []}, clock=clock or _Clock(), **kw)
    monkeypatch.setattr(s, "_wheel_ledger", lambda: ("2026-12-15", {"T": {"earnings_date": "2027-02-10"}}, None))
    return s


class _Fetch:
    def __init__(self, fail=()):
        self.calls, self.fail = [], fail

    def __call__(self, t, *, as_of=None):
        self.calls.append(t)
        return (None, "payload_unavailable") if t in self.fail else (_chain(), None)


class TestService:
    def test_one_chain_per_ticker_cache_and_min_interval(self, monkeypatch):
        f, clk = _Fetch(), _Clock()
        s = _svc(monkeypatch, f, clk)
        d = s.wheel_hedge(); s.wheel_hedge()
        assert f.calls == ["T", "AAA"] and len(d["candidates"]) == 2
        assert d["candidates"][0]["earnings_flag"] == "earnings_before_expiry" and d["rules"] == s.wheel_hedge()["rules"]
        clk.t += s.WHEEL_HEDGE_MIN_SEC - 1
        s.wheel_hedge(force=True)
        assert len(f.calls) == 2, "重新拉取也有最小间隔"
        clk.t += 2
        s.wheel_hedge(force=True)
        assert len(f.calls) == 4

    def test_failure_is_reported_and_does_not_take_others_down(self, monkeypatch):
        f = _Fetch(fail=("T",))
        s = _svc(monkeypatch, f)
        d = s.wheel_hedge(); s.wheel_hedge()
        assert d["sources"]["T"] == {**d["sources"]["T"], "ok": False, "reason": "payload_unavailable"}
        assert d["sources"]["AAA"]["ok"] is True and d["candidates"][0]["reason"] == "no_chain"
        assert s.stats["wheel_hedge_failures"] == 1 and f.calls.count("T") == 1

    def test_failure_is_retried_sooner_than_success(self, monkeypatch):
        f, clk = _Fetch(fail=("T",)), _Clock()
        s = _svc(monkeypatch, f, clk)
        s.wheel_hedge()
        clk.t += s.WHEEL_HEDGE_FAIL_SEC + 1
        f.fail = ()
        d = s.wheel_hedge()
        assert f.calls == ["T", "AAA", "T"] and d["sources"]["T"]["ok"] is True, "只重取失败的那只"

    def test_raising_fetch(self, monkeypatch):
        def boom(t, *, as_of=None):
            raise RuntimeError("x")
        d = _svc(monkeypatch, boom).wheel_hedge()
        assert d["available"] and d["sources"]["T"]["reason"] == "exception:RuntimeError"

    def test_unreadable_earnings_is_unknown_not_none(self, monkeypatch):
        s = _svc(monkeypatch, _Fetch())

        def boom():
            raise OSError("x")
        monkeypatch.setattr(s, "_wheel_ledger", boom)
        assert s.wheel_hedge()["candidates"][0]["earnings_flag"] == "earnings_unknown"

    def test_unreadable_ledger(self, monkeypatch):
        s = _svc(monkeypatch, _Fetch())

        def boom():
            raise ValueError("bad")
        monkeypatch.setattr(W, "load_state", boom)
        d = s.wheel_hedge()
        assert d["available"] is False and "ValueError" in d["state_reason"]

    def test_demo_never_reads_the_ledger(self, monkeypatch):
        monkeypatch.setattr(W, "load_state", lambda: pytest.fail("演示模式读了账本"))
        assert AlphaBotService(demo=True).wheel_hedge()["state_reason"] == "demo"


class TestWiring:
    def test_route_page_and_help(self):
        page = (STATIC / "pages" / "wheel.js").read_text(encoding="utf-8")
        assert "renderWheelHedge(hedgeHost, alive)" in page and "liveHost, hedgeHost," in page
        js = (STATIC / "pages" / "wheel_hedge.js").read_text(encoding="utf-8")
        assert "/api/wheel/hedge" in js and "style=" not in js and "setTimeout" not in js and "setInterval" not in js
        assert 'Route("/api/wheel/hedge", wheel_hedge)' in (ROOT / "alphabot" / "server.py").read_text(encoding="utf-8")
        assert '"期权对冲候选"' in (STATIC / "pages" / "help.js").read_text(encoding="utf-8")
