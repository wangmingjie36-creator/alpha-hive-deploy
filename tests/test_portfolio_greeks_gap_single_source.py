"""v0.45.813 组合 Greeks「数据不全」只有一个定义，并与对冲闸逐行对账（portfolio_greeks）。

起因（11-23 二次检查 v0.45.811）：「数据不全」原来有两个各算各的定义——
  ① 行上的 `price_missing` / `quote_missing` / `beta_missing` ⇒ `aggregate.partial`、price_check 的 gaps / 告警、
     日报「部分数据，不据此对冲」；
  ② 对冲闸只看每行 `beta_dollar_delta` 有没有值（`band_status == "unknown"`）。
平时两者同真同假（缺价 / 缺报价 / 缺 β 都会让 β·$Delta 变 None）。到期锁定的腿（803 / 811）是第一种让它们分岔的行：
  - 价取不到 ⇒ 标缺价 ⇒ 日报说不对冲、告警报缺价，闸却照常下单；
  - β 取不到 ⇒ β·$Delta = 0 × None = None ⇒ 整组 unknown 不对冲——正是 803/811 要修的形状又回来了。
修法：锁定的腿按构造不需要价 / β / 报价（`_lock_at_expiry`），取不到不算缺；`partial` 只从 `_row_gaps` 来；
`aggregate` 逐行对账两种定义，不一致 ⇒ ERROR、整组 unknown、price_check gaps 报出来。全部离线、全部注入。"""

import itertools
import logging

import pytest

import portfolio_greeks as pg

AS_OF = "2026-11-23"
NAV = 140_000.0
SPY = 680.0
K = 222.5


def _straddle(expiry, ticker="XYZ", contracts=3):
    ymd = expiry[2:4] + expiry[5:7] + expiry[8:10]
    return {"ticker": ticker, "side": "short", "entry_date": "2026-10-21", "expiry": expiry, "strike": K,
            "call_symbol": f"{ticker}{ymd}C00222500", "put_symbol": f"{ticker}{ymd}P00222500",
            "contracts": contracts, "entry_call": 9.9, "entry_put": 9.65, "entry_premium": 19.55,
            "entry_underlying": 221.97, "earnings_date": "2026-11-17", "size_usd": 5865.0,
            "last_mark": 6.0, "last_mark_date": "2026-11-17", "mark_source": "stale"}


def _quote(delta, mid=3.0, ok=True, bid=None):
    return {"bid": (mid - 0.1) if bid is None else bid, "ask": mid + 0.1, "mid": mid if ok else None, "iv": 0.45,
            "delta": delta, "gamma": 0.01, "vega": 0.2, "theta": -0.05, "quote_ok": ok, "role": "held"}


# 标的价的几种情形：这一场收盘 / 盘中实时 / 别的场次（陈旧）/ 取不到
_MARKS = {
    "close": {"price": 200.0, "session": AS_OF, "source": "twelve_data", "at_close": True, "live": False},
    "live": {"price": 200.0, "session": AS_OF, "source": "cboe_live", "at_close": False, "live": True},
    "stale": {"price": 198.0, "session": "2026-11-20", "source": "twelve_data", "at_close": True, "live": False},
    "none": {"price": None, "session": None, "source": "unavailable", "at_close": False, "live": False},
}
_QUOTES = {
    "ok": lambda: (_quote(0.4), _quote(-0.6)),
    "missing": lambda: (None, None),
    "bid_zero": lambda: (_quote(0.02, mid=0.05, ok=False, bid=0.0), _quote(-0.98, mid=22.0)),
    "zeroed": lambda: ({"bid": 0.0, "ask": 0.0, "mid": None, "iv": 0.0, "delta": 0.0, "gamma": 0.0, "vega": 0.0,
                        "theta": 0.0, "quote_ok": False}, None),
}
_EXPIRIES = {"live": "2026-12-18", "today": AS_OF, "past": "2026-11-20"}


def _option_rows(expiry_kind, mark_kind, quote_kind, beta):
    pos = _straddle(_EXPIRIES[expiry_kind])
    qc, qp = _QUOTES[quote_kind]()
    table = {pos["call_symbol"]: qc, pos["put_symbol"]: qp}
    return pg.option_exposures(AS_OF, positions=[pos], quotes_fn=lambda tk, syms: {s: table.get(s) for s in syms},
                               closes_fn=lambda tk, d: dict(_MARKS[mark_kind]),
                               beta_fn=lambda tk, d: (beta, "ols60") if beta is not None else (None, None))


def _stock_rows(mark_kind, beta, shares=100.0):
    pos = {"ticker": "AAA", "direction": "bullish", "entry_date": "2026-11-01", "shares": shares}
    return pg.stock_exposures(AS_OF, positions=[pos], closes_fn=lambda tk, d: dict(_MARKS[mark_kind]),
                              beta_fn=lambda tk, d: (beta, "ols60") if beta is not None else (None, None))


def _hedge_rows(shares, mark_kind):
    """价一律注入（closes_fn）——不传就会落到 `_default_mark` 真取 CBOE / Finnhub（本文件第一版就这么漏过网）。"""
    return pg.hedge_exposures(AS_OF, positions=[{"ticker": "SPY", "shares": shares, "avg_price": SPY}],
                              closes_fn=lambda tk, d: dict(_MARKS[mark_kind]))


def _cases():
    """每种行 × 每种缺数据组合（含到期锁定的腿）：名字 → 造行的函数。
    ⚠️ 只给**函数**、在测试体里才造行：参数化列表在收集期求值，那时离线守卫（conftest `_offline_transport`）还没接上，
    在那里造行等于把「漏注入就真出网」藏到守卫看不见的地方。"""
    out = {}
    for e, m, q, b in itertools.product(_EXPIRIES, _MARKS, _QUOTES, (1.4, None)):
        out[f"option/{e}/{m}/{q}/beta={b}"] = (lambda e=e, m=m, q=q, b=b: _option_rows(e, m, q, b))
    for m, b in itertools.product(_MARKS, (1.1, None)):
        out[f"stock/{m}/beta={b}"] = (lambda m=m, b=b: _stock_rows(m, b))
    out["stock/shares-unknown"] = lambda: _stock_rows("close", 1.1, shares=None)
    for m in _MARKS:
        out[f"hedge/{m}"] = (lambda m=m: _hedge_rows(-10, m))
    out["hedge/shares-unknown"] = lambda: _hedge_rows(None, "close")
    return out


_CASES = _cases()


class TestOneDefinition:
    """「标了缺」与「闸算不出」对每一种行、每一种缺数据组合都同真同假。"""

    @pytest.mark.parametrize("name", sorted(_CASES))
    def test_gap_flags_agree_with_the_gate(self, name):
        rows = _CASES[name]()
        assert pg._inconsistent_rows(rows) == [], name
        agg = pg.aggregate(rows, nav=NAV)
        assert agg["coverage"]["n_inconsistent"] == 0
        assert agg["partial"] == (agg["band_status"] == "unknown"), name

    def test_sweep_actually_covers_both_outcomes(self):
        """防扫描本身退化：组合里必须既有 partial 的、也有不 partial 的，还要有到期锁定的行。"""
        built = [make() for make in _CASES.values()]
        assert {pg.aggregate(rows, nav=NAV)["partial"] for rows in built} == {True, False}
        assert any(r.get("expiry_intrinsic") for rows in built for r in rows)
        assert {r["kind"] for rows in built for r in rows} == {"stock", "option", "hedge"}


class TestLockedLegsNeedNoInputs:
    @pytest.mark.parametrize("expiry_kind,mark_kind", [("past", "none"), ("past", "stale"), ("past", "live"),
                                                        ("today", "close")])
    def test_beta_missing_does_not_make_it_unknown(self, expiry_kind, mark_kind):
        """β 取不到：锁定的腿 β·$Delta 照样是 0（0 × 任何 β），整组不 unknown。修之前是 None ⇒ unknown 不对冲。"""
        rows = _option_rows(expiry_kind, mark_kind, "missing", None)
        assert all(r["expiry_intrinsic"] and r["beta_dollar_delta"] == 0.0 and not r["beta_missing"] for r in rows)
        agg = pg.aggregate(rows, nav=NAV)
        assert agg["partial"] is False and agg["band_status"] == "inside"
        assert agg["coverage"]["beta_coverage"] == 1.0

    def test_no_price_is_not_a_gap(self):
        """已过到期日、今天取不到标的价：不标缺价、price_check 不报 gaps、日报不写「不据此对冲」。"""
        rows = _option_rows("past", "none", "missing", 1.4)
        assert all(r["expiry_intrinsic"] and not r["price_missing"] and not r["price_stale"] for r in rows)
        agg = pg.aggregate(rows, nav=NAV)
        rec = pg.hedge_recommendation(agg, SPY, NAV)
        chk = pg._price_check(AS_OF, rows, {"price": SPY}, rec)
        assert agg["partial"] is False and chk["gaps"] == [] and chk["n_unpriced"] == 0 and chk["hedge_undecided"] is None
        md = pg.render_markdown(AS_OF, {"as_of": AS_OF, "aggregate": agg, "rows": rows, "recommendation": rec,
                                        "stress": pg.stress_table(rows), "executed": False})
        assert "不据此对冲" not in md

    def test_stale_price_is_not_a_gap(self):
        rows = _option_rows("past", "stale", "missing", 1.4)
        chk = pg._price_check(AS_OF, rows, {"price": SPY})
        assert chk["n_stale"] == 0 and chk["gaps"] == []

    def test_observed_beta_is_still_recorded(self):
        """取得到的 β 照记（按标的取 β 的读者用）；只是取不到时不算缺。"""
        rows = _option_rows("past", "close", "missing", 1.4)
        assert all(r["beta"] == 1.4 for r in rows)

    def test_unlocked_legs_still_need_everything(self):
        """没锁定的腿：缺价 / 缺 β 照旧是缺、照旧 unknown（别把放宽漏到别的行上）。"""
        for m, b in (("none", 1.4), ("close", None)):
            agg = pg.aggregate(_option_rows("live", m, "ok", b), nav=NAV)
            assert agg["partial"] is True and agg["band_status"] == "unknown", (m, b)


class TestReconciliationHasTeeth:
    """对账不一致 ⇒ ERROR、unknown、reason 与 gaps 都说出来。手造两种不一致的行。"""

    def _ok_row(self):
        return _stock_rows("close", 1.0)[0]

    @pytest.mark.parametrize("break_it", ["flag_but_value", "value_missing_no_flag"])
    def test_inconsistent_row_blocks_and_is_named(self, break_it, caplog):
        row = self._ok_row()
        if break_it == "flag_but_value":
            row["price_missing"] = True          # 标了缺，β·$Delta 却有值
        else:
            row["beta_dollar_delta"] = None      # 算不出，却没标任何缺
        with caplog.at_level(logging.ERROR, logger=pg._log.name):
            agg = pg.aggregate([row], nav=NAV)
        assert agg["band_status"] == "unknown" and agg["partial"] is True
        assert agg["coverage"]["n_inconsistent"] == 1 and agg["coverage"]["inconsistent"] == ["AAA"]
        assert any("口径不一致" in r.getMessage() for r in caplog.records)
        rec = pg.hedge_recommendation(agg, SPY, NAV)
        assert rec["action"] == "hold" and "inconsistent" in rec["reason"]
        chk = pg._price_check(AS_OF, [row], {"price": SPY}, rec)
        assert chk["n_inconsistent"] == 1 and any("口径不一致" in g for g in chk["gaps"])
        assert chk["hedge_undecided"]

    def test_consistent_row_is_not_flagged(self):
        agg = pg.aggregate([self._ok_row()], nav=NAV)
        assert agg["coverage"]["n_inconsistent"] == 0 and agg["band_status"] != "unknown"
