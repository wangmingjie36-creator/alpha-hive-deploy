"""接货账本的对冲与牛市价差（v0.45.877，规则 v7）的守卫。离线：期权链 / 收盘 / RV 一律注入，账本在 tmp。

谁会红：选结构不按「预算内亏得最少」；预算 / 年度上限 / 趋势 / 价格门槛失效；价差腿漏进 90% 买回、接货或 put 担保；
现金、净值、结算的手算数字对不上；同日重跑重复开；盘中以外的报价被拿来开仓；旧账本（没有 spreads.jsonl）读不了。
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

import ledger_io
import sell_put_wheel as W
import wheel_spreads as SP
from alphabot import wheel as WH
from alphabot import wheel_hedge as WHG

D0 = "2026-12-16"
PROD = dict(SP.CONFIG)


def day(n, base=D0):
    return (date.fromisoformat(base) + timedelta(days=n)).isoformat()


HEDGE_EXP, BP_EXP = day(65), day(40)      # 2027-02-19 周五 / 01-25 周一（到期日须是交易日，结算场次才对得上）


def opt(cp, strike, bid, ask, exp, oi=500, iv=0.5):
    return {"symbol": f"AAA{exp[2:].replace('-', '')}{cp}{int(strike * 1000):08d}", "expiry": exp, "cp": cp, "strike": float(strike),
            "bid": bid, "ask": ask, "oi": oi, "iv": iv, "delta": 0.3 if cp == "C" else -0.3}


# 现价 100：对冲买 92P @3.0、价差再卖 75P @1.0；牛市 put 价差 92/82；牛市 call 价差 100/117
HEDGE = [opt("P", 92, 2.9, 3.0, HEDGE_EXP), opt("P", 75, 1.0, 1.05, HEDGE_EXP)]
BULL_PUT = [opt("P", 92, 4.0, 4.1, BP_EXP), opt("P", 82, 1.9, 2.0, BP_EXP)]
BULL_CALL = [opt("C", 100, 5.8, 6.0, HEDGE_EXP), opt("C", 117, 1.0, 1.05, HEDGE_EXP)]


def live(contracts, spot=100.0, as_of=D0, **kw):
    return {"underlying_price": spot, "contracts": contracts, "session_live": True, "vintage_date": as_of,
            "payload_last_trade_time": f"{as_of}T15:15:00", **kw}


def rv(close=105.0, sma=100.0):
    return lambda tk, as_of: (50.0, {"close": close, "sma": sma, "end": day(-1, as_of)})


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    c = {**W.CONFIG, "universe": [], "accept_price": {"AAA": None}, "total_cap_pct": 60.0, "spread_kinds": SP.KINDS}
    monkeypatch.setattr(W, "CONFIG", c)
    return c


def seed_shares(n=100, assigned=120.0, cash=80_000.0, put=None):
    p = W._paths()
    p["dir"].mkdir(parents=True, exist_ok=True)
    meta = {**W._load_meta(), "cash": cash, "starting_date": day(-30)}
    ledger_io.write_json(p["meta"], meta)
    ledger_io.write_jsonl(p["lots"], [{"ticker": "AAA", "state": "shares", "cycle": "AAA-old", "contracts": n // 100,
                                       "opened_on": day(-30), "premiums": 2.0, "put": None, "call": None,
                                       "shares": {"n": n, "assigned_price": assigned, "assigned_on": day(-2), "basis": assigned - 2}}])


def run(as_of, contracts=(), phase="open", closes=None, rv_fn=None, ch=None, spot=100.0):
    ch = ch if ch is not None else live(list(contracts), spot, as_of)
    return W.run_for_date(as_of, contracts_fn=lambda tk, d: (ch, None), rv_fn=rv_fn or rv(), phase=phase,
                          closes_fn=lambda tk, d, as_of=None: {"price": (closes or {}).get(d), "session": d, "source": "t",
                                                               "reason": None if (closes or {}).get(d) else "bars_unavailable"})


def reasons(r, leg):
    return [s["reason"] for s in r["skipped"] if s["leg"] == leg]


class TestPayoff:
    def test_bear_put_spread_by_hand(self):
        legs = [SP._leg(HEDGE[0], 1), SP._leg(HEDGE[1], -1)]
        assert SP.net_cost(legs) == pytest.approx(2.0)                          # 买 ask 3.0 − 卖 bid 1.0
        assert [SP.value_at(legs, s) for s in (100, 92, 80, 75, 50)] == [0, 0, 12, 17, 17]
        assert SP.max_loss(legs) == pytest.approx(2.0)

    def test_bull_spreads_by_hand(self):
        bp = [SP._leg(BULL_PUT[1], 1), SP._leg(BULL_PUT[0], -1)]
        assert SP.net_cost(bp) == pytest.approx(-2.0) and SP.max_loss(bp) == pytest.approx(8.0)
        assert SP.collateral_usd({"legs": bp, "contracts": 2}) == pytest.approx(2000)
        bc = [SP._leg(BULL_CALL[0], 1), SP._leg(BULL_CALL[1], -1)]
        assert SP.max_loss(bc) == pytest.approx(5.0) and SP.value_at(bc, 130) == 17
        assert SP.collateral_usd({"legs": bc, "contracts": 2}) == 0


class TestPickHedge:
    def pick(self, contracts=HEDGE, room=None):
        return SP.pick_hedge(contracts, 100.0, D0, W._liquid, year_room=room)

    def test_within_budget_the_smaller_average_loss_wins(self):
        """手算平均（跌 10/20/30/40%）：买 put = −11 全程；价差 = (−10−20−30−40 + 2+12+17+17)/4 − 2 = −15 ⇒ 买 put 赢。"""
        c, why, info = self.pick()
        assert why is None and c["structure"] == "put"
        assert {x["structure"]: x["avg_down_pnl"] for x in info["considered"]} == {"put": -11.0, "put_spread": -15.0}

    def test_over_budget_put_loses_to_the_spread(self):
        dear = [opt("P", 92, 5.9, 6.0, HEDGE_EXP), opt("P", 75, 2.0, 2.05, HEDGE_EXP)]
        c, _why, info = self.pick(dear)
        assert c["structure"] == "put_spread" and info["considered"][0]["excluded"] == "hedge_over_budget"

    def test_exactly_at_budget_is_allowed_and_all_over_is_refused(self):
        assert self.pick([opt("P", 92, 4.9, 5.0, HEDGE_EXP)])[0]["structure"] == "put"
        assert self.pick([opt("P", 92, 4.95, 5.05, HEDGE_EXP)])[:2] == (None, "hedge_over_budget")

    def test_year_room_excludes(self):
        assert self.pick(room=2.5)[0]["structure"] == "put_spread"
        assert self.pick(room=1.5)[:2] == (None, "hedge_year_cap")

    def test_never_sells_a_call(self):
        c, *_ = self.pick(HEDGE + BULL_CALL)
        assert all(l["cp"] == "P" for l in c["legs"])

    def test_illiquid_far_or_missing_strikes(self):
        assert self.pick([opt("P", 92, 2.9, 3.0, HEDGE_EXP, oi=5)])[1] == "no_spread_strike"
        assert self.pick([opt("P", 80, 2.9, 3.0, HEDGE_EXP)])[1] == "no_spread_strike"
        assert self.pick([opt("P", 92, 2.9, 3.0, day(20))])[1] == "no_expiry"

    def test_an_expiry_with_both_structures_beats_a_nearer_one_with_only_one(self):
        c, *_ = self.pick([opt("P", 92, 2.9, 3.0, day(60)), *(dict(x, expiry=day(70)) for x in HEDGE)])
        assert c["expiry"] == day(70)

    def test_spent_counts_net_and_only_the_last_365_days(self):
        ev = [{"event": "spread_opened", "kind": "hedge", "for_cycle": "A", "cycle": "h1", "date": day(-364), "net_cost_usd": 500.0},
              {"event": "spread_settled", "cycle": "h1", "date": day(-300), "settle_value_usd": 200.0},
              {"event": "spread_opened", "kind": "hedge", "for_cycle": "A", "cycle": "h0", "date": day(-365), "net_cost_usd": 900.0},
              {"event": "spread_opened", "kind": "hedge", "for_cycle": "B", "cycle": "h2", "date": day(-1), "net_cost_usd": 70.0}]
        assert SP.hedge_spent(ev, "A", D0) == 300.0


class TestPickBull:
    def test_price_gates(self):
        assert SP.pick_bull("bull_put", BULL_PUT, 100.0, D0, W._liquid)[0]["structure"] == "bull_put"      # 2 / 10 = 20%
        thin = [opt("P", 92, 3.4, 3.5, BP_EXP), opt("P", 82, 1.9, 2.0, BP_EXP)]                              # 14%
        assert SP.pick_bull("bull_put", thin, 100.0, D0, W._liquid) == (None, "thin_credit")
        assert SP.pick_bull("bull_call", BULL_CALL, 100.0, D0, W._liquid)[1] is None                         # 5 / 17 = 29%
        dear = [opt("C", 100, 8.8, 9.0, HEDGE_EXP), opt("C", 117, 1.0, 1.05, HEDGE_EXP)]                     # 47%
        assert SP.pick_bull("bull_call", dear, 100.0, D0, W._liquid) == (None, "pricey_debit")

    def test_trend(self):
        assert (SP.trend_ok(100, 100), SP.trend_ok(99.9, 100), SP.trend_ok(None, 100), SP.trend_ok(100, None)) == (True, False, None, None)

    def test_size_takes_the_tightest_limit(self):
        legs = [SP._leg(BULL_CALL[0], 1), SP._leg(BULL_CALL[1], -1)]        # 最多亏 $500 / 张
        assert SP.bull_size(legs, 100_000, 50_000, 50_000) == (4, None)     # 2% = $2,000
        assert SP.bull_size(legs, 100_000, 1_200, 50_000) == (2, None)
        assert SP.bull_size(legs, 100_000, 400, 50_000) == (0, "total_cap")
        assert SP.bull_size(legs, 100_000, 50_000, 400) == (0, "no_cash")
        assert SP.bull_size(legs, 20_000, 50_000, 50_000) == (0, "risk_budget")


class TestHedgeLifecycle:
    def test_open_mark_settle_by_hand_and_the_shares_stay(self):
        seed_shares()
        r = run(D0, HEDGE)
        assert [e["event"] for e in r["events"]] == ["spread_opened"] and r["cash"] == 80_000 - 300
        pos = W.load_state()["spreads"][0]
        assert (pos["kind"], pos["structure"], pos["for_cycle"], pos["contracts"]) == ("hedge", "put", "AAA-old", 1)
        assert pos["year_cap_usd"] == 1200.0 and len(pos["considered"]) == 2
        m = run(D0, HEDGE, phase="mark")
        assert m["nav"] == pytest.approx(79_700 + 100 * 100 + 295)                # 买入腿按 mid 2.95 记正值
        done = run(day(66), [], closes={HEDGE_EXP: 80.0}, phase="mark", spot=80.0)
        e = done["events"][0]
        assert (e["event"], e["settle_value_usd"], e["realized_usd"]) == ("spread_settled", 1200.0, 900.0)
        st = W.load_state()
        assert st["spreads"] == [] and st["lots"][0]["shares"]["n"] == 100 and st["meta"]["cash"] == 80_900

    def test_same_day_rerun_is_byte_identical(self):
        seed_shares()
        run(D0, HEDGE)
        p = W._paths()
        before = {k: p[k].read_bytes() for k in ("lots", "spreads", "events")}
        assert run(D0, HEDGE)["events"] == []
        assert {k: p[k].read_bytes() for k in before} == before
        run(D0, HEDGE, phase="mark")
        first = {k: p[k].read_bytes() for k in (*before, "equity", "meta")}
        run(D0, HEDGE, phase="mark")
        assert {k: p[k].read_bytes() for k in first} == first

    def test_one_hedge_per_lot_until_it_settles_then_it_renews(self):
        seed_shares()
        run(D0, HEDGE)
        assert run(day(1), [dict(c) for c in HEDGE])["events"] == []
        fresh = [opt("P", 92, 2.9, 3.0, day(126)), opt("P", 75, 1.0, 1.05, day(126))]
        r = run(day(66), fresh, closes={HEDGE_EXP: 100.0})
        assert [e["event"] for e in r["events"]] == ["spread_settled", "spread_opened"]

    def test_year_cap_stops_the_renewal(self):
        seed_shares(assigned=50.0)                                               # 上限 $500
        run(D0, HEDGE)
        fresh = [opt("P", 92, 2.9, 3.0, day(126)), opt("P", 75, 0.5, 0.55, day(126))]
        r = run(day(66), fresh, closes={HEDGE_EXP: 100.0})                        # 还剩 $200；put $300、价差 $250 都超
        assert reasons(r, "hedge") == ["hedge_year_cap"] and W.load_state()["spreads"] == []

    def test_missing_settlement_close_defers_and_blocks_a_new_one(self):
        seed_shares()
        run(D0, HEDGE)
        r = run(day(66), [opt("P", 92, 2.9, 3.0, day(126))])
        assert [d["leg"] for d in r["deferred"]] == ["hedge"] and r["events"] == []
        assert W.load_state()["spreads"][0]["settle_deferred_since"] == day(66)

    def test_expiry_day_does_not_settle(self):
        seed_shares()
        run(D0, HEDGE)
        assert run(HEDGE_EXP, [], closes={HEDGE_EXP: 80.0}, phase="mark")["events"] == []

    @pytest.mark.parametrize("over", [{"session_live": False}, {"vintage_date": day(-1)}])
    def test_only_intraday_quotes_open(self, over):
        seed_shares()
        r = run(D0, ch=live(HEDGE, **over))
        assert "quote_not_intraday" in reasons(r, "hedge") and r["events"] == []

    def test_mark_phase_never_opens(self):
        seed_shares()
        assert run(D0, HEDGE, phase="mark")["events"] == []

    def test_needs_cash_beyond_put_collateral(self):
        seed_shares(cash=299.0)
        assert reasons(run(D0, [HEDGE[0]]), "hedge") == ["no_cash"]

    def test_a_worthless_short_leg_is_not_bought_back_nor_assigned(self):
        """价差里卖出的 put 不许走 90% 买回，也不许到期接货。"""
        seed_shares()
        dear = [opt("P", 92, 5.9, 6.0, HEDGE_EXP), opt("P", 75, 2.0, 2.05, HEDGE_EXP)]
        run(D0, dear)
        assert W.load_state()["spreads"][0]["structure"] == "put_spread"
        r = run(day(1), [opt("P", 92, 1.0, 1.05, HEDGE_EXP), opt("P", 75, 0.0, 0.01, HEDGE_EXP)])
        assert r["events"] == [] and W._reserved_puts({l["cycle"]: l for l in W.load_state()["lots"]}) == 0
        r = run(day(66), [], closes={HEDGE_EXP: 60.0}, phase="mark")
        assert [e["event"] for e in r["events"]] == ["spread_settled"] and r["events"][0]["settle_value_usd"] == 1700.0
        assert W.load_state()["lots"][0]["shares"]["n"] == 100

    def test_switch_off(self, cfg):
        cfg["spread_kinds"] = ()
        seed_shares()
        r = run(D0, HEDGE)
        assert r["events"] == [] and not W._paths()["spreads"].exists()


class TestBullLifecycle:
    @pytest.fixture(autouse=True)
    def universe(self, cfg, monkeypatch):
        cfg["universe"] = ["AAA"]
        monkeypatch.setattr(W, "pick_put", lambda *a, **k: (None, "no_strike", {}))      # 只看价差

    def test_both_open_with_hand_numbers(self):
        r = run(D0, BULL_PUT + BULL_CALL)
        got = {e["kind"]: e for e in r["events"]}
        assert (got["bull_put"]["contracts"], got["bull_put"]["net_cost_usd"], got["bull_put"]["max_loss_usd"]) == (2, -400.0, 1600.0)
        assert (got["bull_call"]["contracts"], got["bull_call"]["net_cost_usd"]) == (3, 1500.0)   # 2% × 99,980 = $1,999.6 ⇒ 3 张
        assert r["cash"] == 100_000 + 400 - 1500
        assert run(day(1), BULL_PUT + BULL_CALL)["events"] == []                                    # 每种同时只一笔
        m = run(day(1), BULL_PUT + BULL_CALL, phase="mark")
        assert m["nav"] == pytest.approx(98_900 + 2 * 100 * (1.95 - 4.05) + 3 * 100 * (5.9 - 1.025))
        eq = W.load_state()["equity"][-1]
        assert eq["reserved_spreads"] == 2000.0 and eq["n_spreads"] == 2

    def test_bull_put_settles_at_full_loss(self):
        run(D0, BULL_PUT)
        r = run(day(41), [], closes={BP_EXP: 70.0}, phase="mark")
        assert r["events"][0]["settle_value_usd"] == -2000.0 and r["events"][0]["realized_usd"] == -1600.0
        assert r["cash"] == 98_400 and W.load_state()["lots"] == []

    @pytest.mark.parametrize("fn,why", [(rv(99.0, 100.0), "below_trend"), (rv(None, None), "no_trend"), (rv(105.0, None), "no_trend")])
    def test_trend_gate(self, fn, why):
        r = run(D0, BULL_PUT + BULL_CALL, rv_fn=fn)
        assert r["events"] == [] and reasons(r, "bull_put") == reasons(r, "bull_call") == [why]

    def test_hedges_do_not_need_the_trend(self):
        seed_shares()
        assert [e["kind"] for e in run(D0, HEDGE, rv_fn=rv(90.0, 100.0))["events"]] == ["hedge"]

    def test_total_cap_counts_spread_risk(self, cfg):
        cfg["total_cap_pct"] = 2.0                                                # 约 $2,000：put 价差占 1,600 ⇒ 剩不到一张 call 价差
        r = run(D0, BULL_PUT + BULL_CALL)
        assert [e["kind"] for e in r["events"]] == ["bull_put"] and reasons(r, "bull_call") == ["total_cap"]

    def test_put_sizing_sees_spread_risk_and_collateral(self, cfg, monkeypatch):
        run(D0, BULL_PUT)
        seen = {}
        monkeypatch.setattr(W, "pick_put", lambda c, *a, **k: (opt("P", 90, 2.0, 2.1, BP_EXP), None, {
            "score": 1, "accept_price": 90, "accept_price_source": "user", "annual_yield_pct": 20, "iv_pct": 50, "rv_pct": 50, "iv_rv": 1}))
        monkeypatch.setattr(W, "put_size", lambda k, b, nav, held, cash, res: seen.update(held=held, res=res) or (0, 0))
        run(day(1), BULL_PUT)
        assert seen == {"held": 1600.0, "res": 2000.0}


class TestReaders:
    def test_old_ledger_without_the_file_reads(self):
        seed_shares()
        st = W.load_state()
        assert st["spreads"] == [] and W.kpis(st)["spreads"]["hedge"] == {"opened": 0, "settled": 0, "net_cost_usd": 0, "realized_usd": 0}

    def test_kpis_and_text(self):
        seed_shares()
        run(D0, HEDGE)
        st = W.load_state()
        assert W.kpis(st)["spreads"]["hedge"]["net_cost_usd"] == 300.0 and "保护性 put" in W.render_markdown(st)

    def test_fallback_marks_spread_legs(self):
        seed_shares()
        run(D0, HEDGE)
        asked = []

        def fb(tk, syms):
            asked.extend(syms)
            return {"available": True, "vintage_date": D0, "quotes": {s: {"bid": 3.9, "ask": 4.1} for s in syms}}
        W.run_for_date(D0, contracts_fn=lambda tk, d: (None, "stale_vintage"), rv_fn=rv(), phase="mark", fallback_quote_fn=fb,
                       closes_fn=lambda *a, **k: None)
        leg = W.load_state()["spreads"][0]["legs"][0]
        assert asked == [HEDGE[0]["symbol"]] and leg["last_mark"] == 4.0 and leg["mark_source"] == "nasdaq"

    def test_sma_comes_from_the_same_closes_as_rv(self):
        days, d = [], date.fromisoformat(D0)
        while len(days) < 40:
            if W.expected_session(d.isoformat()) == d.isoformat():
                days.append(d.isoformat())
            d -= timedelta(days=1)
        closes = {x: 100.0 + i for i, x in enumerate(reversed(days))}
        _rv, meta = W.rv_asof(closes, D0, D0)
        assert meta["close"] == 139.0 and meta["sma"] == pytest.approx(129.5)

    def test_production_values_are_the_agreed_ones(self):
        assert (PROD["hedge_max_cost_pct"], PROD["hedge_year_cap_pct"], PROD["bull_max_loss_nav_pct"], PROD["trend_window"]) == (5.0, 10.0, 2.0, 20)
        assert W.public_rules()["spreads"]["hedge_shocks_pct"] == [-10, -20, -30, -40]


class TestPage:
    """接货页读同一份账本：浮动 / 此刻净值 / 敞口都要算进价差腿，漏了就会显示一个偏掉的净值。"""

    @pytest.fixture
    def state(self):
        seed_shares()
        run(D0, HEDGE)
        run(D0, HEDGE, phase="mark")
        return W.load_state()

    def quotes(self, bid=3.9, ask=4.1, spot=95.0):
        return {"AAA": {"available": True, "underlying_price": spot, "quotes": {HEDGE[0]["symbol"]: {"bid": bid, "ask": ask}}}}

    def test_overview(self, state):
        v = WH.build_overview(state)
        s = v["spreads"][0]
        assert (s["structure_zh"], s["legs_text"], s["net_cost_usd"], s["value_usd"], s["unrealized_usd"]) == ("保护性 put", "买 92P", 300.0, 295.0, -5.0)
        assert [c["avg_down_usd"] for c in s["considered"]] == [-1100.0, -1500.0]
        assert v["events"][0]["event_zh"] == "对冲 · 保护性 put 开仓" and v["account"]["spreads_value"] == 295.0

    def test_live_nav_matches_the_ledger_formula(self, state):
        q = self.quotes()
        chains = {"AAA": {"underlying_price": 95.0, "contracts": [{"symbol": k, **c} for k, c in q["AAA"]["quotes"].items()]}}
        ref = W._nav_estimate(state["meta"]["cash"], {"k": dict(state["lots"][0])}, chains, lambda tk: None, spreads=state["spreads"])
        v = WH.live_view(state, q, today=D0)
        assert v["nav"] == ref["nav"] == 79_700 + 9_500 + 400 and v["spreads"][0]["unrealized_usd"] == 100.0

    def test_live_missing_leg_withholds_the_total(self, state):
        v = WH.live_view(state, self.quotes(bid=0.0), today=D0)
        assert v["nav"] is None and v["spreads"][0]["reason"] == "no_mid" and v["missing"] == ["AAA 持股对冲"]
        assert WH.live_view(state, self.quotes(), today=day(66))["spreads"][0]["reason"] == "expired_unsettled"

    def test_symbols_and_tickers_include_spread_only_holdings(self, state):
        only = {**state, "lots": []}
        assert WH.live_symbols(only) == {"AAA": [HEDGE[0]["symbol"]]} and WHG.tickers(only) == ["AAA"]

    def test_exposure_counts_the_hedge(self, state):
        out = WHG.build(state, {"AAA": (live(HEDGE), None)})
        assert out["exposures"][0]["share_equiv"] == pytest.approx(100 - 30) and out["candidates"][0]["held_hedge"]["name"] == "保护性 put"

    def test_skip_rows_name_the_strategy(self, state):
        state["meta"]["last_open_run"] = {"date": D0, "outcome": "ran", "skipped": [{"ticker": "AAA", "leg": "bull_put", "reason": "below_trend"}]}
        s = WH.build_overview(state)["skipped"][0]
        assert s["leg_zh"] == "牛市 put 价差" and s["reason_zh"] == W.SKIP_REASONS["below_trend"]
        assert set(WH.LEG_ZH) == {"put", "call", *SP.KINDS}

    def test_panel_and_ledger_agree_on_cost(self):
        """面板与账本各算一遍净付：同一份报价必须同一个数。"""
        picks = WHG.pick_contracts(HEDGE, 100.0, 118.0)
        panel = {s[0]: WHG.structure(s[0], s[1], s[2], s[3], picks, 100.0, 118.0, False) for s in WHG.STRUCTURES if s[0] in ("put", "put_spread")}
        _c, _w, info = SP.pick_hedge(HEDGE, 100.0, D0, W._liquid)
        assert {c["structure"]: round(c["cost"] * 100, 2) for c in info["considered"]} == {k: v["net_cost_usd"] for k, v in panel.items()}


def test_manual_put_respects_spread_collateral(cfg, monkeypatch):
    """人工开仓与规则开仓同一口径：put 价差占着的 $2,000 担保不许再拿去担保新的 put。"""
    cfg["universe"] = ["AAA"]
    monkeypatch.setattr(W, "pick_put", lambda *a, **k: (None, "no_strike", {}))
    run(D0, BULL_PUT)                                  # 现金 100,400、价差担保 2,000、最大亏损 1,600
    run(D0, BULL_PUT, phase="mark")
    kw = dict(price_source="t", price_date=D0, note="t")

    def sym(k):
        return opt("P", k, 1, 1, BP_EXP)["symbol"]
    with pytest.raises(ValueError, match="现金不够担保"):
        W.manual_sell_put(D0, "AAA", sym(990), 990.0, BP_EXP, 1.0, **kw)      # 只看 put 担保是够的：100,500 ≥ 99,000
    assert W.manual_sell_put(D0, "AAA", sym(80), 80.0, BP_EXP, 1.0, **kw)["cap_check"]["held_before"] == 1600.0


class TestOrphanAndStuck:
    """持股先被叫走、标的又不在新开仓名单里：对冲仍要照常取链、盯市、结算；卡住了要有人知道。"""

    @pytest.fixture
    def orphan(self):
        seed_shares()
        run(D0, HEDGE)
        ledger_io.write_jsonl(W._paths()["lots"], [])
        W.reset_stats()

    def test_marked_then_settled(self, orphan):
        m = run(D0, HEDGE, phase="mark")
        assert m["nav"] == pytest.approx(79_700 + 295) and W.stats()["chain_total"] == 1
        r = run(day(66), [], closes={HEDGE_EXP: 80.0}, phase="mark")
        assert r["events"][0]["realized_usd"] == 900.0 and r["cash"] == 80_900 and W.load_state()["spreads"] == []

    def test_missing_chain_is_counted(self, orphan):
        W.run_for_date(D0, contracts_fn=lambda tk, d: (None, "stale_vintage"), rv_fn=rv(), phase="mark", closes_fn=lambda *a, **k: None)
        assert W.stats()["all_chains_missing"] is True

    def test_a_settlement_stuck_for_days_reaches_the_alert(self, orphan):
        run(day(66), [], phase="mark")
        assert W.stats()["deferred_alert"] is False
        run(day(70), [], phase="mark")
        assert W.stats()["max_deferred_days"] == 4 and W.stats()["deferred_alert"] is True


def test_method_endpoint_carries_the_spread_rules():
    """帮助页的规则数字全从这里取；少了这一块整段显示「—」。"""
    sp = WH.public_rules()["spreads"]
    need = {"hedge_long_pct", "hedge_short_pct", "hedge_dte_range", "hedge_max_cost_pct", "hedge_year_cap_pct", "bull_put_short_pct",
            "bull_put_long_pct", "bull_put_dte_range", "bull_put_min_credit_pct", "bull_call_long_pct", "bull_call_short_pct",
            "bull_call_dte_range", "bull_call_max_debit_pct", "trend_window", "bull_max_loss_nav_pct"}
    import re
    from pathlib import Path
    used = set(re.findall(r"\bsp\.(\w+)", (Path(__file__).resolve().parent.parent / "alphabot/static/pages/help.js").read_text(encoding="utf-8")))
    assert used == need and need <= set(sp)


class TestSecondReview:
    """二次检查找到的四处（每条都先在旧代码上复现过）。"""

    def test_invalid_closes_do_not_open_a_bull_spread(self, cfg, monkeypatch):
        """日线被判无效时明细里仍有 close / sma（`_default_rv` 的公司行动空行那条路）。"""
        cfg["universe"] = ["AAA"]
        monkeypatch.setattr(W, "pick_put", lambda *a, **k: (None, "no_strike", {}))
        r = run(D0, BULL_PUT, rv_fn=lambda tk, d: (None, {"close": 105.0, "sma": 100.0, "why": "closes_lag", "end": D0, "expected": D0, "n": 63}))
        assert r["events"] == [] and reasons(r, "bull_put") == ["no_trend"]

    def test_hedge_that_pays_you_is_a_bad_quote(self):
        short = opt("P", 75, 3.2, 3.3, HEDGE_EXP)
        c, why, info = SP.pick_hedge([opt("P", 92, 0.9, 1.0, HEDGE_EXP), short], 100.0, D0, W._liquid)
        assert why is None and c["structure"] == "put" and info["considered"][1]["excluded"] == "bad_quote"
        assert SP.pick_hedge([opt("P", 92, 5.9, 6.0, HEDGE_EXP), opt("P", 75, 7.0, 7.1, HEDGE_EXP)], 100.0, D0, W._liquid)[1] == "hedge_over_budget"

    def test_a_settlement_seen_twice_counts_once(self):
        o = {"event": "spread_opened", "kind": "hedge", "for_cycle": "A", "cycle": "h", "date": D0, "net_cost_usd": 500.0}
        s = {"event": "spread_settled", "cycle": "h", "date": D0, "settle_value_usd": 200.0}
        assert SP.hedge_spent([o, s, s], "A", D0) == 300.0

    def test_the_run_log_names_the_legs_and_cash(self, capsys):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import sell_put_open
        seed_shares()
        assert sell_put_open._run_open(datetime(2026, 12, 16, 15, 30, tzinfo=ZoneInfo("America/New_York")), D0, lambda a, phase: run(a, HEDGE)) == 0
        out = capsys.readouterr().out
        assert "AAA spread_opened hedge +1P92" in out and "现金 -300" in out and "None" not in out.split("没开")[0]

    def test_hedge_never_spends_put_collateral(self):
        """现金 8,200、put 担保 8,000 ⇒ 只剩 200 可用，$300 的保护不许开；担保 7,900 ⇒ 恰好够。"""
        for strike, want in ((80, []), (79, ["hedge"])):
            seed_shares(cash=8_200.0)
            p = W._paths()
            ledger_io.write_jsonl(p["lots"], [*ledger_io.load_jsonl(p["lots"]), {
                "ticker": "AAA", "state": "put", "cycle": "AAA-p", "contracts": 1, "opened_on": day(-5), "premiums": 1.0, "shares": None, "call": None,
                "put": {"symbol": opt("P", strike, 1, 1, BP_EXP)["symbol"], "strike": float(strike), "expiry": BP_EXP, "premium": 1.0, "stale_days": 0}}])
            r = run(D0, [HEDGE[0]])
            assert [e["kind"] for e in r["events"]] == want and (want or reasons(r, "hedge") == ["no_cash"])
