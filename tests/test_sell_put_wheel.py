"""接货型卖 put 纸面账本（v0.45.720，`sell_put_wheel.py`）的守卫。离线：期权链 / 收盘一律注入，账本在 tmp。

每组回答一句「谁会红」：
  · 选合约的纯规则（v2，v0.45.742）：窗口内到期日 × 不高于接货价的合格档里取「年化 × IV/RV」最高的那张，IV/RV 门槛、
    缺 RV / 缺 IV、点差 / OI / 无 bid 各有原因码（`TestPickPut` / `TestRealizedVol` / `TestPickCall`）；
  · 到期边界：收盘 == 行权价 ⇒ 不接货；== call 行权价 ⇒ 不被叫走（`TestSettleBoundaries`）；
  · 账本算术：现金 / 持股 / 负债 / 净值用手工数字独立复算，一圈的盈亏（`TestLifecycle`）；
  · 到期当天不结、取不到那一场收盘就延期、**绝不拿前一天的价顶替**（`TestSettlementTiming`）；
  · 额度（v3）：总担保额度按综合分从高到低装满、每只开到容得下的最多张数，现金担保另限（`TestCaps`）；
  · covered call（v3）：收盘较接货价涨 ≥5% 才卖、与 put 同一套综合分、只卖不低于现价的（`TestPickCall` / `TestCallRiseGate`）；
  · 同日重跑逐字节幂等、坏 meta 抛、非有限数进不了账本（`TestLedgerSafety`）；
  · 原因码唯一一张表：写出的每个码都登记、表里无死键（`TestReasonTable`）；
  · 盘中开仓的触发（v0.45.853）：每分钟一次的核对只按美东判——冬夏两种时差都恰在 15:30 ET 跑一次、同日不重跑、
    ran 不被盖、抛了 / 没跑完不自动重跑、睡过窗口照样报 P2（`TestOpenTick`）；plist 里没有本机钟点（`TestOpenEntry`）。
"""
from __future__ import annotations

import ast
import json
import math
import plistlib
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import ledger_io
import sell_put_wheel as W

REPO = Path(__file__).resolve().parent.parent
D0 = "2026-11-04"          # 开仓日
PUT_EXP = "2027-01-15"     # DTE 72（夹具把窗口钉成 55~90，与生产 30~50 无关；生产值见 TestProductionWindow）
PROD_CONFIG = dict(W.CONFIG)   # 收集期取下的**生产** CONFIG（autouse 夹具会换掉 W.CONFIG）
REAL_DEFAULT_RV = W._default_rv   # 同上：autouse 夹具 offline_rv 会把它换成常数桩
CALL_EXP = "2026-12-11"    # 假定接货后的下一张 call 的到期日


@pytest.fixture(autouse=True)
def pinned_config(monkeypatch):
    """把 CONFIG 钉成测试要的值（缺省值改了测试不该跟着变）。"""
    cfg = dict(W.CONFIG)
    cfg.update(universe=["AAA"], accept_price={"AAA": None}, placeholder_otm_pct=10.0, starting_capital=100_000.0,
               total_cap_pct=10.0, max_spread_pct=0.15, min_oi=100,
               put_dte_range=(55, 90), call_dte_range=(25, 50), call_min_rise_pct=5.0, rv_window=30, min_iv_rv=1.0, min_annual_yield_pct=0.0, put_close_profit_pct=90.0,
               put_min_iv_rv=1.0, spread_kinds=())      # v7：门槛机制仍在、生产值为 0；对冲 / 价差在 test_wheel_spreads.py 测
    # total_cap 10%：10 万 × 10% = 1 万 ⇒ 90 的 put 恰好一张（生命周期测试的手算数字按一张写；张数规则在 TestCaps）
    # 年化下限钉 0（v6）：手算夹具的年化多在 15% 以下，下限另在 TestAnnualYieldFloor 里逐条钉、生产值在 TestProductionWindow
    monkeypatch.setattr(W, "CONFIG", cfg)
    return cfg


RV = 20.0                  # 测试里所有标的的实际波动率（%）；put() 缺省 IV 25% ⇒ IV/RV = 1.25


@pytest.fixture(autouse=True)
def stub_close():
    """offline_rv 桩给出的「截止场次收盘」（covered call 涨没涨的闸读它）：{ticker: 收盘}，测试自己填；缺 ⇒ None。"""
    return {}


@pytest.fixture(autouse=True)
def offline_rv(monkeypatch, stub_close):
    """缺省 RV 取数会打 yfinance：一律换成常数，测试保持离线（要测「取不到」的用例自己再注入 rv_fn）。"""
    calls = []
    monkeypatch.setattr(W, "_default_rv", lambda tk, as_of: calls.append((tk, as_of)) or
                        (RV, {"close": stub_close.get(tk), "end": as_of}))
    return calls


def put(strike, bid, ask=None, oi=500, exp=PUT_EXP, delta=-0.2, sym=None, iv=0.25):
    ask = ask if ask is not None else round(bid * 1.04, 2)
    return {"symbol": sym or f"AAA{exp.replace('-', '')}P{int(strike * 1000):08d}", "expiry": exp, "cp": "P",
            "strike": float(strike), "bid": bid, "ask": ask, "oi": oi, "delta": delta, "iv": iv}


def call(strike, bid, ask=None, oi=500, exp=CALL_EXP, delta=0.25, sym=None, iv=0.25):
    ask = ask if ask is not None else round(bid * 1.04, 2)
    return {"symbol": sym or f"AAA{exp.replace('-', '')}C{int(strike * 1000):08d}", "expiry": exp, "cp": "C",
            "strike": float(strike), "bid": bid, "ask": ask, "oi": oi, "delta": delta, "iv": iv}


def chain(spot, contracts):
    return {"underlying_price": spot, "contracts": contracts}


def contracts_for(table):
    """table: {日期: {ticker: chain | None}}，没登记的日期沿用最近一个更早的。"""
    def fn(tk, as_of):
        days = sorted(d for d in table if d <= as_of)
        c = (table[days[-1]] if days else {}).get(tk)
        return (c, None) if c else (None, "unavailable")
    return fn


def closes_for(table):
    """table: {结算日: 收盘}；返回自报场次的 dict（与 `_default_close` 同形）。"""
    def fn(tk, settle_date, as_of=None):
        px = table.get(settle_date)
        return {"price": px, "session": settle_date if px is not None else None, "source": "injected",
                "reason": None if px is not None else "bars_unavailable"}
    return fn


STD_PUTS = [put(90, 2.0), put(85, 1.2), put(95, 3.0, ask=3.1)]


# ───────────────────────────── 选合约 ─────────────────────────────

class TestPickPut:
    def pick(self, cs, accept=92.0, rv=RV, spot=100.0):
        return W.pick_put(cs, spot, accept, D0, rv_pct=rv)

    def test_same_iv_means_annual_yield_decides_and_info_explains_the_pick(self):
        c, why, info = self.pick(STD_PUTS)
        assert c["strike"] == 90.0 and why is None
        ay = W.annual_yield(2.0, 90.0, 72)
        assert info == {"accept_price": 92.0, "accept_price_source": "user", "rv_pct": RV, "iv_pct": 25.0,
                        "iv_rv": 1.25, "annual_yield_pct": round(ay, 2), "score": round(ay * 1.25, 4)}

    def test_composite_overrides_a_higher_annual_yield_with_cheaper_iv(self):
        """年化高的那张（90）IV/RV 只有 1.1；85 年化略低但 IV/RV 1.5 ⇒ 综合分 85 高。纯按年化会选 90——这条区分 v1 / v2。"""
        a, b = put(90, 2.0, iv=0.22), put(85, 1.8, iv=0.30)
        assert W.annual_yield(2.0, 90, 72) > W.annual_yield(1.8, 85, 72)
        assert self.pick([a, b])[0]["strike"] == 85.0

    def test_every_expiry_in_the_window_competes(self):
        near, far = put(90, 2.0, exp="2027-01-08"), put(90, 2.4, exp="2027-01-29")   # DTE 65 / 86
        assert W.annual_yield(2.0, 90, 65) > W.annual_yield(2.4, 90, 86)
        assert self.pick([far, near])[0]["expiry"] == "2027-01-08"
        richer_far = put(90, 3.0, exp="2027-01-29")
        assert self.pick([near, richer_far])[0]["expiry"] == "2027-01-29"

    def test_ties_go_to_the_later_expiry_then_the_higher_strike_whatever_the_order(self):
        # 同分：年化与 IV/RV 都相同（bid ∝ 行权价 × 天数）
        a, b = put(90, 1.30, exp="2027-01-08"), put(90, 1.30 * 86 / 65, exp="2027-01-29")
        s_a = W.score_put(a, 65, RV)[0]
        s_b = W.score_put(b, 86, RV)[0]
        assert s_a == pytest.approx(s_b)
        for cs in ([a, b], [b, a]):
            assert self.pick(cs)[0]["expiry"] == "2027-01-29"
        x, y = put(90, 1.8), put(80, 1.6)          # 1.8/90 == 1.6/80
        for cs in ([x, y], [y, x]):
            assert self.pick(cs)[0]["strike"] == 90.0

    def test_strike_equal_to_accept_price_is_allowed(self):
        assert self.pick(STD_PUTS, accept=90.0)[0]["strike"] == 90.0

    def test_placeholder_uses_spot_less_ten_percent_and_says_so(self):
        c, why, info = self.pick(STD_PUTS, accept=None)
        assert c["strike"] == 90.0 and why is None
        assert info["accept_price"] == 90.0 and info["accept_price_source"] == "placeholder"

    def test_untradable_contracts_never_compete(self):
        cs = [put(90, 2.0, ask=3.5), put(85, 1.2)]          # 90 点差 54% ⇒ 只剩 85
        assert self.pick(cs)[0]["strike"] == 85.0

    @pytest.mark.parametrize("bad, code", [
        (put(90, 0.0, ask=0.2), "no_bid"),
        (put(90, 2.0, ask=1.0), "bad_quote"),               # ask < bid
        (put(90, 2.0, ask=3.0), "wide_spread"),             # 点差 40%
        (put(90, 2.0, oi=50), "low_oi"),
        (put(90, 2.0, iv=None), "no_iv"),
        (put(90, 2.0, iv=0.0), "no_iv"),
        (put(90, 2.0, iv=0.19), "iv_below_rv"),             # 19 / 20 < 1
    ])
    def test_reason_codes_when_nothing_qualifies(self, bad, code):
        c, why, _ = self.pick([bad])
        assert c is None and why == code

    def test_iv_exactly_at_the_threshold_is_allowed(self):
        assert self.pick([put(90, 2.0, iv=0.20)])[0] is not None          # 20 / 20 == 1.0

    def test_reported_reason_is_the_top_strike_latest_expiry(self):
        cs = [put(80, 1.0, oi=50, exp="2027-01-29"), put(90, 2.0, iv=0.1, exp="2027-01-08"), put(90, 2.0, ask=3.0, exp="2027-01-29")]
        assert self.pick(cs)[1] == "wide_spread"

    def test_missing_rv_is_a_reason_not_a_guess(self):
        for rv in (None, 0.0, float("nan"), -5.0):
            c, why, info = self.pick(STD_PUTS, rv=rv)
            assert c is None and why == "no_rv" and info["rv_pct"] is None

    def test_structural_reasons_come_before_missing_rv(self):
        assert self.pick([put(95, 3.0)], accept=90.0, rv=None)[1] == "no_strike"
        assert self.pick([put(90, 2.0, exp="2026-12-04")], rv=None)[1] == "no_expiry"

    def test_no_strike_at_or_below_accept(self):
        assert self.pick([put(95, 3.0)], accept=90.0)[1] == "no_strike"

    def test_no_expiry_in_window(self):
        assert self.pick([put(90, 2.0, exp="2026-12-04")])[1] == "no_expiry"   # DTE 30 < 夹具的 55
        assert self.pick([put(90, 2.0, exp="2027-02-19")])[1] == "no_expiry"   # DTE 107 > 90


class TestProductionWindow:
    """夹具把窗口钉成 55~90 ⇒ 别的测试都看不见生产值；这里用收集期取下的生产 CONFIG 钉住 v2 的 30~50（两端都含）。"""
    def test_window_is_thirty_to_fifty_inclusive(self, monkeypatch):
        assert PROD_CONFIG["put_dte_range"] == (30, 50) and PROD_CONFIG["min_iv_rv"] == 1.0 and PROD_CONFIG["rv_window"] == 30
        monkeypatch.setattr(W, "CONFIG", dict(PROD_CONFIG))
        from datetime import date as _d, timedelta
        for dte, ok in ((29, False), (30, True), (50, True), (51, False)):
            exp = (_d.fromisoformat(D0) + timedelta(days=dte)).isoformat()
            c, why, _ = W.pick_put([put(90, 2.0, exp=exp)], 100.0, 92.0, D0, rv_pct=RV)
            assert (c is not None) is ok and (ok or why == "no_expiry"), (dte, why)

    def test_v7_puts_have_no_iv_rv_gate_but_calls_keep_it(self, monkeypatch):
        """v7（用户 2026-12-16）：只放开卖 put；covered call 的门槛用户说「先不改」。"""
        assert PROD_CONFIG["put_min_iv_rv"] == 0.0 and PROD_CONFIG["min_iv_rv"] == 1.0
        monkeypatch.setattr(W, "CONFIG", dict(PROD_CONFIG))
        assert W.pick_put([put(90, 2.0, exp="2026-12-14", iv=0.25)], 100.0, 92.0, D0, rv_pct=50.0)[1] is None
        assert W.pick_call([call(105, 3.0, exp="2026-12-14", iv=0.25)], 95.0, 100.0, D0, rv_pct=50.0)[1] == "iv_below_rv"

    def test_annual_yield_floor_is_fifteen_and_is_published(self, monkeypatch):
        assert PROD_CONFIG["min_annual_yield_pct"] == 15.0
        monkeypatch.setattr(W, "CONFIG", dict(PROD_CONFIG))
        assert W.public_rules()["min_annual_yield_pct"] == 15.0


class TestAnnualYieldFloor:
    """v6（v0.45.860，用户 12-07 定 A 方案、15%、put 与 call 都加）：年化低于下限的合约不开，IV ÷ RV 门槛照旧。
    夹具把下限钉成 0，这里逐条设回。PUT_EXP 距 D0 72 天、CALL_EXP 37 天。"""
    @pytest.fixture(autouse=True)
    def floor(self, pinned_config):
        pinned_config["min_annual_yield_pct"] = 15.0

    def ay(self, c, base, dte):
        return W.annual_yield(c["bid"], base, dte)

    def test_a_put_below_the_floor_is_not_sold(self):
        thin = put(90, 1.0)                                              # 1 / 90 × 365 / 72 ≈ 5.6%
        assert self.ay(thin, 90.0, 72) < 15.0
        assert W.pick_put([thin], 100.0, 92.0, D0, rv_pct=RV)[:2] == (None, "low_yield")

    def test_exactly_at_the_floor_is_allowed(self, pinned_config):
        c = put(90, 2.0)
        pinned_config["min_annual_yield_pct"] = self.ay(c, 90.0, 72)
        assert W.pick_put([c], 100.0, 92.0, D0, rv_pct=RV)[0] is c

    def test_the_floor_filters_before_ranking_so_the_thin_high_iv_wing_loses(self, pinned_config):
        """12-04 的形状：深度虚值翼 IV 高、IV/RV 大 ⇒ 综合分反而最高，但权利金薄。下限挡掉它，改选够厚的那张。"""
        wing, near = put(85, 1.0, iv=0.80), put(90, 3.0)                # 综合分 ≈ 5.96 × 4 = 23.9 vs 16.9 × 1.25 = 21.1
        pinned_config["min_annual_yield_pct"] = 0.0
        assert W.pick_put([wing, near], 100.0, 92.0, D0, rv_pct=RV)[0] is wing
        pinned_config["min_annual_yield_pct"] = 15.0
        c, why, info = W.pick_put([wing, near], 100.0, 92.0, D0, rv_pct=RV)
        assert c is near and why is None and info["annual_yield_pct"] >= 15.0

    def test_the_12_04_nvda_chain_shape_now_opens_nothing(self, pinned_config):
        """12-04 实盘：RV 105.71%；近处 120P IV 64.4% 过不了 IV/RV，只剩 60P（IV 109.8%、bid 0.13）过线被选中。
        数字取自那天存档的链（期限按本文件夹具换算，只看结构）。下限 15% ⇒ 一张都不开；报的码是最高行权价那张的原因。"""
        near, wing = put(120, 4.25, ask=4.35, iv=0.644), put(60, 0.13, ask=0.15, iv=1.098)
        pinned_config["min_annual_yield_pct"] = 0.0
        assert W.pick_put([near, wing], 138.08, None, D0, rv_pct=105.71)[0] is wing
        pinned_config["min_annual_yield_pct"] = 15.0
        assert W.pick_put([near, wing], 138.08, None, D0, rv_pct=105.71)[:2] == (None, "iv_below_rv")
        assert W.pick_put([wing], 138.08, None, D0, rv_pct=105.71)[:2] == (None, "low_yield")

    def test_iv_rv_gate_is_still_checked_first(self):
        both = put(90, 0.5, iv=0.19)                                     # IV/RV 0.95 且年化 ≈ 2.8%
        assert W.pick_put([both], 100.0, 92.0, D0, rv_pct=RV)[1] == "iv_below_rv"

    def test_covered_call_has_the_same_floor_on_spot(self):
        thin, thick = call(105, 0.2), call(110, 2.0)                     # 按现价 100、37 天：≈ 2.0% / 19.7%
        assert self.ay(thin, 100.0, 37) < 15.0 <= self.ay(thick, 100.0, 37)
        assert W.pick_call([thin], 95.0, 100.0, D0, rv_pct=RV)[:2] == (None, "low_yield")
        assert W.pick_call([thin, thick], 95.0, 100.0, D0, rv_pct=RV)[0] is thick

    def test_a_low_yield_day_is_logged_as_a_skip_through_run_for_date(self):
        r = W.run_for_date(D0, contracts_fn=contracts_for({D0: {"AAA": chain(100.0, [put(90, 1.0)])}}),
                           closes_fn=closes_for({}))
        assert not [e for e in r["events"] if e["event"] == "put_sold"]
        assert [s["reason"] for s in r["skipped"]] == ["low_yield"]


class TestRvAsof:
    """v0.45.744：账本与筛选页唯一的 RV 入口。末根必须恰是「≤ min(as_of, 取数时已收盘场次)」的最近交易日。"""
    @staticmethod
    def closes(end, n=60):
        import pandas as pd
        return {str(d.date()): 100.0 * (1.01 if i % 2 else 0.99) for i, d in enumerate(pd.bdate_range(end=end, periods=n))}

    def test_expected_session_skips_weekends_and_holidays(self):
        assert W.expected_session("2026-11-04") == "2026-11-04"          # 周三
        assert W.expected_session("2026-11-08") == "2026-11-06"          # 周日 ⇒ 周五
        assert W.expected_session("2026-11-26") == "2026-11-25"          # 感恩节 ⇒ 前一天
        assert W.expected_session("not-a-date") is None

    def test_window_ends_exactly_at_the_expected_session(self):
        cl = self.closes("2026-11-04")
        rv, m = W.rv_asof(cl, "2026-11-04", "2026-11-04")
        assert rv == pytest.approx(W.rv_from_closes(cl, "2026-11-04")) and m == {"end": "2026-11-04", "expected": "2026-11-04", "n": 60, "close": cl["2026-11-04"], "sma": 100.0, "why": None}

    def test_completed_session_caps_as_of(self):
        cl = {**self.closes("2026-11-04"), "2026-11-05": 130.0}          # 11-05 是取数时的半根
        rv, m = W.rv_asof(cl, "2026-11-05", "2026-11-04")
        assert m["expected"] == "2026-11-04" and m["end"] == "2026-11-04"
        assert rv == pytest.approx(W.rv_from_closes(cl, "2026-11-04"))

    def test_lag_is_refused_not_shifted(self):
        cl = self.closes("2026-11-03")
        rv, m = W.rv_asof(cl, "2026-11-04", "2026-11-04")
        assert rv is None and m["why"] == "closes_lag" and m["end"] == "2026-11-03" and m["expected"] == "2026-11-04"
        assert W.rv_from_closes(cl, "2026-11-04") is not None           # 旧做法会在这里算出一个数

    @pytest.mark.parametrize("closes, completed, why", [
        ({}, "2026-11-04", "no_closes"),
        (None, "2026-11-04", "no_closes"),
        ("short", "2026-11-04", "too_few_closes"),
        ("ok", None, "session_unknown"),
    ])
    def test_other_failures_name_their_reason(self, closes, completed, why):
        if closes == "short":
            closes = self.closes("2026-11-04", n=20)
        elif closes == "ok":
            closes = self.closes("2026-11-04")
        rv, m = W.rv_asof(closes, "2026-11-04", completed)
        assert rv is None and m["why"] == why and why in W.RV_DETAILS

    def test_default_rv_records_completed_before_fetching_and_refuses_a_missing_latest_row(self, monkeypatch):
        """`_default_rv` 只取数 + 交给 rv_asof；yf_daily 说最近一场是空行 ⇒ closes_lag。全程不出网（桩）。"""
        import sys
        import types
        import datetime as _dt
        import pandas as pd
        import yf_daily
        idx = pd.bdate_range(end="2026-11-04", periods=60)
        frame = pd.DataFrame({"Close": [100.0 * (1.01 if i % 2 else 0.99) for i in range(60)]}, index=idx)
        order = []
        monkeypatch.setattr(yf_daily, "latest_completed_session", lambda *a, **k: order.append("done") or _dt.date(2026, 11, 4))
        flag = {"missing": False}
        monkeypatch.setattr(yf_daily, "history", lambda tk, **k: order.append("fetch") or (frame, flag["missing"]))
        monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=lambda t: object()))
        monkeypatch.setitem(sys.modules, "yf_gate", types.SimpleNamespace(ensure=lambda: None))
        rv, m = REAL_DEFAULT_RV("AAA", "2026-11-05")
        assert rv is not None and m["end"] == "2026-11-04" and order == ["done", "fetch"]
        flag["missing"] = True
        rv, m = REAL_DEFAULT_RV("AAA", "2026-11-05")
        assert rv is None and m["why"] == "closes_lag"

    def test_ledger_skip_detail_explains_a_lag(self, pinned_config):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}),
                           rv_fn=lambda tk, d: (None, {"end": "2026-11-03", "expected": "2026-11-04", "n": 40, "why": "closes_lag"}))
        sk = r["skipped"][0]
        assert sk["reason"] == "no_rv" and sk["detail"].startswith("closes_lag") and "末根 2026-11-03，应为 2026-11-04" in sk["detail"]


class TestRealizedVol:
    @staticmethod
    def closes(n, start="2026-09-01"):
        from datetime import date as _d, timedelta
        d0 = _d.fromisoformat(start)
        return {(d0 + timedelta(days=i)).isoformat(): 100.0 * (1.01 if i % 2 else 0.995) ** (i % 7) for i in range(n)}

    def test_uses_exactly_the_last_window_plus_one_closes_up_to_as_of(self):
        from vrp_signal import realized_vol_from_closes
        cl = self.closes(60)
        as_of = sorted(cl)[49]
        days = sorted(d for d in cl if d <= as_of)[-31:]
        assert W.rv_from_closes(cl, as_of) == pytest.approx(realized_vol_from_closes([cl[d] for d in days]))
        later = {**cl, sorted(cl)[50]: 500.0}                     # as_of 之后的价不影响
        assert W.rv_from_closes(later, as_of) == W.rv_from_closes(cl, as_of)

    def test_too_few_closes_is_none(self):
        cl = self.closes(30)
        assert W.rv_from_closes(cl, "2099-01-01") is None
        assert W.rv_from_closes({}, "2099-01-01") is None and W.rv_from_closes(None, "2099-01-01") is None


class TestPickCall:
    """v3（v0.45.746，用户 11-06 定）：covered call 与 put 同一套综合分；行权价 ≥ max(成本底线, 现价)；年化按现价。"""
    def pick(self, cs, floor=95.0, spot=100.0, rv=RV):
        return W.pick_call(cs, floor, spot, D0, rv_pct=rv)

    def test_same_iv_means_annual_yield_on_spot_decides_and_info_explains(self):
        cs = [call(100, 3.0), call(105, 1.5), call(110, 0.5)]
        c, why, info = self.pick(cs)
        assert c["strike"] == 100.0 and why is None
        ay = W.annual_yield(3.0, 100.0, 37)                               # 分母是现价 100，不是行权价
        assert info == {"basis_floor": 95.0, "rv_pct": RV, "iv_pct": 25.0, "iv_rv": 1.25,
                        "annual_yield_pct": round(ay, 2), "score": round(ay * 1.25, 4)}

    def test_annual_yield_denominator_is_spot_not_strike(self):
        c, _, info = self.pick([call(110, 1.0)])
        assert info["annual_yield_pct"] == round(W.annual_yield(1.0, 100.0, 37), 2) != round(W.annual_yield(1.0, 110.0, 37), 2)

    def test_composite_overrides_a_higher_yield_with_cheaper_iv(self):
        cs = [call(100, 3.0), call(105, 1.5, iv=0.6)]                    # 105：年化约一半、IV/RV 3.0 ⇒ 综合分更高
        assert W.annual_yield(3.0, 100, 37) > W.annual_yield(1.5, 100, 37)
        c, _, info = self.pick(cs)
        assert c["strike"] == 105.0 and info["iv_rv"] == 3.0

    def test_in_the_money_calls_never_compete_even_above_the_floor(self):
        """价内 call 的权利金含内在价值，年化恒最高——不加「≥ 现价」就会专挑它（等于按行权价卖股票）。"""
        c, _, _ = self.pick([call(96, 6.0), call(102, 1.5)], floor=90.0, spot=100.0)
        assert c["strike"] == 102.0

    def test_floor_above_spot_excludes_strikes_below_the_floor(self):
        c, _, _ = self.pick([call(100, 3.0), call(105, 1.0), call(110, 0.5)], floor=104.0)
        assert c["strike"] == 105.0

    def test_strike_equal_to_spot_or_floor_is_allowed(self):
        assert self.pick([call(100, 3.0)], floor=95.0)[0]["strike"] == 100.0
        assert self.pick([call(105, 1.0)], floor=105.0)[0]["strike"] == 105.0

    def test_every_expiry_in_the_window_competes(self):
        late = call(105, 3.0, exp="2026-12-18")                          # DTE 44，权利金翻三倍
        c, _, _ = self.pick([call(105, 1.0), late])
        assert c["expiry"] == "2026-12-18"

    def test_ties_go_to_the_later_expiry_then_the_higher_strike_whatever_the_order(self):
        a, b = call(105, 1.0), call(110, 1.0)                            # 同到期、同权利金 ⇒ 同分
        for cs in ([a, b], [b, a]):
            assert self.pick(cs)[0]["strike"] == 110.0

    def test_no_call_at_or_above_the_higher_of_floor_and_spot(self):
        assert self.pick([call(98, 3.0)], floor=90.0, spot=100.0)[:2] == (None, "no_call_strike")

    @pytest.mark.parametrize("cs, kw, code", [
        ([call(105, 2.0, oi=10)], {}, "low_oi"),
        ([call(105, 2.0, iv=None)], {}, "no_iv"),
        ([call(105, 2.0, iv=0.19)], {}, "iv_below_rv"),
        ([call(105, 2.0)], {"rv": None}, "no_rv"),
        ([call(105, 2.0, exp="2027-03-19")], {}, "no_expiry"),
        ([call(105, 2.0)], {"spot": None}, "no_price"),
    ])
    def test_reason_codes(self, cs, kw, code):
        assert self.pick(cs, **kw)[:2] == (None, code)


class TestCallRiseGate:
    def test_needs_the_close_at_least_five_percent_above_the_assigned_price(self):
        assert W.call_rise_ok(90.0, 94.5) == (True, 94.5)
        assert W.call_rise_ok(90.0, 94.49) == (False, 94.5)

    def test_no_close_is_unknown_not_false(self):
        assert W.call_rise_ok(90.0, None) == (None, 94.5)

    def test_production_threshold_is_five_percent(self):
        assert PROD_CONFIG["call_min_rise_pct"] == 5.0 and PROD_CONFIG["call_dte_range"] == (30, 50)
        assert PROD_CONFIG["total_cap_pct"] == 60.0
        assert "per_name_cap_pct" not in PROD_CONFIG and "contracts" not in PROD_CONFIG


class TestUniverseExit:
    """v3.2（v0.45.749，用户 11-06「只开 NVDA 的」）：名单只管**新开仓**；退出名单的标的，已开的那笔照常走完。"""

    def test_production_universe_is_nvda_only(self):
        assert PROD_CONFIG["universe"] == ["NVDA"]

    def test_a_held_name_outside_the_universe_settles_sells_its_call_and_is_never_reopened(self, pinned_config, stub_close):
        W.run_for_date(D0, contracts_fn=contracts_for({D0: {"AAA": chain(100.0, STD_PUTS)}}), closes_fn=closes_for({}))
        pinned_config.update(universe=["BBB"], accept_price={"BBB": None}, total_cap_pct=60.0)   # AAA 退出名单
        d1 = "2027-01-19"
        stub_close["AAA"] = 95.0
        aaa = chain(95.0, [call(96, 3.0, exp="2027-02-16")] + [put(85, 1.5, exp="2027-03-19")])
        W.reset_stats()
        r = W.run_for_date(d1, contracts_fn=contracts_for({d1: {"AAA": aaa}}), closes_fn=closes_for({PUT_EXP: 88.0}))
        got = [(e["ticker"], e["event"]) for e in r["events"]]
        assert got == [("AAA", "put_assigned"), ("AAA", "call_sold")]          # 照常接货、卖 call；不再给 AAA 开新 put
        s = W.stats()
        assert s["chain_total"] == 2 and s["chain_missing"] == 1               # AAA 的链（盯市 / 卖 call 用）也计入；BBB 取不到
        assert any(x["ticker"] == "BBB" and x["reason"] == "no_chain" for x in r["skipped"])


class TestSettleBoundaries:
    def test_close_equal_to_put_strike_is_not_assigned(self):
        assert W.settle_put(90.0, 90.0) == "expired"
        assert W.settle_put(90.0, 89.99) == "assigned"

    def test_close_equal_to_call_strike_is_not_called_away(self):
        assert W.settle_call(105.0, 105.0) == "expired"
        assert W.settle_call(105.0, 105.01) == "called_away"

    def test_annual_yield_is_cash_secured_basis(self):
        assert W.annual_yield(2.0, 90.0, 72) == pytest.approx(2.0 / 90.0 * 365 / 72 * 100)

    def test_mark_needs_a_two_sided_quote(self):
        assert W.mark_of(put(90, 2.0, ask=2.2)) == pytest.approx(2.1)
        assert W.mark_of(put(90, 0.0, ask=0.2)) is None
        assert W.mark_of(None) is None


# ───────────────────────────── 账本生命周期 ─────────────────────────────

def _state():
    return W.load_state()


def _lot():
    return {l["ticker"]: l for l in _state()["lots"]}            # 只在每只至多一个循环的用例里用


class TestLifecycle:
    def _open(self, extra=None):
        table = {D0: {"AAA": chain(100.0, STD_PUTS + (extra or []))}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        return table, r

    def test_day_one_sells_the_put_at_bid_and_books_the_premium(self):
        _, r = self._open()
        assert [e["event"] for e in r["events"]] == ["put_sold"]
        e = r["events"][0]
        assert e["strike"] == 90.0 and e["premium"] == 2.0 and e["accept_price_source"] == "placeholder"
        assert e["annual_yield_pct"] == pytest.approx(round(W.annual_yield(2.0, 90.0, 72), 2))
        st = _state()
        assert st["meta"]["cash"] == 100_200.0                       # 100000 + 2.00 × 100
        row = st["equity"][-1]
        # 净值 = 现金 − 负债（mid = (2.0 + 2.08)/2 = 2.04）→ 100200 − 204 = 99996
        assert row["nav"] == pytest.approx(99_996.0) and row["reserved_puts"] == 9_000.0
        assert _lot()["AAA"]["state"] == "put"

    def test_no_second_put_when_the_total_cap_has_no_room(self):
        table, _ = self._open()                                          # 10% 额度、一张 90 已占 9000
        r2 = W.run_for_date("2026-11-05", contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert [e["event"] for e in r2["events"]] == [] and len(_state()["lots"]) == 1
        assert [x["reason"] for x in r2["skipped"]] == ["total_cap"]

    def test_adding_opens_a_second_cycle_for_the_same_name_when_room_allows(self, pinned_config):
        """v3.1（用户 11-06「允许加仓」）：已有未到期 put 不再挡；额度够就再开一笔，作为同一只的另一个循环。"""
        table, _ = self._open()
        pinned_config["total_cap_pct"] = 20.0                            # 2 万 − 已占 9000 ⇒ 再容一张 90
        d1 = "2026-11-05"
        r = W.run_for_date(d1, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert [(e["event"], e["cycle"], e["contracts"]) for e in r["events"]] == [("put_sold", f"AAA-{d1}", 1)]
        cycles = sorted(l["cycle"] for l in _state()["lots"])
        assert cycles == [f"AAA-{D0}", f"AAA-{d1}"]
        assert _state()["equity"][-1]["reserved_puts"] == 18_000.0
        assert _state()["meta"]["cash"] == pytest.approx(100_000 + 200 + 200)

    def test_at_most_one_new_put_per_name_per_day(self):
        """同日重跑时额度里若还有空（这里换了一张更便宜的档），也不再开第二笔：循环号 = 标的-日期，一天只能有一个。"""
        table, _ = self._open()                                          # 9000 已占，剩约 1000
        cheap = {D0: {"AAA": chain(100.0, STD_PUTS + [put(5, 0.3)])}}    # 5 的档一张只占 500
        r = W.run_for_date(D0, contracts_fn=contracts_for(cheap), closes_fn=closes_for({}))
        assert r["events"] == [] and len(_state()["lots"]) == 1

    def test_each_cycle_settles_on_its_own(self, pinned_config):
        table, _ = self._open()
        pinned_config["total_cap_pct"] = 20.0
        d1 = "2026-11-05"
        later = [put(85, 1.5, exp="2027-01-22", sym="AAA270122P00085000")]  # 第二笔：别的行权价、晚一周到期
        W.run_for_date(d1, contracts_fn=contracts_for({**table, d1: {"AAA": chain(100.0, later)}}), closes_fn=closes_for({}))
        d2 = "2027-01-19"
        r = W.run_for_date(d2, contracts_fn=contracts_for({d2: {"AAA": chain(87.0, [])}}),
                           closes_fn=closes_for({PUT_EXP: 88.0}))
        assert [(e["event"], e["cycle"]) for e in r["events"]] == [("put_assigned", f"AAA-{D0}")]
        st = {l["cycle"]: l["state"] for l in _state()["lots"]}
        assert st == {f"AAA-{D0}": "shares", f"AAA-{d1}": "put"}            # 01-22 那笔还没到期，不受影响

    def test_expired_worthless_keeps_the_premium_and_frees_the_name(self):
        table, _ = self._open()
        d1 = "2027-01-19"
        nxt = [put(90, 1.5, exp="2027-03-19")]                          # 新一轮：DTE 59，在窗口内
        t2 = {**table, d1: {"AAA": chain(105.0, nxt)}}
        r = W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 104.0}))
        assert [e["event"] for e in r["events"]] == ["put_expired", "put_sold"]     # 收盘 104 > 90 ⇒ 作废；同一轮无仓 ⇒ 重开
        assert r["events"][0]["premium"] == 2.0 and r["events"][1]["premium"] == 1.5
        # 现金：100000 + 200（第一张权利金，作废不退）+ 150（第二张）；作废没有任何现金流
        assert _state()["meta"]["cash"] == pytest.approx(100_000 + 200 + 150)
        assert _lot()["AAA"]["put"]["expiry"] == "2027-03-19"

    def test_assigned_buys_shares_at_strike_then_sells_a_call_once_risen(self, stub_close):
        table, _ = self._open()
        d1 = "2027-01-19"
        stub_close["AAA"] = 95.0                                        # 截止场次收盘 95 ≥ 90 × 1.05 = 94.5
        calls = [call(93, 5.0, exp="2027-02-16"), call(96, 3.0, exp="2027-02-16"), call(100, 1.0, exp="2027-02-16")]
        t2 = {**table, d1: {"AAA": chain(95.0, calls)}}
        r = W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 88.0}))
        evs = {e["event"]: e for e in r["events"]}
        assert "put_assigned" in evs and evs["put_assigned"]["close"] == 88.0
        # 93 低于现价 95（价内）不参与；96 与 100 同 IV ⇒ 年化高的 96
        e = evs["call_sold"]
        assert e["strike"] == 96.0 and e["basis_floor"] == 88.0 and e["trigger"] == 94.5 and e["close"] == 95.0
        assert e["rule_version"] == W._VERSION and e["iv_rv"] == 1.25
        lot = _lot()["AAA"]
        assert lot["state"] == "shares" and lot["shares"]["n"] == 100 and lot["call"]["strike"] == 96.0
        assert lot["call"]["rule_version"] == W._VERSION
        # v0.45.809：call 开仓同样记 bid / ask / mid（成交仍按 bid）：96 call bid 3.0、ask 3.12 ⇒ mid 3.06、多 $6
        assert e["fill"] == {"bid": 3.0, "ask": 3.12, "mid": 3.06, "mid_gap_usd": 6.0} and lot["call"]["fill"] == e["fill"]
        # 现金：100000 + 200（put 权利金）− 9000（接货）+ 300（call 权利金）
        assert _state()["meta"]["cash"] == pytest.approx(100_000 + 200 - 9_000 + 300)

    def test_no_call_until_the_close_has_risen_five_percent(self, stub_close):
        table, _ = self._open()
        d1 = "2027-01-19"
        stub_close["AAA"] = 94.0                                        # < 94.5
        calls = [call(96, 3.0, exp="2027-02-16")]
        t2 = {**table, d1: {"AAA": chain(94.0, calls)}}
        r = W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 88.0}))
        assert [e["event"] for e in r["events"]] == ["put_assigned"]
        sk = [x for x in r["skipped"] if x["leg"] == "call"][0]
        assert sk["reason"] == "not_risen" and sk["trigger"] == 94.5 and sk["close"] == 94.0
        stub_close["AAA"] = 95.0
        d2 = "2027-01-20"
        r = W.run_for_date(d2, contracts_fn=contracts_for({**t2, d2: {"AAA": chain(95.0, calls)}}),
                           closes_fn=closes_for({PUT_EXP: 88.0}))
        assert [e["event"] for e in r["events"]] == ["call_sold"]

    def test_missing_close_is_its_own_reason(self):
        table, _ = self._open()
        d1 = "2027-01-19"
        t2 = {**table, d1: {"AAA": chain(95.0, [call(96, 3.0, exp="2027-02-16")])}}
        r = W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 88.0}))
        assert [x["reason"] for x in r["skipped"] if x["leg"] == "call"] == ["no_close"]

    def test_call_side_rv_failure_is_counted_and_skipped(self):
        table, _ = self._open()
        d1 = "2027-01-19"
        t2 = {**table, d1: {"AAA": chain(95.0, [call(96, 3.0, exp="2027-02-16")])}}
        W.reset_stats()
        r = W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 88.0}),
                           rv_fn=lambda tk, d: (None, "boom"))
        sk = [x for x in r["skipped"] if x["leg"] == "call"][0]
        assert sk["reason"] == "no_rv" and sk["detail"] == "boom"
        s = W.stats()
        assert s["rv_total"] == 1 and s["all_rv_missing"] is True

    def test_called_away_closes_the_cycle_with_the_exact_pnl(self, stub_close):
        table, _ = self._open()
        d1 = "2027-01-19"
        stub_close["AAA"] = 95.0
        calls = [call(96, 3.0, exp="2027-02-16")]
        t2 = {**table, d1: {"AAA": chain(95.0, calls)}}
        W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 88.0}))
        d2 = "2027-02-17"
        r = W.run_for_date(d2, contracts_fn=contracts_for({**t2, d2: {"AAA": chain(97.0, [])}}),
                           closes_fn=closes_for({"2027-02-16": 97.0}))
        ev = next(e for e in r["events"] if e["event"] == "call_called_away")
        # 一圈盈亏 = (96 − 90) × 100 + (2.0 + 3.0) × 100 = 600 + 500 = 1100
        assert ev["cycle_pnl_usd"] == pytest.approx(1100.0)
        assert "AAA" not in _lot() or _lot()["AAA"]["state"] == "put"      # 同一轮若有合格 put 会重开；这里链为空 ⇒ 无仓
        # 现金：100000 + 200 − 9000 + 300 + 9600（按 96 被叫走）
        assert _state()["meta"]["cash"] == pytest.approx(100_000 + 200 - 9_000 + 300 + 9_600)

    def test_call_expired_keeps_the_shares_and_sells_the_next_call(self, stub_close):
        table, _ = self._open()
        d1 = "2027-01-19"
        stub_close["AAA"] = 95.0
        c1 = [call(96, 3.0, exp="2027-02-16")]
        t2 = {**table, d1: {"AAA": chain(95.0, c1)}}
        W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 88.0}))
        d2 = "2027-02-17"
        c2 = [call(97, 2.5, exp="2027-03-19")]
        r = W.run_for_date(d2, contracts_fn=contracts_for({**t2, d2: {"AAA": chain(95.0, c2)}}),
                           closes_fn=closes_for({"2027-02-16": 95.5}))
        names = [e["event"] for e in r["events"]]
        assert names == ["call_expired", "call_sold"]
        assert _lot()["AAA"]["call"]["strike"] == 97.0 and _lot()["AAA"]["premiums"] == pytest.approx(2.0 + 3.0 + 2.5)

    def test_nav_identity_holds_with_shares_and_a_short_call(self, stub_close):
        table, _ = self._open()
        d1 = "2027-01-19"
        stub_close["AAA"] = 95.0
        c1 = [call(96, 3.0, ask=3.2, exp="2027-02-16")]
        t2 = {**table, d1: {"AAA": chain(95.0, c1)}}
        r = W.run_for_date(d1, contracts_fn=contracts_for(t2), closes_fn=closes_for({PUT_EXP: 88.0}))
        row = _state()["equity"][-1]
        cash = 100_000 + 200 - 9_000 + 300
        # 持股 100 × 95、call 负债 mid 3.1 × 100
        assert row["nav"] == pytest.approx(cash + 9_500 - 310) and r["nav"] == row["nav"]


# ───────────────────────────── 结算时点 ─────────────────────────────

class TestSettlementTiming:
    def _open(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        return table

    def test_not_settled_on_the_expiry_day_itself(self):
        table = self._open()
        r = W.run_for_date(PUT_EXP, contracts_fn=contracts_for({**table, PUT_EXP: {"AAA": chain(80.0, [])}}),
                           closes_fn=closes_for({PUT_EXP: 80.0}))
        assert [e["event"] for e in r["events"]] == [] and _lot()["AAA"]["state"] == "put"

    def test_missing_close_defers_and_names_the_reason_without_touching_cash(self):
        table = self._open()
        cash0 = _state()["meta"]["cash"]
        r = W.run_for_date("2027-01-19", contracts_fn=contracts_for({**table, "2027-01-19": {"AAA": chain(80.0, [])}}),
                           closes_fn=closes_for({}))
        assert r["deferred"] == [{"ticker": "AAA", "leg": "put", "expiry": PUT_EXP, "reason": "bars_unavailable"}]
        assert _state()["meta"]["cash"] == cash0
        assert _lot()["AAA"]["put"]["settle_deferred_since"] == "2027-01-19"

    def test_a_close_from_the_wrong_session_is_never_used(self):
        table = self._open()

        def prior_day_close(tk, settle_date, as_of=None):
            return {"price": 80.0, "session": "2027-01-14", "source": "x", "reason": None}   # 前一天的价
        r = W.run_for_date("2027-01-19", contracts_fn=contracts_for({**table, "2027-01-19": {"AAA": chain(80.0, [])}}),
                           closes_fn=prior_day_close)
        assert r["deferred"] and r["deferred"][0]["reason"] == "wrong_session"
        assert _lot()["AAA"]["state"] == "put"                      # 没有按 80 接货

    def test_deferred_name_gets_no_new_call_or_put_that_night(self):
        table = self._open()
        W.run_for_date("2027-01-19", contracts_fn=contracts_for({**table, "2027-01-19": {"AAA": chain(80.0, STD_PUTS)}}),
                       closes_fn=closes_for({}))
        assert _lot()["AAA"]["state"] == "put" and len(_state()["events"]) == 1       # 只有开仓那一条

    def test_deferred_name_is_not_added_to_even_with_room(self, pinned_config):
        """v3.1：额度够、允许加仓，但那一只的到期收盘还没拿到 ⇒ 当天不加，原因记 settle_deferred。"""
        table = self._open()
        pinned_config["total_cap_pct"] = 40.0
        r = W.run_for_date("2027-01-19", contracts_fn=contracts_for({**table, "2027-01-19": {"AAA": chain(100.0, [put(90, 2.0, exp="2027-03-19")])}}),
                           closes_fn=closes_for({}))
        assert r["events"] == [] and len(_state()["lots"]) == 1
        assert [(x["leg"], x["reason"]) for x in r["skipped"]] == [("put", "settle_deferred")]

    def test_deferred_then_settled_on_a_later_run(self):
        table = self._open()
        t = {**table, "2027-01-19": {"AAA": chain(80.0, [])}, "2027-01-20": {"AAA": chain(80.0, [])}}
        W.run_for_date("2027-01-19", contracts_fn=contracts_for(t), closes_fn=closes_for({}))
        r = W.run_for_date("2027-01-20", contracts_fn=contracts_for(t), closes_fn=closes_for({PUT_EXP: 80.0}))
        assert [e["event"] for e in r["events"]] == ["put_assigned"]
        assert "settle_deferred_since" not in (_lot()["AAA"].get("put") or {})


# ───────────────────────────── 额度与排序 ─────────────────────────────

class TestCaps:
    def test_fills_the_total_cap_with_as_many_contracts_as_fit(self, pinned_config):
        """v3：没有单只上限、张数不固定——60% × 10 万 = 6 万 ⇒ 90 的 put 开 6 张（再多一张 63000 > 60000）。"""
        pinned_config["total_cap_pct"] = 60.0
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        e = r["events"][0]
        assert e["contracts"] == 6 and _lot()["AAA"]["contracts"] == 6
        assert _state()["meta"]["cash"] == pytest.approx(100_000 + 6 * 200)
        assert _state()["equity"][-1]["reserved_puts"] == 54_000.0

    def test_the_best_name_fills_first_and_the_next_gets_what_is_left(self, pinned_config):
        pinned_config.update(universe=["AAA", "BBB"], accept_price={"AAA": None, "BBB": None}, total_cap_pct=60.0)
        bbb = [{**put(50, 1.5), "symbol": "BBB270115P00050000"}]               # 现价 60 ⇒ 接货价 54
        table = {D0: {"AAA": chain(100.0, [put(90, 4.0)]), "BBB": chain(60.0, bbb)}}
        assert W.annual_yield(4.0, 90, 72) > W.annual_yield(1.5, 50, 72)        # AAA 综合分高
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        got = [(e["ticker"], e["contracts"]) for e in r["events"] if e["event"] == "put_sold"]
        assert got == [("AAA", 6), ("BBB", 1)]                                 # 54000 后剩 6000 ⇒ 50 的一张

    def test_cash_bounds_the_size_when_the_cap_is_looser(self, pinned_config):
        pinned_config["total_cap_pct"] = 200.0                                  # 额度容得下 22 张；现金担保只够 11 张
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert r["events"][0]["contracts"] == 11
        assert W.put_size(90.0, 2.0, 100_000.0, 0.0, 100_000.0, 0.0) == (22, 11)

    def test_total_cap_blocks_the_name_that_does_not_fit(self, pinned_config):
        pinned_config.update(universe=["AAA", "BBB"], accept_price={"AAA": None, "BBB": None}, total_cap_pct=12.0)
        bbb = [{**p, "symbol": p["symbol"].replace("AAA", "BBB")} for p in STD_PUTS]
        table = {D0: {"AAA": chain(100.0, STD_PUTS), "BBB": chain(100.0, bbb)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert sum(e["event"] == "put_sold" for e in r["events"]) == 1                # 9000 ≤ 12000，再加 9000 超
        assert any(s["reason"] == "total_cap" for s in r["skipped"])

    def test_higher_score_gets_the_scarce_budget_first(self, pinned_config):
        pinned_config.update(universe=["AAA", "BBB"], accept_price={"AAA": None, "BBB": None}, total_cap_pct=12.0)
        rich = [{**put(90, 4.0), "symbol": "BBB270115P00090000"}]                # BBB 权利金高一倍
        table = {D0: {"AAA": chain(100.0, [put(90, 2.0)]), "BBB": chain(100.0, rich)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        sold = [e["ticker"] for e in r["events"] if e["event"] == "put_sold"]
        assert sold == ["BBB"]                                                    # 名额只够一只 ⇒ 综合分高的先开

    def test_scarce_budget_follows_the_score_not_the_yield(self, pinned_config):
        pinned_config.update(universe=["AAA", "BBB"], accept_price={"AAA": None, "BBB": None}, total_cap_pct=12.0)
        aaa = [put(90, 2.2, iv=0.21)]                                              # 年化高、IV/RV 1.05
        bbb = [{**put(90, 2.0, iv=0.30), "symbol": "BBB270115P00090000"}]          # 年化低、IV/RV 1.5
        table = {D0: {"AAA": chain(100.0, aaa), "BBB": chain(100.0, bbb)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert [e["ticker"] for e in r["events"] if e["event"] == "put_sold"] == ["BBB"]
        e = r["events"][0]
        assert e["iv_rv"] == 1.5 and e["rv_pct"] == RV and e["iv_pct"] == 30.0 and e["rule_version"] == W._VERSION
        assert _lot()["BBB"]["put"]["rule_version"] == W._VERSION
        assert e["score"] == pytest.approx(round(W.annual_yield(2.0, 90, 72) * 1.5, 4))

    def test_cap_counts_held_shares_at_todays_price_not_the_assigned_price(self, pinned_config, stub_close):
        """持股 + 未到期 call 的那一只，卖 call 那步不取链；额度若按开仓前那一遍估（价 = 接货价 90），
        股价已涨到 150 时会少算 6000 的持股市值、多开一笔。额度要按当天取到的价（v0.45.750 二次检查发现）。"""
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        d1 = "2027-01-19"
        stub_close["AAA"] = 95.0
        t = {**table, d1: {"AAA": chain(95.0, [call(96, 3.0, ask=3.2, exp="2027-02-26")])}}
        W.run_for_date(d1, contracts_fn=contracts_for(t), closes_fn=closes_for({PUT_EXP: 88.0}))
        assert _lot()["AAA"]["call"]["strike"] == 96.0                          # 持股 100 + 未到期 call
        pinned_config["total_cap_pct"] = 25.0
        d2 = "2027-01-20"
        deep_itm_call = call(96, 54.0, ask=54.4, exp="2027-02-26")                # 今天的 call 报价（mid 54.2）
        t[d2] = {"AAA": chain(150.0, [put(130, 3.0, exp="2027-03-19"), deep_itm_call])}
        r = W.run_for_date(d2, contracts_fn=contracts_for(t), closes_fn=closes_for({}))
        # 真实：NAV = 91500 + 15000 − 5420 = 101080 ⇒ 额度 25270 − 持股 15000 = 10270 < 13000 ⇒ 不开
        assert [e["event"] for e in r["events"]] == []
        assert [x["reason"] for x in r["skipped"]] == ["total_cap"]

    def test_sizing_estimate_uses_todays_quote_but_does_not_write_the_mark(self):
        leg = {"symbol": "X", "premium": 3.0, "last_mark": 3.1, "last_mark_date": D0, "stale_days": 0}
        lots = {"c": {"ticker": "AAA", "contracts": 1, "call": leg, "put": None, "shares": None}}
        chains = {"AAA": chain(150.0, [{"symbol": "X", "bid": 54.0, "ask": 54.4}])}
        est = W._nav_estimate(0.0, lots, chains, None)
        assert est["liability"] == pytest.approx(5_420.0)
        assert leg["last_mark"] == 3.1 and leg["last_mark_date"] == D0       # 估额度不动 mark

    def test_cap_numerator_falls_back_to_the_last_marked_price_before_the_assigned_price(self):
        lots = {"c": {"ticker": "AAA", "contracts": 1, "put": None,
                      "shares": {"n": 100, "assigned_price": 90.0, "last_price": 120.0}}}
        assert W._reserved_and_shares(lots, {"prices": {}}) == pytest.approx(12_000.0)

    def test_user_accept_price_overrides_the_placeholder(self, pinned_config):
        pinned_config["accept_price"] = {"AAA": 86.0}
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        e = r["events"][0]
        assert e["strike"] == 85.0 and e["accept_price_source"] == "user" and e["accept_price"] == 86.0


# ───────────────────────────── 账本安全 ─────────────────────────────

class TestLedgerSafety:
    def _files(self):
        d = W._state_dir()
        return {p.name: p.read_bytes() for p in sorted(d.glob("*"))}

    def test_same_day_rerun_is_byte_identical(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        first = self._files()
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert self._files() == first

    def test_rerun_after_a_crash_between_events_and_the_rest_does_not_duplicate_events(self):
        """事件先落盘、持仓 / 净值 / meta 后写：中途崩了再跑，同一笔事件会被重新生成——去重键必须挡住它。"""
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        d = W._state_dir()
        for name in ("lots.jsonl", "equity_curve.jsonl", "meta.json"):          # 模拟：事件写了，后面三份没写成
            (d / name).unlink()
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        evs = ledger_io.load_jsonl(d / "events.jsonl")
        assert [e["event"] for e in evs] == ["put_sold"]
        assert W.load_state()["meta"]["cash"] == 100_200.0

    def test_chain_failure_is_recorded_not_swallowed(self):
        def boom(tk, as_of):
            raise RuntimeError("cboe down")
        r = W.run_for_date(D0, contracts_fn=boom, closes_fn=closes_for({}))
        assert r["skipped"][0]["reason"] == "no_chain" and "cboe down" in r["skipped"][0]["detail"]
        run = _state()["meta"]["last_run"]
        assert run["skipped"][0]["reason"] == "no_chain" and "AAA" in run["chain_errors"]

    def test_missing_state_dir_reads_as_unavailable_not_empty(self):
        st = W.load_state()
        assert st == {"available": False, "state_reason": "no_state_dir"}
        assert W.kpis()["available"] is False and "不可得" in W.render_markdown()

    def test_corrupt_meta_stops_the_run_instead_of_resetting_cash(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        (W._state_dir() / "meta.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(ledger_io.LedgerCorrupt):
            W.run_for_date("2026-11-05", contracts_fn=contracts_for(table), closes_fn=closes_for({}))

    def test_non_finite_numbers_never_reach_the_ledger(self):
        with pytest.raises(ValueError):
            W._scrub({"a": {"b": [1.0, float("nan")]}})
        bad = [{**put(90, 2.0), "bid": float("nan")}]
        r = W.run_for_date(D0, contracts_fn=contracts_for({D0: {"AAA": chain(100.0, bad)}}), closes_fn=closes_for({}))
        assert r["events"] == [] and r["skipped"][0]["reason"] == "no_bid"
        for f in W._state_dir().glob("*.jsonl"):
            assert "NaN" not in f.read_text(encoding="utf-8")

    def test_kpis_and_markdown_describe_the_ledger(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        k = W.kpis()
        assert k["n_put_sold"] == 1 and k["premium_collected_usd"] == 200.0 and k["n_assigned"] == 0
        md = W.render_markdown()
        assert "只记录，非检验" in md and "AAA" in md


# ───────────────────────────── 盘中开仓（v0.45.810） ─────────────────────────────

D_LIVE = "2026-12-01"            # ≥ OPEN_PHASE_FROM 的交易日（周二）：mark 阶段会核对盘中那一轮


def live(spot, contracts, day=D_LIVE, live_=True, vintage=None):
    return {"underlying_price": spot, "contracts": contracts, "session_live": live_,
            "vintage_date": vintage or day, "payload_last_trade_time": f"{day}T15:14:00"}


LIVE_PUTS = [put(90, 2.0, exp="2027-02-05", sym="AAA270205P00090000")]   # D_LIVE 起 66 天，落在夹具窗口 55~90


class TestIntradayOpen:
    """开仓只在 phase="open"（盘中）且报价是今天盘中的；收盘后 mark 只结算 + 盯市 + 净值，并核对盘中那一轮跑没跑。"""

    def _open(self, chain_=None):
        ch = chain_ or live(100.0, LIVE_PUTS)
        return W.run_for_date(D_LIVE, contracts_fn=contracts_for({D_LIVE: {"AAA": ch}}),
                              closes_fn=closes_for({}), phase="open")

    def test_open_phase_sells_at_the_intraday_bid_and_writes_no_equity_row(self):
        r = self._open()
        assert [e["event"] for e in r["events"]] == ["put_sold"]
        e = r["events"][0]
        assert e["premium"] == 2.0 and e["phase"] == "open" and e["quote_time"] == f"{D_LIVE}T15:14:00"
        assert e["rule_version"] == W._VERSION == "0.45.877"
        st = _state()
        assert st["equity"] == [] and st["meta"]["cash"] == 100_200.0
        rec = st["meta"]["last_open_run"]
        assert rec["date"] == D_LIVE and rec["outcome"] == "ran" and rec["stats"]["runs"] >= 1
        assert st["meta"].get("last_run_date") is None                 # 收盘口径的「这天跑完了」只由 mark 写

    @pytest.mark.parametrize("ch", [live(100.0, LIVE_PUTS, live_=False),
                                    live(100.0, LIVE_PUTS, vintage="2026-11-30")])
    def test_open_phase_refuses_a_quote_that_is_not_todays_intraday(self, ch):
        r = self._open(ch)
        assert r["events"] == [] and [x["reason"] for x in r["skipped"]] == ["quote_not_intraday"]

    def test_mark_phase_never_opens_but_marks_and_writes_the_equity_row(self):
        r = W.run_for_date(D_LIVE, contracts_fn=contracts_for({D_LIVE: {"AAA": live(100.0, LIVE_PUTS, live_=False)}}),
                           closes_fn=closes_for({}), phase="mark")
        assert r["events"] == [] and _state()["lots"] == []
        assert [row["date"] for row in _state()["equity"]] == [D_LIVE]

    def test_open_then_mark_the_same_day(self):
        self._open()
        closing = live(101.0, [put(90, 1.8, ask=1.9, exp="2027-02-05", sym="AAA270205P00090000")], live_=False)
        r = W.run_for_date(D_LIVE, contracts_fn=contracts_for({D_LIVE: {"AAA": closing}}),
                           closes_fn=closes_for({}), phase="mark")
        assert r["events"] == []
        lot = _lot()["AAA"]
        assert lot["put"]["last_mark"] == pytest.approx(1.85) and lot["put"]["premium"] == 2.0
        row = _state()["equity"][-1]
        assert row["nav"] == pytest.approx(100_200.0 - 185.0) and row["n_events"] == 1   # 盘中那笔算进当天
        assert W.stats()["open_missing"] == 0

    def test_mark_reports_open_missing_when_the_intraday_run_left_no_record(self):
        W.run_for_date(D_LIVE, contracts_fn=contracts_for({}), closes_fn=closes_for({}), phase="mark")
        s = W.stats()
        assert s["open_missing"] == 1 and any(i["kind"] == "open_missing" for i in s["items"])

    @pytest.mark.parametrize("outcome", ["outside_window", "error"])
    def test_mark_reports_open_missing_when_the_intraday_run_did_not_trade(self, outcome):
        W.record_open_outcome(D_LIVE, outcome, "x")
        W.run_for_date(D_LIVE, contracts_fn=contracts_for({}), closes_fn=closes_for({}), phase="mark")
        assert W.stats()["open_missing"] == 1

    def test_no_check_before_the_switch_date(self):
        W.run_for_date(D0, contracts_fn=contracts_for({}), closes_fn=closes_for({}), phase="mark")
        assert W.stats()["open_missing"] == 0

    def test_intraday_failures_are_carried_into_the_evening_counters(self):
        self._open(None)
        W.reset_stats()                                                  # 晚上是另一个进程：计数从零开始
        meta = ledger_io.load_json(W._paths()["meta"])
        meta["last_open_run"]["stats"].update(run_errors=1, rv_total=1, rv_missing=1, all_chains_missing=True,
                                              chain_total=1, items=[{"kind": "run_error", "detail": "boom"}])
        ledger_io.write_json(W._paths()["meta"], meta)
        W.run_for_date(D_LIVE, contracts_fn=contracts_for({}), closes_fn=closes_for({}), phase="mark")
        s = W.stats()
        assert s["run_errors"] == 1 and s["all_rv_missing"] is True and s["open_chains_missing"] == 1
        assert s["open_missing"] == 0 and any(i["kind"] == "open:run_error" for i in s["items"])

    def test_a_later_outside_window_trigger_does_not_overwrite_a_successful_run(self):
        self._open()
        W.record_open_outcome(D_LIVE, "outside_window", "launchd 唤醒后补触发")
        assert _state()["meta"]["last_open_run"]["outcome"] == "ran"

    def test_unknown_phase_is_rejected(self):
        with pytest.raises(ValueError):
            W.run_for_date(D_LIVE, phase="close")


class TestAutoClose:
    """v5（v0.45.850）：盘中、开新仓之前，未到期 put 的 ask ≤ 权利金 × 10% ⇒ 按 ask 买回；判不了的看得见、绝不平。"""

    SYM = "AAA270205P00090000"
    D2 = "2026-12-02"

    def _open_then(self, quote, *, spot=100.0, phase="open", expect_open=True, **kw):
        if expect_open:
            r = W.run_for_date(D_LIVE, contracts_fn=contracts_for({D_LIVE: {"AAA": live(100.0, LIVE_PUTS)}}),
                               closes_fn=closes_for({}), phase="open")
            assert [e["event"] for e in r["events"]] == ["put_sold"]
        cs = ([dict(put(90, 1.0, exp="2027-02-05", sym=self.SYM), **quote)] if quote is not None else [])
        cs += [put(85, 1.5, exp="2027-02-05", sym="AAA270205P00085000")]           # 够格新开的另一档
        table = {self.D2: {"AAA": live(spot, cs, day=self.D2, **kw)}}
        return W.run_for_date(self.D2, contracts_fn=contracts_for(table), closes_fn=closes_for({}), phase=phase)

    def test_exactly_at_the_limit_closes_at_the_ask_and_does_not_reopen(self):
        r = self._open_then({"bid": 0.15, "ask": 0.2})                              # 2.0 × 10% = 0.2
        e, = r["events"]
        assert e["event"] == "put_closed_auto" and e["close_price"] == 0.2 and e["realized_usd"] == 180.0
        assert e["rule_version"] == W._VERSION and e["open_rule_version"] == W._VERSION
        assert e["quote_time"] == f"{self.D2}T15:14:00" and e["cycle"] == f"AAA-{D_LIVE}"
        st = _state()
        assert st["lots"] == [] and st["meta"]["cash"] == pytest.approx(100_200.0 - 20.0)
        assert [x["reason"] for x in r["skipped"]] == ["closed_today"]
        k = W.kpis()
        assert k["premium_collected_usd"] == 200.0 and k["buyback_cost_usd"] == 20.0
        assert k["n_put_closed_auto"] == 1 and k["cycles_closed"] == 1 and k["n_put_closed_manual"] == 0

    def test_one_cent_above_the_limit_is_held_and_not_reported(self):
        r = self._open_then({"bid": 0.15, "ask": 0.21})
        assert "put_closed_auto" not in [e["event"] for e in r["events"]] and r["close_unjudged"] == []
        assert f"AAA-{D_LIVE}" in {l["cycle"] for l in _state()["lots"]}

    def test_limit_has_no_float_hole(self):
        for prem in (4.7, 5.75, 7.4, 1.57, 0.3):
            assert W.close_limit(prem) == pytest.approx(prem / 10, abs=1e-9)
        assert 0.47 <= W.close_limit(4.7) + 1e-9

    def test_zero_bid_still_closes(self):
        """快归零的 put 的典型报价：bid 0 / ask 0.03。盯市判据 mark_of 不认它，这里必须认。"""
        assert W.mark_of({"bid": 0.0, "ask": 0.03}) is None
        assert self._open_then({"bid": 0.0, "ask": 0.03, "oi": 0})["events"][0]["close_price"] == 0.03

    @pytest.mark.parametrize("quote, spot, why", [
        ({"bid": 0.0, "ask": None}, 100.0, "no_ask"), ({"bid": 0.0, "ask": 0.0}, 100.0, "no_ask"),
        ({"bid": 0.3, "ask": 0.1}, 100.0, "bad_quote"), ({"bid": 0.0, "ask": 0.1}, 80.0, "ask_below_intrinsic"),
        ({"bid": 0.0, "ask": 0.1}, None, "no_price"), (None, 100.0, "contract_missing")])
    def test_untrustworthy_quotes_never_close_and_say_why(self, quote, spot, why):
        r = self._open_then(quote, spot=spot)
        assert "put_closed_auto" not in [e["event"] for e in r["events"]]
        u, = r["close_unjudged"]
        assert u["reason"] == why and u["reason"] in W.SKIP_REASONS
        assert _state()["meta"]["last_open_run"]["close_unjudged"] == [u]           # 页面从这里读

    def test_ask_exactly_at_intrinsic_is_not_a_bad_quote(self):
        """行权价 − 现价的浮点尾巴不许把恰好等于内在价值的卖价判成坏报价。"""
        assert 160 - 159.7 > 0.3
        assert W.put_buyback_ask({"bid": 0.2, "ask": 0.3}, 160.0, 159.7) == (0.3, None)
        assert W.put_buyback_ask({"bid": 0.2, "ask": 0.29}, 160.0, 159.7) == (None, "ask_below_intrinsic")

    def test_quote_that_is_not_todays_intraday_never_closes(self):
        r = self._open_then({"bid": 0.0, "ask": 0.01}, vintage="2026-11-24")
        assert r["events"] == [] and r["close_unjudged"][0]["reason"] == "quote_not_intraday"

    def test_mark_phase_never_closes(self):
        assert self._open_then({"bid": 0.0, "ask": 0.01}, phase="mark")["events"] == []

    def test_same_day_rerun_is_byte_identical(self):
        self._open_then({"bid": 0.0, "ask": 0.03})
        p = W._paths()
        before = {k: p[k].read_bytes() for k in ("lots", "events")}
        cash = _state()["meta"]["cash"]
        r = self._open_then({"bid": 0.0, "ask": 0.03}, expect_open=False)
        assert r["events"] == [] and [x["reason"] for x in r["skipped"]] == ["closed_today"]
        assert {k: p[k].read_bytes() for k in before} == before and _state()["meta"]["cash"] == cash

    def test_next_day_may_open_again(self):
        self._open_then({"bid": 0.0, "ask": 0.03})
        d3 = "2026-12-03"
        ch = live(100.0, [put(90, 2.0, exp="2027-02-05", sym=self.SYM)], day=d3)
        r = W.run_for_date(d3, contracts_fn=contracts_for({d3: {"AAA": ch}}), closes_fn=closes_for({}), phase="open")
        assert [e["event"] for e in r["events"]] == ["put_sold"]

    def test_expired_leg_waiting_for_settlement_is_left_alone(self):
        self._open_then({"bid": 1.0, "ask": 1.1})
        late = "2027-02-08"
        ch = live(100.0, [put(90, 0.0, ask=0.01, exp="2027-02-05", sym=self.SYM)], day=late)
        r = W.run_for_date(late, contracts_fn=contracts_for({late: {"AAA": ch}}), closes_fn=closes_for({}), phase="open")
        assert r["deferred"] and "put_closed_auto" not in [e["event"] for e in r["events"]]

    @pytest.mark.parametrize("held_ok", [True, False])
    def test_a_held_ticker_off_the_list_does_not_mask_the_listed_one_being_down(self, held_ok, monkeypatch):
        """AAA 退出名单、BBB 是名单：AAA 的链取得到，BBB 断了 ⇒ 仍算「名单整批取不到」（P2 的来源）。"""
        self._open_then({"bid": 1.0, "ask": 1.1})
        W.reset_stats()
        monkeypatch.setitem(W.CONFIG, "universe", ["BBB"])
        d3 = "2026-12-03"
        ch = live(100.0, [put(90, 1.0, exp="2027-02-05", sym=self.SYM)], day=d3) if held_ok else None
        W.run_for_date(d3, contracts_fn=contracts_for({d3: {"AAA": ch}}), closes_fn=closes_for({}), phase="open")
        s = W.stats()
        assert s["chain_total"] == 1 and s["all_chains_missing"] is True


class TestOpenEntry:
    """`sell_put_open.py --now`（手动入口，也是 v0.45.810 那份 plist 调的）：休市不跑不记；窗口外 / 抛了各记一笔；
    窗口内调 phase="open"。plist（v0.45.853 起按间隔跑 `--tick`）与代理。"""

    @staticmethod
    def _et(hh, mm, day=D_LIVE):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        y, m, d = map(int, day.split("-"))
        return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/New_York"))

    def test_holiday_exits_without_a_record(self):
        import sell_put_open as O
        assert O.run_now(self._et(15, 30), trading_day=lambda d: False) == O.EXIT_CLOSED
        assert "last_open_run" not in (W._load_meta() or {})

    def test_outside_window_records_and_does_not_trade(self):
        import sell_put_open as O
        called = []
        rc = O.run_now(self._et(17, 5), runner=lambda *a, **k: called.append(1), trading_day=lambda d: True)
        assert rc == O.EXIT_OUTSIDE and called == []
        assert W._load_meta()["last_open_run"]["outcome"] == "outside_window"

    def test_inside_window_runs_the_open_phase(self):
        import sell_put_open as O
        seen = []
        rc = O.run_now(self._et(15, 30), runner=lambda as_of, phase: seen.append((as_of, phase)) or {"events": []},
                       trading_day=lambda d: True)
        assert rc == O.EXIT_OK and seen == [(D_LIVE, "open")]

    def test_runner_exception_is_recorded(self):
        import sell_put_open as O

        def boom(*a, **k):
            raise RuntimeError("cboe down")
        assert O.run_now(self._et(15, 31), runner=boom, trading_day=lambda d: True) == O.EXIT_ERROR
        rec = W._load_meta()["last_open_run"]
        assert rec["outcome"] == "error" and "cboe down" in rec["detail"]

    @pytest.mark.parametrize("hh, mm, ok", [(15, 14, False), (15, 15, True), (15, 59, True), (16, 0, False)])
    def test_window_edges(self, hh, mm, ok):
        assert W.open_window_ok(self._et(hh, mm)) is ok

    def test_run_that_returned_without_touching_the_ledger_is_recorded_as_error(self):
        """`_run_for_date` 提前返回（meta.cash 非有限）时没有 ran：v0.45.853 前 `--now` 只打一行「成交 无」、退出码 0。"""
        import sell_put_open as O
        rc = O.run_now(self._et(15, 31), runner=lambda as_of, phase: {"as_of": as_of, "error": "cash not finite"},
                       trading_day=lambda d: True)
        assert rc == O.EXIT_ERROR
        rec = W._load_meta()["last_open_run"]
        assert rec["outcome"] == "error" and "cash not finite" in rec["detail"]

    def test_plist_runs_by_interval_with_no_local_clock_and_the_shared_proxy_env(self):
        """v0.45.810 的 plist 按生成那天的本机时差写死本机 13:30（= 冬天的 15:30 ET）；本机常年 UTC-7、美东要换钟 ⇒
        2027-03-15 起 13:30 触发时已是 16:30 ET。现在 plist 里不许有任何本机钟点，时段由 `tick` 按美东判。"""
        import llm_shadow_daily
        import sell_put_open as O
        doc = plistlib.loads(O.render_plist(python="/py/python3", script="/x/sell_put_open.py", log_dir="/l"))
        assert doc["Label"] == O.LABEL and doc["ProgramArguments"] == ["/py/python3", "/x/sell_put_open.py", "--tick"]
        assert doc["StartInterval"] == O.TICK_SEC == 60 and doc["RunAtLoad"] is True
        flat = json.dumps(doc)
        assert "StartCalendarInterval" not in doc and not [k for k in ("Hour", "Minute", "Weekday") if f'"{k}"' in flat]
        env = doc["EnvironmentVariables"]
        assert {k: env[k] for k in O.PROXY_ENV} == O.PROXY_ENV == llm_shadow_daily.PROXY_ENV
        assert "ALPHA_HIVE_HOME" not in env
        assert (doc["StandardOutPath"], doc["StandardErrorPath"]) == ("/l/sell_put_open.out.log", "/l/sell_put_open.err.log")

    def test_the_old_fixed_local_1330_misses_the_window_from_2027_03_15(self):
        """回归背景：同一个本机 13:30（UTC-7），美东换钟前最后一个交易日恰是 15:30 ET，换钟后第一个交易日已是 16:30 ET。"""
        before = datetime(2027, 3, 12, 13, 30, tzinfo=LOCAL).astimezone(ET_ZONE)
        after = datetime(2027, 3, 15, 13, 30, tzinfo=LOCAL).astimezone(ET_ZONE)
        assert (before.hour, before.minute) == (15, 30) and W.open_window_ok(before) is True
        assert (after.hour, after.minute) == (16, 30) and W.open_window_ok(after) is False

    def test_print_plist_points_at_this_file_and_ticks(self, capsys):
        import sell_put_open as O
        assert O.main(["--print-plist"]) == O.EXIT_OK
        doc = plistlib.loads(capsys.readouterr().out.encode())
        assert doc["ProgramArguments"][1:] == [str(Path(O.__file__).resolve()), "--tick"]

    def test_a_tick_that_raises_logs_one_line_and_exits_nonzero(self, monkeypatch, capsys):
        """`--tick` 没有终端：自己抛了（账本读不了 / 日历判不了）⇒ err 日志一行、退出码 1，下一分钟再核对。"""
        import sell_put_open as O

        def boom():
            raise RuntimeError("meta 坏了")
        monkeypatch.setattr(O, "tick", boom)
        assert O.main(["--tick"]) == O.EXIT_ERROR
        err = capsys.readouterr().err
        assert err.count("\n") == 1 and "--tick 抛了 RuntimeError: meta 坏了" in err


# ───────────────────────────── 盘中开仓的触发：每分钟核对、只按美东判（v0.45.853） ─────────────────────────────

ET_ZONE = ZoneInfo("America/New_York")
#: 本机（温哥华）常年 UTC-7——用固定偏移，不依赖跑测试那台机器的时区库（2026 年的 tzdata 才是常年 UTC-7）
LOCAL = timezone(timedelta(hours=-7))


def _trading(_d):
    return True


class TestOpenTick:
    """`sell_put_open.py --tick`：launchd 每分钟一次，时段只按美东判——15:30 前不动、休市不记、当天 ran / error 不再跑、
    15:30~15:59 先占后跑、过了窗口没记录 ⇒ outside_window 只记一次。下游：当晚 mark 阶段的 `open_missing`。"""

    @staticmethod
    def _et(hh, mm, day=D_LIVE):
        y, m, d = map(int, day.split("-"))
        return datetime(y, m, d, hh, mm, tzinfo=ET_ZONE)

    @staticmethod
    def _meta_bytes():
        return W._paths()["meta"].read_bytes()

    @staticmethod
    def _recording(calls, result=None):
        """只记调用、不写账本的 runner（= 跑完却没走到 `_finish_open` 的一轮）。"""
        def run(as_of, phase):
            calls.append((as_of, phase))
            return {"events": []} if result is None else result
        return run

    @staticmethod
    def _real(calls, expiry):
        """真跑账本 phase="open"（注入今天盘中的链）：跑成了由 `_finish_open` 把「先占」那笔盖成 ran。"""
        def run(as_of, phase):
            calls.append((as_of, phase))
            ch = live(100.0, [put(90, 2.0, exp=expiry)], day=as_of)
            return W.run_for_date(as_of, contracts_fn=contracts_for({as_of: {"AAA": ch}}),
                                  closes_fn=closes_for({}), phase=phase)
        return run

    @staticmethod
    def _mark(day):
        W.reset_stats()                                  # 晚上的扫描是另一个进程：计数从零开始
        W.run_for_date(day, contracts_fn=contracts_for({}), closes_fn=closes_for({}), phase="mark")
        return W.stats()

    @staticmethod
    def _minutes(start, end):
        """[start, end) 每 60 秒一个时刻；相位取 17 秒（StartInterval 从装上那一刻起算，不对齐整分）。"""
        t = start + timedelta(seconds=17)
        while t < end:
            yield t
            t += timedelta(minutes=1)

    @pytest.mark.parametrize("day, expiry, local_hm", [
        ("2026-12-01", "2027-02-05", "13:30"),      # 美东冬令时（UTC-5）：15:30 ET = 本机 13:30
        ("2027-03-15", "2027-05-21", "12:30"),      # 美东换钟后第一个交易日（UTC-4）：15:30 ET = 本机 12:30
    ])
    def test_a_whole_day_of_minute_ticks_opens_once_at_1530_et_in_both_offsets(self, day, expiry, local_hm):
        import sell_put_open as O
        calls, ran_at, codes, snap = [], [], set(), None
        y, m, d = map(int, day.split("-"))
        start = datetime(y, m, d, tzinfo=LOCAL)                     # 本机这一天 00:00 起，整整 24 小时
        runner = self._real(calls, expiry)
        for t in self._minutes(start, start + timedelta(days=1)):
            n = len(calls)
            codes.add(O.tick(t, runner=runner))                    # 真日历：两天都是交易日
            if len(calls) > n:
                ran_at.append(t)
                snap = self._meta_bytes()
        assert calls == [(day, "open")] and codes == {O.EXIT_OK}
        (t,) = ran_at
        assert t.astimezone(ET_ZONE).strftime("%H:%M") == "15:30" and t.strftime("%H:%M") == local_hm
        assert self._meta_bytes() == snap                           # 之后几百次核对一个字节都没写
        rec = W._load_meta()["last_open_run"]
        assert rec["date"] == day and rec["outcome"] == "ran"
        assert [e["event"] for e in _state()["events"]] == ["put_sold"]
        assert self._mark(day)["open_missing"] == 0

    def test_the_same_schedule_keeps_1530_et_across_the_march_switch_without_reinstalling(self):
        """装一次、不重装：周五（换钟前）本机 13:30 跑、周末不动、周一（换钟后）本机 12:30 跑——都是 15:30 ET。"""
        import sell_put_open as O
        calls, ran_at = [], []
        start = datetime(2027, 3, 12, tzinfo=LOCAL)
        runner = self._real(calls, "2027-05-21")
        for t in self._minutes(start, start + timedelta(days=4)):
            n = len(calls)
            O.tick(t, runner=runner)
            if len(calls) > n:
                ran_at.append(t)
        assert [c[0] for c in calls] == ["2027-03-12", "2027-03-15"]
        assert [t.strftime("%Y-%m-%d %H:%M") for t in ran_at] == ["2027-03-12 13:30", "2027-03-15 12:30"]
        assert {t.astimezone(ET_ZONE).strftime("%H:%M") for t in ran_at} == {"15:30"}

    @pytest.mark.parametrize("hh, mm", [(0, 0), (9, 30), (15, 15), (15, 20), (15, 29)])
    def test_nothing_happens_before_1530_et_even_inside_the_window(self, hh, mm, capsys):
        """窗口从 15:15 起，但自动触发越早于 15:30 越不该提前开；15:30 前连日历都不查、账本不碰、不打印。"""
        import sell_put_open as O
        calls = []

        def no_calendar(_d):
            raise AssertionError("15:30 之前不该查日历")
        assert O.tick(self._et(hh, mm), runner=self._recording(calls), trading_day=no_calendar) == O.EXIT_OK
        assert calls == [] and not W._paths()["meta"].exists() and capsys.readouterr() == ("", "")

    @pytest.mark.parametrize("hh, mm, runs", [(15, 30, True), (15, 59, True), (16, 0, False)])
    def test_the_first_check_of_the_day_at_the_edges(self, hh, mm, runs):
        import sell_put_open as O
        calls = []
        rc = O.tick(self._et(hh, mm), runner=self._recording(calls), trading_day=_trading)
        assert (calls == [(D_LIVE, "open")]) is runs and rc == (O.EXIT_OK if runs else O.EXIT_OUTSIDE)

    def test_later_triggers_the_same_day_neither_reopen_nor_overwrite_ran(self):
        import sell_put_open as O
        calls = []
        runner = self._real(calls, "2027-02-05")
        assert O.tick(self._et(15, 30), runner=runner, trading_day=_trading) == O.EXIT_OK
        snap = self._meta_bytes()
        for hh, mm in [(15, 30), (15, 31), (15, 59), (16, 0), (17, 30), (23, 59)]:
            assert O.tick(self._et(hh, mm), runner=runner, trading_day=_trading) == O.EXIT_OK
        assert calls == [(D_LIVE, "open")] and self._meta_bytes() == snap
        assert W._load_meta()["last_open_run"]["outcome"] == "ran"
        assert [e["event"] for e in _state()["events"]] == ["put_sold"]

    def test_sleeping_through_the_window_is_recorded_once_and_reported_that_night(self, capsys):
        import sell_put_open as O
        calls = []
        run = self._recording(calls)
        assert O.tick(self._et(15, 20), runner=run, trading_day=_trading) == O.EXIT_OK       # 还醒着，没到点
        assert O.tick(self._et(16, 10), runner=run, trading_day=_trading) == O.EXIT_OUTSIDE  # 一觉醒来已过窗口
        rec = W._load_meta()["last_open_run"]
        assert rec["outcome"] == "outside_window" and rec["date"] == D_LIVE and "16:10" in rec["detail"]
        snap = self._meta_bytes()
        for hh, mm in [(16, 11), (18, 0), (23, 59)]:
            assert O.tick(self._et(hh, mm), runner=run, trading_day=_trading) == O.EXIT_OK
        assert calls == [] and self._meta_bytes() == snap
        assert capsys.readouterr().out.count("outside_window") == 1
        s = self._mark(D_LIVE)
        assert s["open_missing"] == 1 and any("outside_window" in (i["detail"] or "") for i in s["items"])
        # 任务没装 / 机器整天没开（一次核对都没有）⇒ 没有记录 ⇒ 同样 P2：见 TestIntradayOpen 的 left_no_record

    def test_a_run_that_raised_is_recorded_and_not_retried(self):
        import sell_put_open as O
        calls = []

        def boom(as_of, phase):
            calls.append(as_of)
            raise RuntimeError("cboe down")
        assert O.tick(self._et(15, 30), runner=boom, trading_day=_trading) == O.EXIT_ERROR
        for hh, mm in [(15, 31), (15, 45), (15, 59), (16, 0), (20, 0)]:
            assert O.tick(self._et(hh, mm), runner=boom, trading_day=_trading) == O.EXIT_OK
        assert calls == [D_LIVE]
        rec = W._load_meta()["last_open_run"]
        assert rec["outcome"] == "error" and "cboe down" in rec["detail"]          # 16:00 后没被 outside_window 盖掉
        s = self._mark(D_LIVE)
        assert s["open_missing"] == 1 and any("cboe down" in (i["detail"] or "") for i in s["items"])

    def test_a_run_that_left_no_outcome_is_not_rerun_a_minute_later(self):
        """runner 正常返回却没写 ran（没走到 `_finish_open`）：先占的那笔留着，下一分钟不重跑，当晚照样 P2。
        先跑后记的话，这一轮会在 15:31、15:32……一直被重跑到 15:59。"""
        import sell_put_open as O
        calls = []
        run = self._recording(calls)
        assert O.tick(self._et(15, 30), runner=run, trading_day=_trading) == O.EXIT_OK
        assert O.tick(self._et(15, 31), runner=run, trading_day=_trading) == O.EXIT_OK
        assert calls == [(D_LIVE, "open")]
        rec = W._load_meta()["last_open_run"]
        assert rec["outcome"] == "error" and "15:30" in rec["detail"] and "没跑完" in rec["detail"]
        assert self._mark(D_LIVE)["open_missing"] == 1

    def test_a_process_that_died_mid_run_is_not_rerun(self):
        """被杀 / 断电在 Python 里看不见；SystemExit 同样不经过 `except Exception`——只剩落了盘的那笔占位能挡住重跑。"""
        import sell_put_open as O

        def die(as_of, phase):
            raise SystemExit(9)
        with pytest.raises(SystemExit):
            O.tick(self._et(15, 30), runner=die, trading_day=_trading)
        calls = []
        assert O.tick(self._et(15, 31), runner=self._recording(calls), trading_day=_trading) == O.EXIT_OK
        assert calls == [] and W._load_meta()["last_open_run"]["outcome"] == "error"

    def test_a_run_that_returned_without_touching_the_ledger_is_recorded(self):
        import sell_put_open as O
        run = self._recording([], {"as_of": D_LIVE, "error": "cash not finite"})
        assert O.tick(self._et(15, 30), runner=run, trading_day=_trading) == O.EXIT_ERROR
        assert "cash not finite" in W._load_meta()["last_open_run"]["detail"]

    def test_an_early_manual_outside_window_record_does_not_block_1530(self):
        """上午手动 `--now` 记了一笔 outside_window：15:30 那次照跑（只有 ran / error 才算当天跑过）。"""
        import sell_put_open as O
        assert O.run_now(self._et(10, 0), runner=self._recording([]), trading_day=_trading) == O.EXIT_OUTSIDE
        calls = []
        assert O.tick(self._et(15, 30), runner=self._recording(calls), trading_day=_trading) == O.EXIT_OK
        assert calls == [(D_LIVE, "open")]

    def test_the_locked_recheck_wins_when_the_quick_look_was_stale(self, monkeypatch):
        """不持锁的那一眼读到旧版（另一个进程刚占了）：持锁再核对时看见了，不跑。"""
        import sell_put_open as O
        assert W.claim_open_run(D_LIVE, "15:30 ET 另一个进程") is None
        monkeypatch.setattr(W, "open_outcome_on", lambda as_of: None)
        calls = []
        assert O.tick(self._et(15, 31), runner=self._recording(calls), trading_day=_trading) == O.EXIT_OK
        assert calls == [] and W._load_meta()["last_open_run"]["detail"] == "15:30 ET 另一个进程"

    def test_claim_is_taken_once_per_day(self):
        assert W.claim_open_run(D_LIVE, "a") is None
        assert W.claim_open_run(D_LIVE, "b") == {"date": D_LIVE, "outcome": "error", "detail": "a"}
        assert W.claim_open_run("2026-12-02", "c") is None                      # 换一天重新可占

    def test_claim_leaves_a_ran_record_untouched(self):
        W.run_for_date(D_LIVE, contracts_fn=contracts_for({D_LIVE: {"AAA": live(100.0, LIVE_PUTS)}}),
                       closes_fn=closes_for({}), phase="open")
        before = self._meta_bytes()
        assert W.claim_open_run(D_LIVE, "x")["outcome"] == "ran" and self._meta_bytes() == before

    @pytest.mark.parametrize("day", ["2026-12-25", "2026-12-05", "2027-03-14"])     # 圣诞 / 周六 / 换钟那个周日
    def test_closed_days_leave_no_record_and_print_nothing(self, day, capsys):
        import sell_put_open as O
        calls = []
        for hh, mm in [(15, 30), (15, 45), (16, 30), (23, 0)]:
            assert O.tick(self._et(hh, mm, day), runner=self._recording(calls)) == O.EXIT_OK      # 真日历
        assert calls == [] and not W._paths()["meta"].exists() and capsys.readouterr() == ("", "")

    def test_an_early_close_day_still_runs_at_1530_and_skips_on_the_closed_quote(self):
        """提前收盘（11-27，13:00 收）：照样在 15:30 跑，报价已不是盘中的 ⇒ 每只记 quote_not_intraday、不开（规则），
        结局 ran ⇒ 当晚不报 open_missing。与 v0.45.810 行为相同。"""
        import sell_put_open as O
        day, calls = "2026-11-27", []

        def runner(as_of, phase):
            calls.append(as_of)
            ch = live(100.0, [put(90, 2.0, exp="2027-01-29")], day=as_of, live_=False)
            return W.run_for_date(as_of, contracts_fn=contracts_for({as_of: {"AAA": ch}}),
                                  closes_fn=closes_for({}), phase=phase)
        assert O.tick(self._et(15, 30, day), runner=runner) == O.EXIT_OK and calls == [day]         # 真日历
        rec = W._load_meta()["last_open_run"]
        assert rec["outcome"] == "ran" and [s["reason"] for s in rec["skipped"]] == ["quote_not_intraday"]
        assert self._mark(day)["open_missing"] == 0

    def test_any_aware_instant_is_judged_and_dated_in_et(self):
        """19:30Z（美东夏令时）= 15:30 ET；03-17 03:00Z = 03-16 23:00 ET ⇒ 记在美东那一天，不是 UTC 那一天。"""
        import sell_put_open as O
        calls = []
        assert O.tick(datetime(2027, 3, 15, 19, 30, tzinfo=timezone.utc), runner=self._recording(calls),
                      trading_day=_trading) == O.EXIT_OK
        assert calls == [("2027-03-15", "open")]
        assert O.tick(datetime(2027, 3, 17, 3, 0, tzinfo=timezone.utc), runner=self._recording(calls),
                      trading_day=_trading) == O.EXIT_OUTSIDE
        assert W._load_meta()["last_open_run"]["date"] == "2027-03-16" and len(calls) == 1

    def test_a_naive_time_is_refused(self):
        import sell_put_open as O
        with pytest.raises(ValueError):
            O.tick(datetime(2027, 3, 15, 15, 30), runner=self._recording([]), trading_day=_trading)
        with pytest.raises(ValueError):
            O.run_now(datetime(2027, 3, 15, 15, 30), runner=self._recording([]), trading_day=_trading)

    def test_manual_now_is_judged_in_et_too(self):
        """`--now` 与 `--tick` 同一口径：本机 12:30（UTC-7，2027-03-15）= 15:30 ET ⇒ 在窗口内照跑，不按本机钟点判成窗口外。"""
        import sell_put_open as O
        calls = []
        assert O.run_now(datetime(2027, 3, 15, 12, 30, tzinfo=LOCAL), runner=self._recording(calls),
                         trading_day=_trading) == O.EXIT_OK
        assert calls == [("2027-03-15", "open")]

    def test_a_late_tick_that_lost_the_race_neither_logs_nor_claims_outside_window(self, monkeypatch, capsys):
        """不持锁那一眼没看到记录、持锁写时别的进程已写了：不另记，也不打印「只记 outside_window」、不返回 EXIT_OUTSIDE。"""
        import sell_put_open as O
        assert W.record_open_outcome(D_LIVE, "error", "别的进程刚写的") is True
        monkeypatch.setattr(W, "open_outcome_on", lambda as_of: None)
        assert O.tick(self._et(16, 10), runner=self._recording([]), trading_day=_trading) == O.EXIT_OK
        assert capsys.readouterr() == ("", "") and W._load_meta()["last_open_run"]["detail"] == "别的进程刚写的"

    def test_record_open_outcome_says_whether_it_wrote(self):
        assert W.record_open_outcome(D_LIVE, "outside_window", "a", only_if_absent=True) is True
        assert W.record_open_outcome(D_LIVE, "outside_window", "b", only_if_absent=True) is False
        assert W._load_meta()["last_open_run"]["detail"] == "a"


class FakeLaunchctl:
    """假 launchctl：记下动词。`lingering` = bootout 之后 print 还报「在」几次（任务还在收尾）；`never_unloads` = 一直卸不掉。"""

    def __init__(self, loaded=True, bootstrap_rc=0, lingering=0, never_unloads=False, running=False):
        self.calls, self.is_loaded, self.bootstrap_rc = [], loaded, bootstrap_rc
        self.lingering, self.never_unloads, self.pending, self.running = lingering, never_unloads, 0, running

    def __call__(self, cmd, **kw):
        assert cmd[0] == "/bin/launchctl" and kw.get("check") is False
        verb, out = cmd[1], ""
        self.calls.append(verb)
        if verb == "bootout":
            rc, self.pending = (0 if self.is_loaded else 3), self.lingering
            if not self.pending and not self.never_unloads:
                self.is_loaded = False
        elif verb == "print":
            rc = 0 if self.is_loaded else 113
            if rc == 0:      # 与真 launchctl 同形：顶层一行 state，嵌套的事件源写 active
                out = f"gui/501/x = {{\n\tstate = {'running' if self.running else 'not running'}\n\t\tstate = active\n}}\n"
            if self.pending:
                self.pending -= 1
                if not self.pending and not self.never_unloads:
                    self.is_loaded = False
        elif verb == "bootstrap":
            rc = self.bootstrap_rc
            self.is_loaded = rc == 0
        else:
            raise AssertionError(f"没想到会调 launchctl {verb}")
        return subprocess.CompletedProcess(cmd, rc, out, "fake: failed" if rc else "")


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """装 plist 的测试把 HOME 指到 tmp：`~/Library/LaunchAgents` 与 `~/.claude/logs` 都落在这里，不碰本机已装的任务。"""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    return h


class TestOpenInstall:
    """`sell_put_open.py --install`：写 plist（旧的不同就留 `.bak`）→ 卸旧任务并等它消失 → 登记 → 核对。launchctl 一律假的。"""

    PROD = Path("/x/alpha-hive-prod/sell_put_open.py")
    nap = staticmethod(lambda s: None)

    def test_install_replaces_the_old_job_and_keeps_a_backup_for_rollback(self, fake_home, capsys):
        import sell_put_open as O
        dest = O.plist_path()
        dest.parent.mkdir(parents=True)
        dest.write_bytes(plistlib.dumps({"Label": O.LABEL, "ProgramArguments": ["/py/python3", str(self.PROD), "--now"],
                                         "StartCalendarInterval": [{"Weekday": 1, "Hour": 13, "Minute": 30}]}))
        old = dest.read_bytes()
        lc = FakeLaunchctl(loaded=True)
        assert O.install(python="/py/python3", script=self.PROD, run=lc, sleep=self.nap) == 0
        assert lc.calls == ["print", "bootout", "print", "bootstrap", "print"]
        doc = plistlib.loads(dest.read_bytes())
        assert doc["ProgramArguments"] == ["/py/python3", str(self.PROD), "--tick"] and doc["StartInterval"] == O.TICK_SEC
        assert doc["StandardOutPath"] == str(fake_home / ".claude" / "logs" / "sell_put_open.out.log")
        assert (fake_home / ".claude" / "logs").is_dir()
        assert dest.with_name(dest.name + ".bak").read_bytes() == old           # 回滚：拷回去再 bootout / bootstrap
        assert not dest.with_name(dest.name + ".tmp").exists() and "已装" in capsys.readouterr().out

    def test_reinstalling_the_same_plist_writes_no_backup(self, fake_home):
        import sell_put_open as O
        lc = FakeLaunchctl(loaded=False)
        assert O.install(python="/py/python3", script=self.PROD, run=lc, sleep=self.nap) == 0
        assert O.install(python="/py/python3", script=self.PROD, run=lc, sleep=self.nap) == 0
        assert not O.plist_path().with_name(O.plist_path().name + ".bak").exists()

    def test_waits_for_the_old_job_to_finish_unloading_before_bootstrap(self, fake_home):
        """bootout 返回时任务可能还在收尾，紧跟着 bootstrap 会报 Input/output error。"""
        import sell_put_open as O
        lc, naps = FakeLaunchctl(loaded=True, lingering=2), []
        assert O.install(python="/py/python3", script=self.PROD, run=lc, sleep=naps.append) == 0
        assert lc.calls == ["print", "bootout", "print", "print", "print", "bootstrap", "print"] and naps == [0.25, 0.25]

    def test_a_job_that_is_running_right_now_is_not_touched(self, fake_home, capsys):
        """bootout 会 SIGTERM 正在跑的那一轮（`_finish_open` 依次写 events / lots / meta，杀在中间就是半截账）⇒ 拒装、什么都不写。"""
        import sell_put_open as O
        lc = FakeLaunchctl(loaded=True, running=True)
        assert O.install(python="/py/python3", script=self.PROD, run=lc, sleep=self.nap) == 1
        assert lc.calls == ["print"] and not O.plist_path().exists() and "正在跑" in capsys.readouterr().err

    def test_a_job_that_is_loaded_but_idle_is_replaced(self, fake_home):
        """嵌套事件源的 `state = active` 不算「正在跑」。"""
        import sell_put_open as O
        assert O.install(python="/py/python3", script=self.PROD, run=FakeLaunchctl(loaded=True), sleep=self.nap) == 0

    def test_the_first_backup_survives_later_reinstalls(self, fake_home):
        """`.bak` 只留第一份（装 --tick 之前那份）：之后内容不同的重装不盖掉它，回滚目标不丢。"""
        import sell_put_open as O
        dest = O.plist_path()
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"810")
        assert O.install(python="/py/python3", script=self.PROD, run=FakeLaunchctl(), sleep=self.nap) == 0
        dest.write_bytes(b"something later")
        assert O.install(python="/py/python3", script=self.PROD, run=FakeLaunchctl(), sleep=self.nap) == 0
        assert dest.with_name(dest.name + ".bak").read_bytes() == b"810"

    def test_an_old_job_that_never_unloads_is_reported_and_nothing_is_bootstrapped(self, fake_home, capsys):
        import sell_put_open as O
        lc = FakeLaunchctl(loaded=True, never_unloads=True)
        assert O.install(python="/py/python3", script=self.PROD, run=lc, sleep=self.nap) == 1
        assert "bootstrap" not in lc.calls and "卸不掉" in capsys.readouterr().err
        assert not O.plist_path().exists()          # 先卸再写：卸不掉就不写，磁盘与 launchd 不会各是一份

    def test_bootstrap_failure_is_reported(self, fake_home, capsys):
        import sell_put_open as O
        assert O.install(python="/py/python3", script=self.PROD, run=FakeLaunchctl(bootstrap_rc=5), sleep=self.nap) == 1
        assert "没成功" in capsys.readouterr().err

    @pytest.mark.parametrize("sub", ["Desktop", "Documents", "Downloads"])
    def test_code_launchd_cannot_read_is_refused_before_anything_is_written(self, fake_home, sub, capsys):
        """开发检出与 worktree 都在 ~/Desktop 下：launchd 读不了（TCC）⇒ 只许从生产克隆装。"""
        import sell_put_open as O
        lc = FakeLaunchctl()
        script = fake_home / sub / "Alpha Hive" / "sell_put_open.py"
        assert O.install(python="/py/python3", script=script, run=lc, sleep=self.nap) == 2
        assert lc.calls == [] and not O.plist_path().exists() and "alpha-hive-prod" in capsys.readouterr().err

    def test_relative_python_is_refused(self, fake_home):
        import sell_put_open as O
        lc = FakeLaunchctl()
        assert O.install(python="python3", script=self.PROD, run=lc, sleep=self.nap) == 2 and lc.calls == []

    def test_the_real_launchctl_is_off_limits_inside_pytest(self, fake_home):
        import sell_put_open as O
        with pytest.raises(RuntimeError):
            O.install(python="/py/python3", script=self.PROD)
        assert not O.plist_path().exists()


# ───────────────────────────── 开仓同时记 mid（v0.45.809） ─────────────────────────────

class TestFillQuote:
    """成交按 bid、另记 ask / mid 与「按 mid 会多收」：数逐分钱、KPI 合计、只测量不改成交 / 现金 / 选合约。"""

    def test_put_open_records_bid_ask_mid_and_the_gap(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        e = r["events"][0]
        assert e["premium"] == 2.0                                     # 成交照旧按 bid
        assert e["fill"] == {"bid": 2.0, "ask": 2.08, "mid": 2.04, "mid_gap_usd": 4.0}
        assert _lot()["AAA"]["put"]["fill"] == e["fill"]
        assert _state()["meta"]["cash"] == 100_200.0                     # 现金只认 bid，mid 不入账
        k = W.kpis()
        assert k["mid_gap_usd"] == 4.0 and k["n_with_mid"] == 1

    def test_gap_scales_with_contracts(self):
        assert W.fill_quote(put(90, 2.0, ask=2.2), 3) == {"bid": 2.0, "ask": 2.2, "mid": 2.1, "mid_gap_usd": 30.0}

    def test_unusable_quote_gives_no_mid_rather_than_a_guess(self):
        assert W.fill_quote({"bid": 0.0, "ask": 0.2}, 1)["mid"] is None
        assert W.fill_quote({"bid": 1.0, "ask": 0.9}, 1)["mid_gap_usd"] is None

    def test_old_events_without_fill_are_not_counted(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        st = _state()
        st["events"].append({"date": "2026-11-01", "ticker": "AAA", "event": "put_sold", "premium": 1.0, "contracts": 1})
        k = W.kpis(st)
        assert k["n_with_mid"] == 1 and k["mid_gap_usd"] == 4.0

    def test_decisions_never_read_the_fill_snapshot(self):
        """`fill` 只写不读：模块里除了写入与 KPI 合计，没有任何地方取它（选合约 / 额度 / 结算 / 盯市都不看）。"""
        src = (REPO / "sell_put_wheel.py").read_text(encoding="utf-8")
        reads = [ln.strip() for ln in src.splitlines() if '"fill"' in ln or "'fill'" in ln]
        assert all(("fill_quote(" in ln) or ("e.get(\"fill\")" in ln) for ln in reads), reads


# ───────────────────────────── 用户手动干预（v0.45.807） ─────────────────────────────

class TestManualIntervention:
    """用户指示的人工平仓 / 开仓：现金逐分钱复算、标明 manual、越过总额度只记不挡、现金担保不够照样拒；
    之后的每日运行把手动开的那笔当普通循环盯市，且同一只当天不再自动开第二笔。"""
    SRC = dict(price_source="test", price_date="2026-11-03", note="用户指示")

    def _open(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        return table

    def test_close_books_the_buyback_and_ends_the_cycle(self):
        self._open()
        d1 = "2026-11-05"
        ev = W.manual_close_put(d1, f"AAA-{D0}", 0.35, **self.SRC)
        assert ev["event"] == "put_closed_manual" and ev["rule_version"] == "manual"
        assert ev["realized_usd"] == pytest.approx((2.0 - 0.35) * 100)
        st = _state()
        assert st["lots"] == [] and st["meta"]["cash"] == pytest.approx(100_200.0 - 35.0)
        assert st["events"][-1]["price_source"] == "test" and st["events"][-1]["price_date"] == "2026-11-03"
        k = W.kpis()
        assert k["n_put_closed_manual"] == 1 and k["cycles_closed"] == 1

    def test_close_refuses_an_unknown_or_already_closed_cycle(self):
        self._open()
        W.manual_close_put("2026-11-05", f"AAA-{D0}", 0.35, **self.SRC)
        with pytest.raises(ValueError):
            W.manual_close_put("2026-11-05", f"AAA-{D0}", 0.35, **self.SRC)
        with pytest.raises(ValueError):
            W.manual_close_put("2026-11-05", "ZZZ-2026-11-04", 0.35, **self.SRC)

    def test_sell_books_premium_marks_manual_and_records_the_cap_overrun(self):
        self._open()                                       # 10% 额度：净值约 1 万、已占 9000 ⇒ 再开 85 的超额度
        d1 = "2026-11-05"
        ev = W.manual_sell_put(d1, "AAA", "AAA270122P00085000", 85.0, "2027-01-22", 5.75, **self.SRC, spot=100.0)
        assert ev["rule_version"] == "manual" and ev["cycle"] == f"AAA-{d1}" and ev["dte"] == 78
        assert ev["cap_check"]["within_cap"] is False and ev["cap_check"]["needed"] == 8500.0
        assert ev["cap_check"]["held_before"] == 9000.0
        st = _state()
        assert st["meta"]["cash"] == pytest.approx(100_200.0 + 575.0)
        lot = {l["cycle"]: l for l in st["lots"]}[f"AAA-{d1}"]
        assert lot["put"]["rule_version"] == "manual" and lot["put"]["premium"] == 5.75
        assert W.kpis()["n_put_sold_manual"] == 1

    def test_sell_rejects_a_symbol_that_does_not_match_the_terms(self):
        self._open()
        with pytest.raises(ValueError, match="对不上"):
            W.manual_sell_put("2026-11-05", "AAA", "AAA270122P00090000", 85.0, "2027-01-22", 1.0, **self.SRC)

    def test_sell_still_refuses_when_cash_cannot_cover_the_collateral(self):
        self._open()
        with pytest.raises(ValueError, match="现金不够担保"):
            W.manual_sell_put("2026-11-05", "AAA", "AAA270122P02000000", 2000.0, "2027-01-22", 1.0, contracts=1,
                              **self.SRC)
        assert len(_state()["lots"]) == 1 and _state()["meta"]["cash"] == pytest.approx(100_200.0)

    def test_source_and_note_are_mandatory(self):
        self._open()
        with pytest.raises(ValueError):
            W.manual_close_put("2026-11-05", f"AAA-{D0}", 0.35, price_source="", price_date="x", note="n")
        with pytest.raises(ValueError):
            W.manual_close_put("2026-11-05", f"AAA-{D0}", 0.35, price_source="s", price_date="x", note=" ")

    def test_daily_run_marks_the_manual_cycle_and_opens_no_second_one_that_day(self, pinned_config):
        table = self._open()
        pinned_config["total_cap_pct"] = 60.0              # 额度宽到规则自己也想开 ⇒ 验证「一天一笔」挡住
        d1 = "2026-11-05"
        sym = "AAA270122P00085000"
        W.manual_sell_put(d1, "AAA", sym, 85.0, "2027-01-22", 5.75, **self.SRC)
        day = {d1: {"AAA": chain(100.0, STD_PUTS + [put(85, 1.0, ask=1.1, exp="2027-01-22", sym=sym)])}}
        r = W.run_for_date(d1, contracts_fn=contracts_for({**table, **day}), closes_fn=closes_for({}))
        assert r["events"] == []
        lot = {l["cycle"]: l for l in _state()["lots"]}[f"AAA-{d1}"]
        assert lot["put"]["last_mark"] == pytest.approx(1.05) and lot["put"]["last_mark_date"] == d1


# ───────────────────────────── 原因码 ─────────────────────────────

class TestReasonTable:
    @staticmethod
    def _written_codes():
        # v7：对冲 / 牛市价差的原因码写在 wheel_spreads.py；那边有些码经条件表达式 / 元组给出，凡在表里的字面量都算写过
        trees = [ast.parse((REPO / f).read_text(encoding="utf-8")) for f in ("sell_put_wheel.py", "wheel_spreads.py")]
        codes = {n.value for n in ast.walk(trees[1]) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in W.SKIP_REASONS}
        for n in (x for t in trees for x in ast.walk(t)):
            if isinstance(n, ast.IfExp):
                codes |= {v.value for v in (n.body, n.orelse) if isinstance(v, ast.Constant) and v.value in W.SKIP_REASONS}
            if isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple) and len(n.value.elts) >= 2:
                e = n.value.elts[1]
                if isinstance(e, ast.Constant) and isinstance(e.value, str):
                    codes.add(e.value)
            if isinstance(n, ast.Dict):
                for k, v in zip(n.keys, n.values):
                    if isinstance(k, ast.Constant) and k.value == "reason" and isinstance(v, ast.Constant) and isinstance(v.value, str):
                        codes.add(v.value)
            if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.Or):
                for v in n.values:
                    if isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value in W.SKIP_REASONS:
                        codes.add(v.value)
        return codes

    def test_every_written_code_is_registered_and_none_are_dead(self):
        written = self._written_codes()
        assert written, "扫描空转了"
        # v0.45.854：盯市备用源的原因码是另一张表（不是「没开仓」的原因），同样要登记才许写
        known = set(W.SKIP_REASONS) | set(W.FALLBACK_FAIL_TEXT)
        assert written <= known, written - known
        assert not set(W.SKIP_REASONS) & set(W.FALLBACK_FAIL_TEXT), "两张表不许撞码"
        dead = set(W.SKIP_REASONS) - written
        assert not dead, f"登记了却没人写的原因码：{dead}"

    def test_spread_codes_are_only_credited_where_they_are_written(self):
        """wheel_spreads 那半是「字面量出现即算写过」：它里面必须真有这些码，且账本自己的码不会被那边白捡。"""
        src = (REPO / "wheel_spreads.py").read_text(encoding="utf-8")
        lits = {n.value for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Constant) and isinstance(n.value, str)} & set(W.SKIP_REASONS)
        assert {"hedge_over_budget", "thin_credit", "risk_budget"} <= lits and not lits & {"low_yield", "no_rv", "settle_deferred"}

    def test_scan_has_teeth(self):
        src = 'def f():\n    return None, "zzz_code"\nx = {"reason": "yyy_code"}\n'
        tree = ast.parse(src)
        found = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple):
                found.add(n.value.elts[1].value)
            if isinstance(n, ast.Dict):
                found.update(v.value for k, v in zip(n.keys, n.values) if k.value == "reason")
        assert found == {"zzz_code", "yyy_code"}


class TestPurity:
    def test_pick_functions_do_not_touch_disk_or_network(self):
        tree = ast.parse((REPO / "sell_put_wheel.py").read_text(encoding="utf-8"))
        pure = {"pick_put", "pick_call", "call_rise_ok", "put_size", "_best_by_score", "mark_of", "settle_put", "settle_call", "annual_yield", "rv_from_closes", "score_put",
                "_liquid", "_spread_pct", "_expiries"}
        for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in pure):
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
            assert not names & {"open", "ledger_io", "PATHS", "requests", "urlopen", "load_jsonl", "write_json"}, (fn.name, names)

    def test_no_import_of_the_sell_strike_modules(self):
        """卖权选择器的火墙：只有 alphabot/service.py 可以 import sell_strike_*；本账本是另一套东西，不碰它。"""
        txt = (REPO / "sell_put_wheel.py").read_text(encoding="utf-8")
        assert "sell_strike" not in txt.replace("sell_strike_*", "").replace("`sell_strike_*`", "")
        assert json  # 保持 json 导入被用到（下面的测试会用）
        assert math


# ───────────────────────────── 失败登记与告警 ─────────────────────────────

class TestFailuresAreVisible:
    """日报钩子把整轮异常吞成一条 WARNING；谁会红？——源头计数 → scan_timing → alert_manager P2。"""

    def test_clean_run_counts_runs_and_chains(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        s = W.stats()
        assert (s["runs"], s["run_errors"], s["chain_total"], s["chain_missing"]) == (1, 0, 1, 0)
        assert s["all_chains_missing"] is False and s["deferred_alert"] is False

    def test_all_chains_missing_is_flagged_but_one_missing_is_not(self, pinned_config):
        pinned_config.update(universe=["AAA", "BBB"], accept_price={"AAA": None, "BBB": None})
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}            # BBB 取不到
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        s = W.stats()
        assert s["chain_missing"] == 1 and s["all_chains_missing"] is False
        W.reset_stats()
        W.run_for_date("2026-11-05", contracts_fn=contracts_for({}), closes_fn=closes_for({}))
        s = W.stats()
        assert s["chain_total"] == 2 and s["chain_missing"] == 2 and s["all_chains_missing"] is True
        assert any(i["kind"] == "chain_missing" and "BBB" in i["detail"] for i in s["items"])

    def test_rv_failures_are_counted_skipped_with_detail_and_all_missing_is_flagged(self, pinned_config):
        """v0.45.742：RV 取不到（返回 None 或抛）⇒ 这只记 no_rv + 明细、计数；要开的每只都取不到 ⇒ all_rv_missing（P2）。"""
        pinned_config.update(universe=["AAA", "BBB"], accept_price={"AAA": None, "BBB": None})
        bbb = [{**p, "symbol": p["symbol"].replace("AAA", "BBB")} for p in STD_PUTS]
        table = {D0: {"AAA": chain(100.0, STD_PUTS), "BBB": chain(100.0, bbb)}}

        def half(tk, as_of):
            if tk == "BBB":
                raise RuntimeError("429")
            return RV, None
        r = W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}), rv_fn=half)
        s = W.stats()
        assert s["rv_total"] == 2 and s["rv_missing"] == 1 and s["all_rv_missing"] is False
        sk = [x for x in r["skipped"] if x["ticker"] == "BBB"][0]
        assert sk["reason"] == "no_rv" and "RuntimeError: 429" in sk["detail"]
        assert [e["ticker"] for e in r["events"]] == ["AAA"]
        W.reset_stats()
        pinned_config.update(universe=["BBB", "CCC"], accept_price={"BBB": None, "CCC": None})
        ccc = [{**p, "symbol": p["symbol"].replace("AAA", "CCC")} for p in STD_PUTS]
        r = W.run_for_date("2026-11-05", contracts_fn=contracts_for({"2026-11-05": {"BBB": chain(100.0, bbb), "CCC": chain(100.0, ccc)}}),
                           closes_fn=closes_for({}), rv_fn=lambda tk, d: (None, "too_few_closes:3"))
        s = W.stats()
        assert s["rv_missing"] == 2 and s["all_rv_missing"] is True and r["events"] == []
        assert any(i["kind"] == "rv_missing" and "too_few_closes:3" in i["detail"] for i in s["items"])

    def test_rv_is_fetched_once_per_name_per_run_and_counted_once(self, offline_rv, pinned_config, stub_close):
        """v3.1：已有仓的标的也要取 RV（可能加仓）；同一只一轮只取一次、只记一次计数——多个循环不重复计。"""
        pinned_config["total_cap_pct"] = 10.0
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        pinned_config["total_cap_pct"] = 20.0
        W.run_for_date("2026-11-05", contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert len(_state()["lots"]) == 2                                # 两个 AAA 循环
        W.reset_stats()
        n = len(offline_rv)
        W.run_for_date("2026-11-06", contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert len(offline_rv) == n + 1 and W.stats()["rv_total"] == 1

    def test_a_raising_run_is_counted_and_still_raises(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        (W._state_dir() / "meta.json").write_text("{not json", encoding="utf-8")
        W.reset_stats()
        with pytest.raises(ledger_io.LedgerCorrupt):
            W.run_for_date("2026-11-05", contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        s = W.stats()
        assert s["run_errors"] == 1 and s["items"][0]["kind"] == "run_error" and "LedgerCorrupt" in s["items"][0]["detail"]

    def test_deferred_days_alert_only_from_three_calendar_days(self):
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        for day, expect in (("2027-01-19", False), ("2027-01-21", False), ("2027-01-22", True)):
            W.reset_stats()
            W.run_for_date(day, contracts_fn=contracts_for({**table, day: {"AAA": chain(80.0, [])}}), closes_fn=closes_for({}))
            assert W.stats()["deferred_alert"] is expect, day            # 自 01-19 起延期：01-22 满 3 天

    def test_scan_timing_exposes_the_counter(self):
        import scan_timing
        assert scan_timing.counters()["sell_put"]["runs"] == 0
        table = {D0: {"AAA": chain(100.0, STD_PUTS)}}
        W.run_for_date(D0, contracts_fn=contracts_for(table), closes_fn=closes_for({}))
        assert scan_timing.counters()["sell_put"]["runs"] == 1


def _analyze(tmp_path, counter, *, drop=False):
    import alert_manager as am
    status = {"status": "success", "steps_result": {"step2_hive_analysis": {"status": "success"}},
              "scan_timing": {"counters": {"sell_put": counter}, "extra": {"gh_pages": {"success": True}},
                              "production_sync": {"outcome": "up_to_date"}}}
    if drop:
        del status["scan_timing"]["counters"]["sell_put"]
    p = tmp_path / "status.json"
    p.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    a = am.AlertAnalyzer(report_dir=tmp_path)
    a.analyze(p)
    return [x for x in a.alerts if "接货型卖 put" in x.message], a


class TestAlert:
    CLEAN = {"runs": 1, "run_errors": 0, "chain_total": 3, "chain_missing": 0, "all_chains_missing": False,
             "max_deferred_days": 0, "deferred_alert": False, "items": []}

    def test_clean_counter_raises_nothing(self, tmp_path):
        assert _analyze(tmp_path, self.CLEAN)[0] == []

    @pytest.mark.parametrize("change, phrase", [
        ({"run_errors": 1, "items": [{"kind": "run_error", "detail": "LedgerCorrupt: x"}]}, "整轮抛了"),
        ({"chain_missing": 3, "all_chains_missing": True}, "一只期权链都没取到"),
        ({"max_deferred_days": 3, "deferred_alert": True}, "结算已延期 3 天"),
        ({"rv_total": 3, "rv_missing": 3, "all_rv_missing": True}, "实际波动率都没算出来"),
        ({"open_missing": 1}, "盘中开仓那一轮没跑成"),                      # v0.45.810
        ({"open_chains_missing": 1}, "盘中开仓那一轮一只期权链都没取到"),
    ])
    def test_each_failure_shape_is_a_p2(self, tmp_path, change, phrase):
        alerts, _ = _analyze(tmp_path, {**self.CLEAN, **change})
        import alert_manager as am
        assert len(alerts) == 1 and phrase in alerts[0].message and "P2" in alerts[0].message
        assert alerts[0].level == am.AlertLevel.MEDIUM

    def test_one_missing_chain_or_short_deferral_stays_quiet(self, tmp_path):
        quiet = {**self.CLEAN, "chain_missing": 1, "max_deferred_days": 2, "rv_total": 3, "rv_missing": 2, "all_rv_missing": False}
        assert _analyze(tmp_path, quiet)[0] == []

    def test_missing_counter_is_reported_as_skipped_not_as_clean(self, tmp_path):
        alerts, a = _analyze(tmp_path, None, drop=True)
        assert alerts == [] and any("sell_put" in s for s in a.checks_skipped)


class TestHookIsWired:
    def test_daily_report_calls_the_ledger_inside_a_non_fatal_try(self):
        src = (REPO / "alpha_hive_daily_report.py").read_text(encoding="utf-8")
        i = src.index("import sell_put_wheel as _spw")
        block = src[i - 200:i + 1300]
        # v0.45.810：收盘后的扫描只结算 + 盯市（开仓在盘中 launchd 任务里）
        assert '_spw.run_for_date(self.date_str, phase="mark")' in block and "接货型卖 put 账本更新失败(非致命)" in block


# ───────────────────────────── 盯市备用源（v0.45.854） ─────────────────────────────

class TestMarkFallback:
    """CBOE 链陈旧时，收盘盯市改问备用源（纳斯达克）。只用于盯市：开仓 / 买回 / 结算读的 `chains` 一个字不动。"""

    D1 = "2026-11-05"

    def _opened(self):
        W.run_for_date(D0, contracts_fn=contracts_for({D0: {"AAA": chain(100.0, STD_PUTS)}}), closes_fn=closes_for({}))
        W.reset_stats()
        return _lot()["AAA"]["put"]["symbol"]

    @staticmethod
    def _broken(reason="stale_vintage"):
        return lambda tk, as_of: (None, reason)

    def _quote(self, sym, bid=0.5, ask=0.7, vintage=None, **over):
        calls = []

        def fn(tk, symbols):
            calls.append((tk, list(symbols)))
            return {"available": True, "reason": "price_unavailable", "vintage_date": vintage or self.D1,
                    "payload_last_trade_time": f"{vintage or self.D1}T16:00:00", "source": "nasdaq",
                    "quotes": {sym: {"bid": bid, "ask": ask}}, **over}
        return fn, calls

    def _run(self, fn, reason="stale_vintage", day=None, phase="mark"):
        return W.run_for_date(day or self.D1, contracts_fn=self._broken(reason), closes_fn=closes_for({}),
                              fallback_quote_fn=fn, phase=phase)

    def test_stale_cboe_chain_is_marked_from_the_fallback_and_says_so(self):
        sym = self._opened()
        cash = _state()["meta"]["cash"]
        fn, calls = self._quote(sym)                       # 收盘后备用源不给现价（reason=price_unavailable）也照用
        r = self._run(fn)
        leg = _lot()["AAA"]["put"]
        assert calls == [("AAA", [sym])]
        assert leg["last_mark"] == pytest.approx(0.6) and leg["last_mark_date"] == self.D1 and leg["stale_days"] == 0
        assert leg["mark_source"] == "nasdaq"
        run = _state()["meta"]["last_run"]
        assert run["chain_errors"] == {"AAA": "stale_vintage"}, "CBOE 的状态照实记，不因为备用源用上了就抹掉"
        fb = run["mark_fallback"]["AAA"]
        assert fb["ok"] is True and fb["marked"] == [sym] and fb["missed"] == [] and fb["cboe_reason"] == "stale_vintage"
        assert fb["vintage_date"] == self.D1 and fb["quote_time"] == f"{self.D1}T16:00:00"
        assert r["nav"] == pytest.approx(cash - 0.6 * 100 * _lot()["AAA"]["contracts"])
        st = W.stats()
        assert st["mark_fallback_used"] == 1 and st["mark_fallback_failed"] == 0

    @pytest.mark.parametrize("reason", sorted(W.FALLBACK_REASONS))
    def test_every_listed_reason_asks(self, reason):
        sym = self._opened()
        fn, calls = self._quote(sym)
        self._run(fn, reason)
        assert len(calls) == 1 and _lot()["AAA"]["put"]["mark_source"] == "nasdaq"

    def test_other_cboe_failures_do_not_ask(self):
        sym = self._opened()
        fn, calls = self._quote(sym)
        self._run(fn, "unavailable")
        leg = _lot()["AAA"]["put"]
        assert calls == [] and "mark_source" not in leg and leg["stale_days"] == 1
        assert "mark_fallback" not in _state()["meta"]["last_run"]

    def test_a_good_cboe_chain_never_asks_and_clears_the_source_tag(self):
        sym = self._opened()
        fn, calls = self._quote(sym)
        self._run(fn)
        assert _lot()["AAA"]["put"]["mark_source"] == "nasdaq"
        d2 = "2026-11-06"
        W.run_for_date(d2, contracts_fn=contracts_for({d2: {"AAA": chain(100.0, STD_PUTS)}}), closes_fn=closes_for({}),
                       fallback_quote_fn=fn)
        leg = _lot()["AAA"]["put"]
        assert len(calls) == 1 and "mark_source" not in leg and leg["last_mark_date"] == d2

    def test_a_cboe_chain_that_only_lacks_this_contract_does_not_ask(self):
        """CBOE 取到了链、只是这张合约不在里面：不是「整条链陈旧」，不换源——沿用旧 mark。"""
        sym = self._opened()
        fn, calls = self._quote(sym)
        W.run_for_date(self.D1, contracts_fn=contracts_for({self.D1: {"AAA": chain(100.0, [put(40, 0.5)])}}),
                       closes_fn=closes_for({}), fallback_quote_fn=fn, phase="mark")
        leg = _lot()["AAA"]["put"]
        assert calls == [] and "mark_source" not in leg and leg["last_mark_date"] == D0 and leg["stale_days"] == 1

    def test_a_quote_from_another_session_is_refused(self):
        """备用源没有历史：补跑过去的日期（或它自己停在上一场）必须拿不到，不把别的日子的价记成这一天的。"""
        sym = self._opened()
        fn, _calls = self._quote(sym, vintage="2026-11-04")
        self._run(fn)
        leg = _lot()["AAA"]["put"]
        assert leg["last_mark_date"] == D0 and leg["stale_days"] == 1 and "mark_source" not in leg
        fb = _state()["meta"]["last_run"]["mark_fallback"]["AAA"]
        assert fb["ok"] is False and fb["reason"] == "vintage_not_as_of" and fb["missed"] == [sym]
        assert W.stats()["mark_fallback_failed"] == 1 and W.stats()["mark_fallback_used"] == 0

    @pytest.mark.parametrize("make, why", [
        (lambda sym: (lambda tk, s: {"available": False, "reason": "nasdaq_fetch_error:URLError", "quotes": {}}),
         "nasdaq_fetch_error:URLError"),
        (lambda sym: (lambda tk, s: (_ for _ in ()).throw(RuntimeError("boom"))), "exception:RuntimeError"),
        (lambda sym: (lambda tk, s: None), "bad_result"),
        (lambda sym: (lambda tk, s: {"available": True, "vintage_date": "2026-11-05", "quotes": {sym: {"bid": 0.0, "ask": 0.7}}}),
         "no_two_sided_quote"),
        (lambda sym: (lambda tk, s: {"available": True, "vintage_date": "2026-11-05", "quotes": {sym: None}}),
         "no_two_sided_quote"),
    ])
    def test_fallback_failing_keeps_the_old_mark_and_names_the_reason(self, make, why):
        sym = self._opened()
        before = dict(_lot()["AAA"]["put"])
        self._run(make(sym))
        leg = _lot()["AAA"]["put"]
        assert leg["last_mark"] == before["last_mark"] and leg["last_mark_date"] == D0 and leg["stale_days"] == 1
        assert "mark_source" not in leg
        fb = _state()["meta"]["last_run"]["mark_fallback"]["AAA"]
        assert fb["ok"] is False and fb["reason"] == why and fb["missed"] == [sym]

    def test_open_phase_does_not_mark_from_the_fallback(self):
        """盘中那一轮不盯市（盯市是收盘口径）：备用源在盘中只拿来判自动买回，不改腿上的 mark。"""
        sym = self._opened()
        fn, _calls = self._quote(sym, bid=1.0, ask=1.2, session_live=True, underlying_price=100.0)
        self._run(fn, phase="open")
        leg = _lot()["AAA"]["put"]
        assert "mark_source" not in leg and leg["last_mark_date"] == D0

    def test_same_day_rerun_does_not_ask_again_and_is_byte_identical(self):
        sym = self._opened()
        fn, _calls = self._quote(sym)
        self._run(fn)
        d = W._state_dir()
        first = {p.name: p.read_bytes() for p in sorted(d.glob("*")) if p.is_file()}
        fn2, calls2 = self._quote(sym, bid=0.9, ask=1.1)      # 备用源的价变了
        self._run(fn2)
        assert calls2 == [] and {p.name: p.read_bytes() for p in sorted(d.glob("*")) if p.is_file()} == first

    def test_injected_chain_without_a_fallback_never_reaches_the_default(self, monkeypatch):
        self._opened()
        monkeypatch.setattr(W, "_default_fallback_quote", lambda *a: pytest.fail("注入了取链函数的用例不许走到真备用源"))
        W.run_for_date(self.D1, contracts_fn=self._broken(), closes_fn=closes_for({}))
        assert _lot()["AAA"]["put"]["stale_days"] == 1

    def test_production_default_is_wired(self, monkeypatch):
        """没注入取链函数（生产）⇒ 缺省备用源真的接上了——上一条证明的是「测试不出网」，这一条证明「生产有它」。"""
        sym = self._opened()
        fn, calls = self._quote(sym)
        monkeypatch.setattr(W, "_default_contracts", self._broken())
        monkeypatch.setattr(W, "_default_fallback_quote", fn)
        W.run_for_date(self.D1, closes_fn=closes_for({}), phase="mark")
        assert calls == [("AAA", [sym])] and _lot()["AAA"]["put"]["mark_source"] == "nasdaq"

    def test_default_points_at_the_nasdaq_module(self, monkeypatch):
        from alphabot import nasdaq_options
        monkeypatch.setattr(nasdaq_options, "quote_held", lambda tk, syms: {"seen": (tk, syms)})
        assert W._default_fallback_quote("AAA", ["S"]) == {"seen": ("AAA", ["S"])}

    def test_alphabot_live_panel_uses_the_same_reason_set(self):
        from alphabot.service import AlphaBotService
        assert AlphaBotService.WHEEL_NASDAQ_FALLBACK_REASONS == W.FALLBACK_REASONS

    def test_sizing_pass_never_asks(self):
        leg = {"symbol": "X", "premium": 3.0, "last_mark": 3.1, "last_mark_date": D0, "stale_days": 0}
        lots = {"c": {"ticker": "AAA", "contracts": 1, "put": leg, "call": None, "shares": None}}
        W._nav_estimate(0.0, lots, {"AAA": None}, None, as_of=self.D1, why_no_chain={"AAA": "stale_vintage"},
                        mark_quote=lambda *a: pytest.fail("估额度那一遍不问备用源"))


class TestBuybackFallback:
    """v0.45.855（用户 2026-12-03 定「把自动买回也接上纳斯达克」）：盘中那一轮，CBOE 整条链因 FALLBACK_REASONS 取不到 ⇒
    自动买回改按备用源同一判据（当天、盘中、有现价）判；备用报价不进 chains ⇒ 同一轮的开仓照旧只认 CBOE。"""

    SYM = TestAutoClose.SYM
    D2 = TestAutoClose.D2

    def _opened(self):
        r = W.run_for_date(D_LIVE, contracts_fn=contracts_for({D_LIVE: {"AAA": live(100.0, LIVE_PUTS)}}),
                           closes_fn=closes_for({}), phase="open")
        assert [e["event"] for e in r["events"]] == ["put_sold"] and _lot()["AAA"]["put"]["symbol"] == self.SYM

    def _fb(self, bid=0.0, ask=0.03, *, live_=True, vintage=None, spot=100.0, extra=None, **over):
        calls = []

        def fn(tk, symbols):
            calls.append((tk, list(symbols)))
            quotes = {self.SYM: {"bid": bid, "ask": ask}, **(extra or {})}
            return {"available": True, "reason": None if live_ else "price_unavailable", "session_live": live_,
                    "vintage_date": vintage or self.D2, "payload_last_trade_time": f"{vintage or self.D2}T15:29:00",
                    "underlying_price": spot if live_ else None, "source": "nasdaq", "quotes": quotes, **over}
        return fn, calls

    def _run(self, fn, reason="stale_vintage", phase="open"):
        return W.run_for_date(self.D2, contracts_fn=lambda tk, as_of: (None, reason), closes_fn=closes_for({}),
                              fallback_quote_fn=fn, phase=phase)

    def test_stale_cboe_buys_back_at_the_fallback_ask_and_says_where_the_price_came_from(self):
        self._opened()
        cash = _state()["meta"]["cash"]
        fn, calls = self._fb(bid=0.15, ask=0.2)                     # 2.0 × 10% = 0.2，恰好够门槛
        r = self._run(fn)
        e, = [x for x in r["events"] if x["event"] == "put_closed_auto"]
        assert calls == [("AAA", [self.SYM])]
        assert e["close_price"] == 0.2 and e["close_bid"] == 0.15 and e["spot"] == 100.0 and e["realized_usd"] == 180.0
        assert e["quote_source"] == "nasdaq" and e["quote_time"] == f"{self.D2}T15:29:00" and e["rule_version"] == W._VERSION
        st = _state()
        assert st["lots"] == [] and st["meta"]["cash"] == pytest.approx(cash - 20.0)
        run = st["meta"]["last_open_run"]
        assert run["chain_errors"] == {"AAA": "stale_vintage"} and run["close_unjudged"] == []
        fb = run["buyback_fallback"]["AAA"]
        assert fb["ok"] is True and fb["symbols"] == [self.SYM] and fb["cboe_reason"] == "stale_vintage"
        assert [x["reason"] for x in r["skipped"]] == ["closed_today"]

    def test_cboe_buybacks_keep_their_old_shape(self):
        """CBOE 报价买回的事件不带 quote_source（存量事件都没有这个键，缺 = CBOE）。"""
        r = TestAutoClose()._open_then({"bid": 0.15, "ask": 0.2})
        assert "quote_source" not in r["events"][0]

    def test_the_fallback_never_reaches_opening(self):
        """备用报价里有一张够格新开的 put：同一轮也不许拿它开仓（开仓只认 CBOE，备用报价不进 chains）。"""
        self._opened()
        fn, _calls = self._fb(bid=1.0, ask=1.1, extra={"AAA270205P00085000": {"bid": 1.5, "ask": 1.6}})
        r = self._run(fn)
        assert [e["event"] for e in r["events"]] == [] and len(_state()["lots"]) == 1

    def test_one_request_per_ticker_for_all_its_unexpired_puts(self):
        self._opened()
        lot = dict(_state()["lots"][0])
        lot2 = {**lot, "cycle": lot["cycle"] + "-b", "put": {**lot["put"], "symbol": "AAA270205P00080000", "strike": 80.0}}
        W._paths()["lots"].write_text("\n".join(json.dumps(x) for x in (lot, lot2)) + "\n", encoding="utf-8")
        fn, calls = self._fb(bid=1.0, ask=1.1, extra={"AAA270205P00080000": {"bid": 0.5, "ask": 0.6}})
        self._run(fn)
        assert calls == [("AAA", ["AAA270205P00080000", self.SYM])]

    def test_expired_puts_waiting_for_settlement_are_not_asked_about(self):
        """已过到期日、等结算的 put 不买回（§2.7），也就不该拿去问备用源。"""
        self._opened()
        lot = dict(_state()["lots"][0])
        old = {**lot, "cycle": lot["cycle"] + "-old",
               "put": {**lot["put"], "symbol": "AAA261127P00080000", "strike": 80.0, "expiry": "2026-11-27"}}
        W._paths()["lots"].write_text("\n".join(json.dumps(x) for x in (lot, old)) + "\n", encoding="utf-8")
        fn, calls = self._fb(bid=1.0, ask=1.1)
        self._run(fn)
        assert calls == [("AAA", [self.SYM])]

    @pytest.mark.parametrize("kw, reason, words", [
        ({"live_": False}, "quote_not_intraday", W.FALLBACK_FAIL_TEXT["fallback_not_intraday"]),
        ({"vintage": "2026-12-01"}, "quote_not_intraday", W.FALLBACK_FAIL_TEXT["fallback_not_intraday"]),
        ({"available": False, "reason": "stale_vintage"}, "no_chain", "纳斯达克：stale_vintage"),
    ])
    def test_fallback_that_is_not_todays_intraday_never_closes(self, kw, reason, words):
        self._opened()
        fn, _calls = self._fb(bid=0.0, ask=0.01, **kw)              # 便宜到够门槛也不许平
        r = self._run(fn)
        assert "put_closed_auto" not in [e["event"] for e in r["events"]]
        u, = r["close_unjudged"]
        assert u["reason"] == reason and u["reason"] in W.SKIP_REASONS
        assert "CBOE：stale_vintage" in u["detail"] and words in u["detail"]
        assert _state()["meta"]["last_open_run"]["buyback_fallback"]["AAA"]["ok"] is False

    def test_exception_and_bad_result_are_recorded_not_raised(self):
        self._opened()
        def boom(tk, s):
            raise RuntimeError("x")
        r = self._run(boom)
        assert r["close_unjudged"][0]["reason"] == "no_chain" and "exception:RuntimeError" in r["close_unjudged"][0]["detail"]
        r = self._run(lambda tk, s: None)
        assert "bad_result" not in r["close_unjudged"][0]["detail"]            # 写人话，不写原因码
        assert W.FALLBACK_FAIL_TEXT["bad_result"] in r["close_unjudged"][0]["detail"]

    @pytest.mark.parametrize("quote, spot, why", [
        ({"bid": 0.0, "ask": None}, 100.0, "no_ask"), ({"bid": 0.3, "ask": 0.1}, 100.0, "bad_quote"),
        ({"bid": 0.0, "ask": 0.1}, 80.0, "ask_below_intrinsic"), ({"bid": 0.0, "ask": 0.1}, None, "no_price"),
    ])
    def test_contract_level_checks_are_the_same_as_cboe(self, quote, spot, why):
        """逐张坏报价、缺现价与 CBOE 同一判据（`put_buyback_ask`）；现价只用备用源自己那份，不从别处拼。"""
        self._opened()
        fn, _calls = self._fb(spot=spot, **quote)
        r = self._run(fn)
        u, = r["close_unjudged"]
        assert u["reason"] == why and "按纳斯达克报价判" in u["detail"]

    def test_other_cboe_failures_do_not_ask(self):
        self._opened()
        fn, calls = self._fb()
        r = self._run(fn, reason="unavailable")
        assert calls == [] and r["close_unjudged"][0]["reason"] == "no_chain"
        assert "buyback_fallback" not in _state()["meta"]["last_open_run"]

    def test_mark_phase_never_buys_back(self):
        self._opened()
        fn, _calls = self._fb(bid=0.0, ask=0.01)
        assert [e for e in self._run(fn, phase="mark")["events"] if e["event"] == "put_closed_auto"] == []

    def test_production_wiring_reaches_the_buyback(self, monkeypatch):
        self._opened()
        fn, calls = self._fb(bid=0.1, ask=0.15)
        monkeypatch.setattr(W, "_default_contracts", lambda tk, as_of: (None, "stale_vintage"))
        monkeypatch.setattr(W, "_default_fallback_quote", fn)
        r = W.run_for_date(self.D2, closes_fn=closes_for({}), phase="open")
        assert calls and [e["event"] for e in r["events"]] == ["put_closed_auto"]
