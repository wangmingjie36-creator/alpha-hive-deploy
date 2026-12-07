"""Alpha Bot「夜盘」页（v0.45.859）：`alphabot/night.py` + `service.night` + `GET /api/night`。全离线（取数全部注入）。

口径的来历（2026-12-06 周日晚实测，写在这里免得以后改口径时没有依据）：
· Yahoo 美东 21:59 的 `marketState` 是 `CLOSED`、没有隔夜字段 ⇒ 时段按时钟 + 交易日历判，不问 Yahoo。
· Gate 上 `CVX_USDT`（0.83）与 `T_USDT`（0.003）是同名加密币（`contract_type` 为空），股票合约是 `"stocks"` ⇒ 不能按名字认。
· Hyperliquid 别的市场（`flx:` / `km:` …）挂着成交为 0 的同名 NVDA ⇒ 只认 `xyz:`。
· 12-06 的「英伟达暗盘涨 5.5%～7%」对的是周末约 134 的合约低位；对周五正式收盘 138.81 只有 +2.7% ⇒ 涨跌一律对正式收盘。
"""
from __future__ import annotations

import ast
import inspect
import re
from datetime import date, datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from alphabot import night as NT
from alphabot import synthetic as syn
from alphabot.service import AlphaBotService

REPO = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
HOLIDAYS = {"2026-11-26"}                 # 感恩节
EARLY = {"2026-11-27"}                    # 次日 13:00 收


def _et(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=ET)


def _ts(s: str) -> int:
    return int(_et(s).timestamp())


def day_info(d: date):
    iso = d.isoformat()
    return (d.weekday() < 5 and iso not in HOLIDAYS), (dtime(13, 0) if iso in EARLY else dtime(16, 0))


def yq(price, prev, t, state="CLOSED", post=None, post_t=None, pre=None, pre_t=None, name="X"):
    return {"price": price, "prev_close": prev, "time": t, "state": state, "pre_price": pre, "pre_time": pre_t,
            "post_price": post, "post_time": post_t, "name": name}


# ── 时段 ───────────────────────────────────────────────────────────────────

class TestSession:
    @pytest.mark.parametrize("when,want", [
        ("2026-12-06 22:00", "overnight"),      # 周日晚：隔夜开了
        ("2026-12-06 19:00", "closed"),         # 周日 20:00 前
        ("2026-12-05 12:00", "closed"),         # 周六
        ("2026-12-04 21:00", "closed"),         # 周五晚：明天不开盘
        ("2026-12-07 03:00", "overnight"),
        ("2026-12-07 04:00", "pre"),
        ("2026-12-07 09:29", "pre"),
        ("2026-12-07 09:30", "regular"),
        ("2026-12-07 15:59", "regular"),
        ("2026-12-07 16:00", "post"),
        ("2026-12-07 19:59", "post"),
        ("2026-12-07 20:00", "overnight"),
        ("2026-11-27 12:59", "regular"),        # 提前收盘日
        ("2026-11-27 13:30", "post"),
        ("2026-11-27 17:30", "closed"),         # 盘后只到 17:00，且是周五
        ("2026-11-25 21:00", "closed"),         # 明天感恩节
        ("2026-11-26 02:00", "closed"),
        ("2026-11-26 10:00", "closed"),
        ("2026-11-26 21:00", "overnight"),      # 感恩节晚上：周五开盘
    ])
    def test_session_at(self, when, want):
        assert NT.session_at(_et(when), day_info) == want

    def test_next_change(self):
        assert NT.next_change(_et("2026-12-06 22:00"), day_info) == {"key": "pre", "label": "盘前", "at_et": "2026-12-07 04:00"}
        assert NT.next_change(_et("2026-12-04 21:00"), day_info)["at_et"] == "2026-12-06 20:00"
        assert NT.next_change(_et("2026-11-27 12:00"), day_info) == {"key": "post", "label": "盘后", "at_et": "2026-11-27 13:00"}
        assert NT.next_change(_et("2026-12-05 10:00"), lambda d: (False, dtime(16, 0))) is None               # 永远休市 ⇒ 找不到

    def test_prev_trading_day_skips_weekend_and_holiday(self):
        assert NT.prev_trading_day(date(2026, 12, 7), day_info) == "2026-12-04"
        assert NT.prev_trading_day(date(2026, 11, 27), day_info) == "2026-11-25"

    def test_utc_input_is_converted(self):
        utc = _et("2026-12-07 10:00").astimezone(ZoneInfo("UTC"))
        assert NT.session_at(utc, day_info) == "regular"


# ── 基准与盘前盘后 ─────────────────────────────────────────────────────────

class TestBase:
    def test_closed_uses_regular_price_and_its_date(self):
        q = yq(138.81, 150.57, _ts("2026-12-04 16:00"), post=133.63, post_t=_ts("2026-12-04 19:59"))
        b = NT.base_close(q, "overnight", "2026-12-06", day_info)
        assert b == {"live": False, "live_price": None, "close": 138.81, "close_date": "2026-12-04", "reason": None}
        e = NT.ext_quote(q, b)
        assert e["kind"] == "post" and e["price"] == 133.63 and e["time_et"] == "2026-12-04 19:59"
        assert e["pct"] == pytest.approx((133.63 / 138.81 - 1) * 100, abs=1e-3)

    def test_regular_session_base_is_prev_close(self):
        q = yq(140.0, 138.81, _ts("2026-12-07 10:00"), state="REGULAR")
        b = NT.base_close(q, "regular", "2026-12-07", day_info)
        assert b["live"] and b["live_price"] == 140.0 and b["close"] == 138.81 and b["close_date"] == "2026-12-04"
        assert NT.ext_quote(q, b) is None

    def test_stale_pre_close_quote_after_the_bell_is_not_called_the_close(self):
        # 时钟已到盘后，手上还是 15:59 取的那份（Yahoo 自报 REGULAR）⇒ 仍按盘中，不把 140 当收盘价
        q = yq(140.0, 138.81, _ts("2026-12-07 15:59"), state="REGULAR")
        b = NT.base_close(q, "post", "2026-12-07", day_info)
        assert b["live"] and b["close"] == 138.81

    def test_pre_market_base_is_yesterdays_close(self):
        q = yq(138.81, 150.57, _ts("2026-12-04 16:00"), state="PRE", pre=141.0, pre_t=_ts("2026-12-07 05:00"),
               post=133.63, post_t=_ts("2026-12-04 19:59"))
        b = NT.base_close(q, "pre", "2026-12-07", day_info)
        assert not b["live"] and b["close"] == 138.81 and b["close_date"] == "2026-12-04"
        assert NT.ext_quote(q, b)["kind"] == "pre"                     # 取时刻晚的那个

    def test_open_minute_before_first_print_keeps_yesterdays_close(self):
        q = yq(138.81, 150.57, _ts("2026-12-04 16:00"), state="PRE")
        assert NT.base_close(q, "regular", "2026-12-07", day_info)["close"] == 138.81

    def test_regular_state_without_a_print_today_is_not_live(self):
        # 刚开盘、这只还没成交：Yahoo 已自报 REGULAR，但价与时刻还是上一场的 ⇒ 基准仍是那个收盘，不往前再推一天
        q = yq(138.81, 150.57, _ts("2026-12-04 16:00"), state="REGULAR")
        for session in ("regular", "pre"):
            b = NT.base_close(q, session, "2026-12-07", day_info)
            assert not b["live"] and b["close"] == 138.81 and b["close_date"] == "2026-12-04"

    def test_ext_older_than_regular_print_is_ignored(self):
        q = yq(138.81, 150.57, _ts("2026-12-04 16:00"), post=151.0, post_t=_ts("2026-12-03 19:59"))
        assert NT.ext_quote(q, NT.base_close(q, "closed", "2026-12-05", day_info)) is None

    def test_no_quote(self):
        assert NT.base_close(None, "closed", "2026-12-05", day_info) == {"reason": "no_quote"}
        assert NT.base_close(yq(None, 1.0, 1.0), "closed", "2026-12-05", day_info)["reason"] == "no_quote"

    def test_quote_row_reads_extended_fields(self):
        r = NT.quote_row({"regularMarketPrice": 138.81, "regularMarketPreviousClose": 150.57, "regularMarketTime": 1,
                          "postMarketPrice": 133.63, "postMarketTime": 2, "preMarketPrice": 0, "marketState": "CLOSED"})
        assert r["post_price"] == 133.63 and r["post_time"] == 2.0 and r["pre_price"] is None and r["state"] == "CLOSED"


# ── 合约行情 ───────────────────────────────────────────────────────────────

def hl_js(rows):
    return [{"universe": [{"name": n} for n, _p, _v in rows]},
            [{"markPx": str(p), "dayNtlVlm": str(v), "prevDayPx": "1.0", "oraclePx": "2.0"} for _n, p, v in rows]]


class TestParse:
    def test_hl_only_the_xyz_dex(self):
        out = NT.parse_hl(hl_js([("xyz:NVDA", 137.55, 1.7e8), ("flx:NVDA", 197.0, 0.0), ("NVDA", 5.0, 9e9), ("xyz:MU", 719.0, 5e7)]))
        assert out == {"NVDA": {"price": 137.55, "vol_usd": 1.7e8}, "MU": {"price": 719.0, "vol_usd": 5e7}}

    def test_hl_zero_volume_is_zero_not_missing(self):
        assert NT.parse_hl(hl_js([("xyz:AAA", 5.0, 0)]))["AAA"]["vol_usd"] == 0.0

    @pytest.mark.parametrize("bad", [None, {}, [], [{}], [{"universe": []}, {}], "x"])
    def test_hl_bad_format(self, bad):
        assert NT.parse_hl(bad) is None

    def test_gate_kinds_only_live_stock_contracts(self):
        kinds = NT.parse_gate_kinds([
            {"name": "NVDA_USDT", "contract_type": "stocks", "status": "trading", "in_delisting": False},
            {"name": "CVX_USDT", "contract_type": "", "status": "trading", "in_delisting": False},      # 同名加密币
            {"name": "T_USDT", "contract_type": "", "status": "trading", "in_delisting": False},
            {"name": "OLD_USDT", "contract_type": "stocks", "status": "trading", "in_delisting": True},
            {"name": "HALT_USDT", "contract_type": "stocks", "status": "delisted", "in_delisting": False},
            "junk"])
        assert kinds == {"NVDA_USDT": True}

    def test_gate_tickers_filtered_by_kind_not_by_name(self):
        kinds = {"NVDA_USDT": True}
        out = NT.parse_gate([{"contract": "NVDA_USDT", "mark_price": "137.78", "last": "137.8", "volume_24h_quote": "83543789"},
                             {"contract": "CVX_USDT", "mark_price": "0.831", "volume_24h_quote": "1879"},
                             {"contract": "NVDAX_USDT", "mark_price": "226", "volume_24h_quote": "0"}], kinds)
        assert out == {"NVDA": {"price": 137.78, "vol_usd": 83543789.0}}

    def test_gate_bad_format(self):
        assert NT.parse_gate({"x": 1}, {}) is None and NT.parse_gate_kinds({"x": 1}) is None

    def test_fetchers_never_raise_and_classify(self):
        def boom(url, body):
            raise TimeoutError("slow")
        assert NT.fetch_hl(boom)[1]["reason"] == "fetch_error"
        assert NT.fetch_hl(lambda u, b: {"oops": 1})[1]["reason"] == "bad_format"
        assert NT.fetch_hl(lambda u, b: hl_js([("km:NVDA", 1, 1)]))[1]["reason"] == "empty"
        assert NT.fetch_gate({}, lambda u, b: [])[1]["reason"] == "empty"
        assert NT.fetch_gate_kinds(boom)[1]["reason"] == "fetch_error"

    def test_request_shapes(self):
        seen = []

        def http(url, body):
            seen.append((url, body))
            return []
        NT.fetch_hl(http)
        NT.fetch_gate_kinds(http)
        NT.fetch_gate({}, http)
        NT.fetch_contract_bars("hyperliquid", "NVDA", 100, 200, http)
        NT.fetch_contract_bars("gate", "QQQ", 100, 200, http)
        assert seen[0] == (NT.HL_URL, {"type": "metaAndAssetCtxs", "dex": "xyz"})
        assert seen[1] == (NT.GATE_BASE + "/contracts", None) and seen[2] == (NT.GATE_BASE + "/tickers", None)
        assert seen[3][1]["req"] == {"coin": "xyz:NVDA", "interval": "15m", "startTime": 100000, "endTime": 200000}
        assert seen[4][0].endswith("/candlesticks?contract=QQQ_USDT&interval=15m&from=100&to=200")
        assert NT.fetch_contract_bars("other", "NVDA", 1, 2, http) == (None, {"reason": "no_contract"})


class TestContractView:
    HL = {"NVDA": {"price": 137.69, "vol_usd": 1.7e8}, "QCOM": {"price": 161.85, "vol_usd": 6e5},
          "SNOW": {"price": 291.76, "vol_usd": 58_000.0}, "DEAD": {"price": 200.0, "vol_usd": 0.0}}
    GATE = {"NVDA": {"price": 137.96, "vol_usd": 8.2e7}, "QCOM": {"price": 162.03, "vol_usd": 2.0e6},
            "VKTX": {"price": 34.06, "vol_usd": 991.0}, "FAR": {"price": 139.5, "vol_usd": 5e6}}

    def test_bigger_volume_wins_and_other_cross_checks(self):
        c = NT.contract_view("NVDA", self.HL, self.GATE, 138.81)
        assert c["available"] and c["source"] == "hyperliquid" and c["price"] == 137.69 and not c["thin"]
        assert c["other"]["source"] == "gate" and c["other"]["diff_pct"] == pytest.approx(0.196, abs=1e-3)
        assert not c["other"]["disagree"]
        assert NT.contract_view("QCOM", self.HL, self.GATE, 161.97)["source"] == "gate"

    def test_disagree_flag(self):
        gate = {"NVDA": {"price": 137.69 * 1.011, "vol_usd": 8.2e7}}
        assert NT.contract_view("NVDA", self.HL, gate, 138.81)["other"]["disagree"]

    def test_thin_is_shown_but_flagged(self):
        c = NT.contract_view("SNOW", self.HL, self.GATE, 293.19)
        assert c["available"] and c["thin"] and c["other"] is None

    def test_dead_contract_gives_reason_not_price(self):
        c = NT.contract_view("VKTX", self.HL, self.GATE, 34.42)
        assert c == {"available": False, "reason": "dead", "reason_zh": NT.REASONS["dead"],
                     "rejected": [{"source": "gate", "source_zh": "Gate", "reason": "dead", "reason_zh": NT.REASONS["dead"]}]}
        assert not NT.contract_view("DEAD", self.HL, self.GATE, 200.0)["available"]      # 成交为 0

    def test_price_far_from_stock_is_rejected(self):
        c = NT.contract_view("FAR", self.HL, self.GATE, 100.0)           # 139.5 对 100：差 39.5%
        assert not c["available"] and c["reason"] == "mismatch"
        assert NT.contract_view("FAR", self.HL, self.GATE, 120.0)["available"]            # 16%：财报跳空量级，放行
        assert NT.contract_view("FAR", self.HL, self.GATE, None)["available"]             # 没有股价 ⇒ 不做价带核对

    def test_one_dead_one_alive_uses_the_alive_one(self):
        hl = {"X": {"price": 50.0, "vol_usd": 10.0}}
        gate = {"X": {"price": 50.2, "vol_usd": 3e6}}
        c = NT.contract_view("X", hl, gate, 50.0)
        assert c["source"] == "gate" and c["other"] is None and c["rejected"][0]["source"] == "hyperliquid"

    def test_no_contract_vs_source_down(self):
        assert NT.contract_view("BRK-B", self.HL, self.GATE, 581.95)["reason"] == "no_contract"
        assert NT.contract_view("BRK-B", self.HL, None, 581.95, down=["gate"])["reason"] == "source_down"
        assert NT.contract_view("NVDA", self.HL, None, 138.81, down=["gate"])["source"] == "hyperliquid"

    def test_hyperliquid_name_needs_verification_or_gate_corroboration(self):
        hl = {"CL": {"price": 80.0, "vol_usd": 9e7}, "PLTR": {"price": 100.0, "vol_usd": 9e7}}     # xyz:CL 是原油，不是高露洁
        c = NT.contract_view("CL", hl, {}, 85.0)
        assert not c["available"] and c["reason"] == "unverified"
        assert NT.contract_view("PLTR", hl, {"PLTR": {"price": 100.1, "vol_usd": 5.0}}, 100.0)["source"] == "hyperliquid"  # Gate 有它的股票合约、价对得上
        c = NT.contract_view("PLTR", hl, None, 100.0, down=["gate"])                                  # Gate 没取到 ⇒ 没有旁证
        assert not c["available"] and c["reason"] == "source_down"                                    # 是「没取到」，不是「对不上」
        assert NT.contract_view("PLTR", hl, {}, 100.0)["reason"] == "unverified"                      # Gate 取到了、没有这只

    def test_same_name_on_gate_is_not_enough_prices_must_agree(self):
        # Gate 哪天上了高露洁的股票合约：xyz:CL（原油）不能靠「同名」被证实成高露洁——有没有股价参考、落不落在 25% 价带里都一样
        gate = {"CL": {"price": 84.0, "vol_usd": 5e5}}
        for hl_px, ref in ((66.0, 85.0), (66.0, None), (70.0, 85.0)):
            c = NT.contract_view("CL", {"CL": {"price": hl_px, "vol_usd": 9e8}}, gate, ref)
            assert c["available"] and c["source"] == "gate" and c["price"] == 84.0 and c["other"] is None, (hl_px, ref)
            assert [(j["source"], j["reason"]) for j in c["rejected"]] == [("hyperliquid", "unverified")]
        edge = NT.RULES["corroborate_pct"]
        ok = NT.contract_view("CL", {"CL": {"price": 84.0 * (1 + (edge - 0.1) / 100), "vol_usd": 9e8}}, gate, None)
        assert ok["source"] == "hyperliquid" and ok["other"]["source"] == "gate"                      # 正对照：对得上就认
        no = NT.contract_view("CL", {"CL": {"price": 84.0 * (1 + (edge + 0.1) / 100), "vol_usd": 9e8}}, gate, None)
        assert no["source"] == "gate"
        # Gate 那边没有价 ⇒ 没法比 ⇒ 不认
        assert NT.contract_view("CL", {"CL": {"price": 84.0, "vol_usd": 9e8}}, {"CL": {"price": None, "vol_usd": 5e5}}, None)["reason"] == "unverified"
        assert "NVDA" in NT.HL_VERIFIED and "CL" not in NT.HL_VERIFIED

    def test_missing_price(self):
        assert NT.contract_view("X", None, {"X": {"price": None, "vol_usd": 5e6}}, 10.0)["reason"] == "no_price"


class TestRows:
    def quotes(self):
        t = _ts("2026-12-04 16:00")
        return {"NVDA": yq(138.81, 150.57, t, post=133.63, post_t=_ts("2026-12-04 19:59")),
                "SPY": yq(728.08, 739.18, t, post=723.3, post_t=_ts("2026-12-04 19:59")),
                "MU": yq(727.08, 700.0, t, post=710.1, post_t=_ts("2026-12-04 19:59")),
                "DE": yq(670.16, 660.0, t)}

    def rows(self, **kw):
        hl = {"NVDA": {"price": 142.6, "vol_usd": 1.7e8}, "MU": {"price": 719.36, "vol_usd": 5e7}}
        gate = {"SPY": {"price": 729.26, "vol_usd": 4.2e6}}
        args = dict(session="overnight", today="2026-12-06", day_info=day_info, focus=["NVDA"])
        return NT.build_rows(["DE", "MU", "NVDA", "SPY", "ZZZ"], self.quotes(), hl, gate, **(args | kw))

    def test_percentages_are_against_the_regular_close(self):
        r = {x["ticker"]: x for x in self.rows()}
        c = r["NVDA"]["contract"]
        assert r["NVDA"]["close"] == 138.81 and r["NVDA"]["close_date"] == "2026-12-04"
        assert c["pct_close"] == pytest.approx(2.73, abs=0.01)           # 新闻说的 6%～7% 是下面这个基准
        assert c["pct_ext"] == pytest.approx(6.713, abs=0.01)
        assert c["pct_live"] is None and r["NVDA"]["focus"] and not r["MU"]["focus"]

    def test_order_market_first_then_by_size_then_no_number(self):
        assert [x["ticker"] for x in self.rows()] == ["SPY", "NVDA", "MU", "DE", "ZZZ"]
        r = {x["ticker"]: x for x in self.rows()}
        assert r["DE"]["headline_pct"] is None and r["DE"]["contract"]["reason"] == "no_contract"
        assert r["ZZZ"]["quote_reason"] == "no_quote" and r["ZZZ"]["close"] is None

    def test_without_contract_headline_falls_back_to_extended_quote(self):
        q = self.quotes()
        q["DE"] = yq(670.16, 660.0, _ts("2026-12-04 16:00"), post=680.0, post_t=_ts("2026-12-04 17:00"))
        rows = NT.build_rows(["DE"], q, {}, {}, session="closed", today="2026-12-05", day_info=day_info)
        assert rows[0]["headline_pct"] == pytest.approx(1.468, abs=1e-3)

    def test_live_session(self):
        q = {"NVDA": yq(140.0, 138.81, _ts("2026-12-07 10:00"), state="REGULAR")}
        row = NT.build_rows(["NVDA"], q, {"NVDA": {"price": 140.2, "vol_usd": 1e8}}, None, session="regular",
                            today="2026-12-07", day_info=day_info)[0]
        assert row["live"] and row["live_pct"] == pytest.approx(0.857, abs=1e-3) and row["ext"] is None
        assert row["contract"]["pct_live"] == pytest.approx(0.143, abs=1e-3)
        assert row["headline_pct"] == row["live_pct"]

    def test_platform_change_fields_are_never_read(self):
        code = "\n".join(line for line in inspect.getsource(NT).split('"""', 2)[2].splitlines())
        for banned in ("prevDayPx", "change_percentage", "change_price", "oraclePx"):
            assert banned not in code, banned


class TestBars:
    def test_parse(self):
        assert NT.parse_hl_bars([{"t": 1796612400000, "c": "137.74"}, {"t": 1796611500000, "c": "137.4"}, {"t": None, "c": "1"},
                                 {"t": 1796613300000, "c": "0"}]) \
            == [{"ts": 1796611500, "close": 137.4}, {"ts": 1796612400, "close": 137.74}]
        assert NT.parse_gate_bars([{"t": 1796612400, "c": "655.12"}]) == [{"ts": 1796612400, "close": 655.12}]
        assert NT.parse_hl_bars({"x": 1}) is None and NT.parse_gate_bars(None) is None

    def test_chart_points_share_one_axis(self):
        a, b, c = _ts("2026-12-04 15:45"), _ts("2026-12-04 19:45"), _ts("2026-12-06 21:45")
        pts = NT.chart_points([{"ts": a, "close": 138.9}, {"ts": b, "close": 133.63}, {"ts": a - 86400 * 9, "close": 1.0}],
                              [{"ts": a + 60, "close": 138.85}, {"ts": c, "close": 137.4}], a - 3600, day_info)
        assert [(p["et"], p["session"], p["stock"], p["contract"]) for p in pts] == [
            ("12-04 15:45", "regular", 138.9, 138.85), ("12-04 19:45", "post", 133.63, None), ("12-06 21:45", "overnight", None, 137.4)]

    def test_empty_bars_is_a_reason(self):
        assert NT.fetch_contract_bars("gate", "QQQ", 1, 2, lambda u, b: []) == (None, {"reason": "no_bars"})
        assert NT.fetch_contract_bars("gate", "QQQ", 1, 2, lambda u, b: {"label": "x"})[1]["reason"] == "bad_format"


# ── 登记与守卫 ─────────────────────────────────────────────────────────────

class TestRegistry:
    def _src(self):
        svc = (REPO / "alphabot" / "service.py").read_text(encoding="utf-8")
        return inspect.getsource(NT), svc.split("    # ── 「夜盘」页（v0.45.859）", 1)[1].split("    # ── 暗池页（v0.45.857）", 1)[0]

    def test_reason_codes_two_way(self):
        mod, svc = self._src()
        src = mod + svc
        used = set(re.findall(r'"reason":\s*"([a-z_]+)"', src)) | set(re.findall(r'\bwhy = "([a-z_]+)"', src)) \
            | set(re.findall(r'REASONS\["([a-z_]+)"\]', src)) | set(re.findall(r'\("([a-z_]+)" if down', src)) \
            | set(re.findall(r'else "([a-z_]+)"\)', src)) | set(re.findall(r'or "([a-z_]+)"\n', src))
        assert used and used <= set(NT.REASONS), used - set(NT.REASONS)
        assert set(NT.REASONS) <= used, set(NT.REASONS) - used

    def test_yf_daily_source_registered_and_literal(self):
        import yf_daily
        assert "alphabot_night_bars" in yf_daily.SOURCES
        assert 'source="alphabot_night_bars"' in inspect.getsource(NT)
        assert inspect.getsource(NT).count(".history(") == 1

    def test_does_not_import_scan_or_sell_modules(self):
        tree = ast.parse(inspect.getsource(NT))
        mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} \
            | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not mods & {"alphabot.sector_map", "cboe_options", "sell_strike_selector", "alphabot.service", "config"}, mods

    def test_never_writes_disk(self):
        src = inspect.getsource(NT)
        assert not re.search(r"(?<![\w.])open\(", src), "night 不该自己开文件"           # urlopen 不算
        assert "write_text" not in src and "write_bytes" not in src and "atomic" not in src

    def test_only_public_read_endpoints(self):
        src = inspect.getsource(NT)
        hosts = set(re.findall(r'https://([a-z0-9.]+)', src))
        assert hosts == {"query1.finance.yahoo.com", "api.hyperliquid.xyz", "api.gateio.ws"}, hosts
        for banned in ("api_key", "apikey", "Authorization", "secret", "/exchange", "/orders", "private"):
            assert banned not in src, banned                                       # 只读行情：没有账号、没有下单接口

    def test_nav_route_server_help_guide(self):
        st = REPO / "alphabot" / "static"
        assert 'data-nav="night"' in (st / "index.html").read_text(encoding="utf-8")
        app = (st / "app.js").read_text(encoding="utf-8")
        assert 'page === "night"' in app and "pref(NIGHT_PREF, \"NVDA\")" in app     # 缺省代码只借本页自己记的
        srv = (REPO / "alphabot" / "server.py").read_text(encoding="utf-8")
        assert 'Route("/api/night", night)' in srv and "@api\n    def night(request)" in srv
        page = (st / "pages" / "night.js").read_text(encoding="utf-8")
        assert 'helpLink("night")' in page and "style=" not in page
        assert "setInterval" not in page                                          # 续刷只用一次性定时器、离开页面就停
        assert '["night", "夜盘"' in (st / "pages" / "help.js").read_text(encoding="utf-8")
        assert "`#/help/night`" in (REPO / "ALPHA_BOT_GUIDE.md").read_text(encoding="utf-8")
        assert "「夜盘」页（v0.45.859）" in (REPO / "alphabot" / "CLAUDE.md").read_text(encoding="utf-8")

    def test_wording_never_calls_the_contract_a_stock_price(self):
        page = (REPO / "alphabot" / "static" / "pages" / "night.js").read_text(encoding="utf-8")
        assert "合约参考价" in page and "不是股价" in page
        assert any("不是股价" in c for c in NT.CAVEATS) and "不是股票报价" in NT.DISCLAIMER


# ── 服务 ───────────────────────────────────────────────────────────────────

class Harness:
    """Yahoo 报价、两家合约行情、两条走势线全部注入；记下每次请求。"""

    def __init__(self, tmp_path, now="2026-12-06 22:06"):
        self.t = 1000.0
        self.now = _et(now)
        self.dir = tmp_path
        self.quote_calls, self.http_calls, self.bar_calls = [], [], []
        self.fail = set()
        self.state = "CLOSED"
        self.nvda_hl = 142.6

    def quotes(self, syms):
        self.quote_calls.append(list(syms))
        if "yahoo" in self.fail:
            return None, {"reason": "rate_limited", "retry_after_sec": 180}
        t, p = _ts("2026-12-04 16:00"), _ts("2026-12-04 19:59")
        if self.state == "REGULAR":
            t = int(self.now.timestamp())                                   # 盘中：报价是今天此刻的
        base = {"NVDA": (138.81, 133.63), "SPY": (728.08, 723.3), "QQQ": (654.41, 647.61), "MU": (727.08, 710.1),
                "CVX": (212.31, 212.38), "T": (22.9, 22.93)}
        return {s: yq(c, c * 1.02, t, state=self.state, post=e, post_t=p) for s, (c, e) in base.items() if s in syms}, {"reason": None}

    def http(self, url, body):
        kind = ("hl_bars" if body and body.get("type") == "candleSnapshot" else "hl" if body else
                "kinds" if url.endswith("/contracts") else "gate" if url.endswith("/tickers") else "gate_bars")
        self.http_calls.append(kind)
        if kind in self.fail or kind.split("_")[0] in self.fail:
            raise TimeoutError("down")
        if kind == "hl":
            return hl_js([("xyz:NVDA", self.nvda_hl, 1.7e8), ("xyz:MU", 719.36, 5e7), ("flx:NVDA", 197.0, 0.0)])
        if kind == "kinds":
            return [{"name": f"{s}_USDT", "contract_type": "stocks", "status": "trading", "in_delisting": False}
                    for s in ("NVDA", "SPY", "QQQ")] + [
                {"name": "CVX_USDT", "contract_type": "", "status": "trading", "in_delisting": False},
                {"name": "T_USDT", "contract_type": "", "status": "trading", "in_delisting": False}]
        if kind == "gate":
            return [{"contract": "NVDA_USDT", "mark_price": "142.9", "volume_24h_quote": "8.2e7"},
                    {"contract": "SPY_USDT", "mark_price": "729.26", "volume_24h_quote": "4.2e6"},
                    {"contract": "QQQ_USDT", "mark_price": "655.19", "volume_24h_quote": "2.6e7"},
                    {"contract": "CVX_USDT", "mark_price": "0.831", "volume_24h_quote": "1879"},
                    {"contract": "T_USDT", "mark_price": "0.003114", "volume_24h_quote": "4489"}]
        now = int(self.now.timestamp()) // 900 * 900
        if kind == "hl_bars":
            return [{"t": (now - 900 * i) * 1000, "c": str(137.0 + i * 0.01)} for i in range(8)]
        return [{"t": now - 900 * i, "c": str(655.0 + i * 0.01)} for i in range(8)]

    def bars(self, sym):
        self.bar_calls.append(sym)
        if "bars" in self.fail:
            return [], {"reason": "rate_limited", "retry_after_sec": 60}
        a = _ts("2026-12-04 19:45")
        return [{"ts": a - 900 * i, "close": 133.6 + i * 0.1} for i in range(6)], {"reason": None}

    def svc(self, **kw):
        return AlphaBotService(bars_fn=lambda t: {"available": True, "source": "demo", "bars": syn.demo_bars(t, "2026-09-01")},
                               state_dir=self.dir, clock=lambda: self.t, now_fn=lambda: self.now,
                               night_quotes_fn=self.quotes, night_http_fn=self.http, night_bars_fn=self.bars, **kw)


def by_ticker(r):
    return {x["ticker"]: x for x in r["rows"]}


class TestService:
    def test_shape_on_a_sunday_night(self, tmp_path):
        hz = Harness(tmp_path)
        r = hz.svc().night("nvda")
        assert r["available"] and r["symbol"] == "NVDA"
        assert r["session"]["key"] == "overnight" and r["session"]["next"] == {"key": "pre", "label": "盘前", "at_et": "2026-12-07 04:00"}
        assert [x["ticker"] for x in r["rows"][:2]] == ["SPY", "QQQ"]
        rows = by_ticker(r)
        n = rows["NVDA"]
        assert n["close"] == 138.81 and n["close_date"] == "2026-12-04" and n["ext"]["kind"] == "post"
        assert n["contract"]["source"] == "hyperliquid" and n["contract"]["pct_close"] == pytest.approx(2.73, abs=0.01)
        assert n["contract"]["other"]["source"] == "gate"
        assert rows["SPY"]["contract"]["source"] == "gate"
        assert rows["CVX"]["contract"]["reason"] == "no_contract"          # Gate 的 CVX 是加密币，不是雪佛龙
        assert rows["T"]["contract"]["reason"] == "no_contract"
        assert r["sources"]["hyperliquid"]["n"] == 2                       # flx:NVDA 没进来
        ch = r["chart"]
        assert ch["symbol"] == "NVDA" and ch["source"] == "hyperliquid" and ch["n_contract"] == 8 and ch["n_stock"] == 6
        assert ch["close"] == 138.81 and {p["session"] for p in ch["points"]} == {"post", "overnight"}
        assert r["caveats"] and r["disclaimer"] and set(r["reasons"]) == set(NT.REASONS)

    def test_request_budget(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc()
        svc.night("NVDA")
        assert len(hz.quote_calls) == 1 and hz.http_calls == ["hl", "kinds", "gate", "hl_bars"] and hz.bar_calls == ["NVDA"]
        svc.night("NVDA")
        assert len(hz.quote_calls) == 1 and len(hz.http_calls) == 4       # 都在缓存里
        hz.t += 31
        svc.night("NVDA")
        assert hz.http_calls[4:] == ["hl", "gate"] and len(hz.quote_calls) == 1   # 合约 30 秒；隔夜的股票报价 15 分钟；合约类别不重认
        hz.t += 301
        svc.night("NVDA")
        assert hz.http_calls[6:] == ["hl", "gate", "hl_bars"] and hz.bar_calls == ["NVDA", "NVDA"]
        hz.t += 900
        svc.night("NVDA")
        assert len(hz.quote_calls) == 2

    def test_live_sessions_refresh_stock_quotes_every_minute(self, tmp_path):
        hz = Harness(tmp_path, now="2026-12-07 05:00")
        svc = hz.svc()
        svc.night()
        hz.t += 61
        svc.night()
        assert len(hz.quote_calls) == 2

    def test_no_symbol_no_chart_and_no_bar_requests(self, tmp_path):
        hz = Harness(tmp_path)
        r = hz.svc().night()
        assert r["chart"] is None and r["symbol"] is None and hz.bar_calls == [] and "hl_bars" not in hz.http_calls

    def test_refresh_floor_and_failure_cooldown(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc()
        svc.night()
        hz.t += 5
        svc.night(refresh=True)                                             # 不足 15 秒：刷新也不重取
        assert hz.http_calls == ["hl", "kinds", "gate"]
        hz.t += 15
        svc.night(refresh=True)
        assert hz.http_calls[3:] == ["hl", "gate"] and len(hz.quote_calls) == 2
        hz.fail = {"hl"}
        hz.t += 31
        r = svc.night()
        f = r["sources"]["hyperliquid"]["failed"]
        assert f["reason"] == "fetch_error" and f["reason_zh"] and f["retry_after_sec"] == 120
        assert r["sources"]["hyperliquid"]["age_sec"] == 31                 # 沿用旧的一份，并写出它多旧
        assert by_ticker(r)["NVDA"]["contract"]["source"] == "hyperliquid"
        n = hz.http_calls.count("hl")
        hz.t += 60
        svc.night(refresh=True)
        assert hz.http_calls.count("hl") == n                               # 冷却期内「刷新」也不发
        hz.fail = set()
        hz.t += 61
        assert svc.night()["sources"]["hyperliquid"]["failed"] is None

    def test_one_source_down_rows_say_so(self, tmp_path):
        hz = Harness(tmp_path)
        hz.fail = {"gate"}
        r = hz.svc().night("SPY")
        rows = by_ticker(r)
        assert rows["NVDA"]["contract"]["source"] == "hyperliquid" and rows["NVDA"]["contract"]["other"] is None
        assert rows["SPY"]["contract"]["reason"] == "source_down"           # 不写成「没有合约」
        assert r["sources"]["gate"]["failed"]["reason"] == "fetch_error"
        assert r["chart"]["contract_reason_zh"] == NT.REASONS["source_down"] and r["chart"]["n_stock"] == 6

    def test_gate_kinds_down_means_gate_down(self, tmp_path):
        hz = Harness(tmp_path)
        hz.fail = {"kinds"}
        r = hz.svc().night()
        assert "gate" not in hz.http_calls and r["sources"]["gate"]["failed"]["reason"] == "fetch_error"
        assert by_ticker(r)["SPY"]["contract"]["reason"] == "source_down"

    def test_yahoo_down_contracts_still_shown_without_percentages(self, tmp_path):
        hz = Harness(tmp_path)
        hz.fail = {"yahoo"}
        r = hz.svc().night()
        n = by_ticker(r)["NVDA"]
        assert r["available"] and n["close"] is None and n["quote_reason"] == "no_quote"
        assert n["contract"]["available"] and n["contract"]["pct_close"] is None
        assert r["sources"]["yahoo"]["failed"]["reason"] == "rate_limited" and r["sources"]["yahoo"]["failed"]["retry_after_sec"] == 180

    def test_everything_down(self, tmp_path):
        hz = Harness(tmp_path)
        hz.fail = {"yahoo", "hl", "kinds"}
        r = hz.svc().night("NVDA")
        assert r["available"] is False and r["reason"] == "rate_limited" and r["reason_zh"]

    def test_a_far_off_contract_price_is_not_shown(self, tmp_path):
        hz = Harness(tmp_path)
        hz.nvda_hl = 197.0                                                   # 别的市场那种停住的旧价
        c = by_ticker(hz.svc().night())["NVDA"]["contract"]
        assert c["source"] == "gate" and c["rejected"][0] == {"source": "hyperliquid", "source_zh": "Hyperliquid",
                                                               "reason": "mismatch", "reason_zh": NT.REASONS["mismatch"]}

    def test_regular_session(self, tmp_path):
        hz = Harness(tmp_path, now="2026-12-07 10:00")
        hz.state = "REGULAR"
        r = hz.svc().night()
        n = by_ticker(r)["NVDA"]
        assert r["session"]["key"] == "regular" and n["live"] and n["ext"] is None
        assert n["close"] == pytest.approx(138.81 * 1.02) and n["contract"]["pct_live"] is not None

    def test_bars_failure_is_reported_not_hidden(self, tmp_path):
        hz = Harness(tmp_path)
        hz.fail = {"bars", "hl_bars"}
        ch = hz.svc().night("NVDA")["chart"]
        assert ch["points"] == [] and ch["reason"] == "no_bars"
        assert ch["stock_failed"]["reason"] == "rate_limited" and ch["contract_failed"]["reason"] == "fetch_error"

    def test_symbol_outside_the_list_is_added_and_bad_symbol_is_named(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc()
        r = svc.night("zzzz")
        assert "ZZZZ" in hz.quote_calls[-1] and by_ticker(r)["ZZZZ"]["quote_reason"] == "no_quote"
        r = svc.night("12!")
        assert r["available"] and r["chart"]["reason"] == "bad_symbol" and r["symbol"] is None

    def test_index_tickers_are_not_listed(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc()
        svc.update_settings({"focus": ["_SPX", "NVDA"]})
        assert "_SPX" in svc.settings()["focus"]                            # 正对照：指数真的进了关注
        r = svc.night()
        assert by_ticker(r)["NVDA"]["focus"]
        assert not any(x["ticker"].startswith("_") for x in r["rows"])

    def test_demo_and_no_fetcher(self, tmp_path):
        assert AlphaBotService(demo=True, state_dir=tmp_path / "d").night("NVDA")["reason"] == "demo"
        svc = AlphaBotService(bars_fn=lambda t: {"available": False, "bars": []}, state_dir=tmp_path / "x")
        r = svc.night("NVDA")
        assert r["available"] is False and r["reason"] == "no_fetcher"

    def test_nothing_written_to_state_dir(self, tmp_path):
        hz = Harness(tmp_path / "s")
        hz.svc().night("NVDA")
        assert not (tmp_path / "s").exists() or not any((tmp_path / "s").rglob("*night*"))
