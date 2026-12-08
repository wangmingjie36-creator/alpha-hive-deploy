"""2026-12-07：CBOE 逐票停更 P1 + 卖权行权价账本不可得占比 P2。

背景
----
2026-11-23 起约 16 只票的 CBOE 文件停更一两周（多停在 11-20 / 11-23 / 11-24）。扫描把它们降级到 yfinance，
卖权账本对它们记 stale_vintage，11-24 起每天只记 10~14/30。此前能响的只有：
  · day_health：同源 ≥ 2 个字段覆盖率跌破 70% 才红（停 5 只、10 只不响，也不说是哪几只）；
  · 卖权账本：某一档 **0 行**才打 warning。

本文件钉住
----------
1. `cboe_options` 逐票登记「此刻仍陈旧」的票：陈旧 ⇒ 进；同一进程后来拿到新鲜文件 ⇒ 出（自愈的不算停更）。
2. 经 scan_timing `counters.cboe.stale_tickers` ⇒ alert_manager P1，逐票写停在哪天、落后几个交易日；
   落后 1 个交易日不报；节假日不算交易日（感恩节 11-26）。计数缺失 ⇒ checks_skipped。
3. `counters.sell_strike`（日报钩子经 `scan_timing.note_counter` 推进来）不可得占比 > 30% ⇒ P2；常态（30 只 1 只）不报；没跑过 ⇒ checks_skipped。

全部离线：`urllib.request.urlopen` 打桩；交易日历是本地的 `is_trading_day`。
"""
from __future__ import annotations

import json

import pytest

import alert_manager as am
import cboe_options as co
import scan_timing as stt

DAY = "2026-12-04"


class _Resp:
    def __init__(self, body: bytes):
        self._b = body
        self.headers = {}

    def read(self):
        return self._b


def _body(last_trade_day: str) -> bytes:
    return json.dumps({"data": {"options": [{"option": "XOM261218C00100000", "bid": 1.0, "ask": 1.1}],
                                "current_price": 100.0, "close": 100.0,
                                "last_trade_time": f"{last_trade_day}T15:59:59"}}).encode()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(co, "_SNAPSHOT_PROVIDER", None)
    monkeypatch.setattr(co, "_expected_vintage_date", lambda: DAY)
    monkeypatch.setattr(co.time, "sleep", lambda s: None)
    co._payload_cache.clear()
    co.reset_payload_stats()
    yield
    co._payload_cache.clear()
    co.reset_payload_stats()


def _serve(monkeypatch, by_ticker):
    def _open(req, timeout=0):
        t = req.full_url.rsplit("/", 1)[-1].removesuffix(".json")
        return _Resp(_body(by_ticker[t]))
    monkeypatch.setattr(co.urllib.request, "urlopen", _open)


class TestSourceRegistry:

    def test_stale_ticker_registered_with_dates(self, monkeypatch):
        _serve(monkeypatch, {"XOM": "2026-11-24", "NVDA": DAY})
        assert co._fetch_cboe_payload("XOM", 5) is None
        assert co._fetch_cboe_payload("NVDA", 5) is not None
        s = stt.counters()["cboe"]
        assert s["stale_tickers"] == {"XOM": {"last_trade": "2026-11-24", "expected": DAY}}

    def test_later_fresh_fetch_clears_entry(self, monkeypatch):
        """早上读到旧文件、之后 CDN 刷新了 ⇒ 不算停更。变异：新鲜时不 pop。"""
        days = {"TSLA": "2026-12-03"}
        _serve(monkeypatch, days)
        assert co._fetch_cboe_payload("TSLA", 5) is None
        assert "TSLA" in co.payload_stats()["stale_tickers"]
        days["TSLA"] = DAY
        assert co._fetch_cboe_payload("TSLA", 5) is not None
        assert co.payload_stats()["stale_tickers"] == {}

    def test_reset_clears(self, monkeypatch):
        _serve(monkeypatch, {"XOM": "2026-11-24"})
        co._fetch_cboe_payload("XOM", 5)
        co.reset_payload_stats()
        assert co.payload_stats()["stale_tickers"] == {}

    def test_raise_mode_also_registers(self, monkeypatch):
        """云端快照走 on_stale='raise'：同样登记（判定在 `_payload_stale_vintage`，与出口无关）。"""
        _serve(monkeypatch, {"BILI": "2026-11-20"})
        with pytest.raises(co.CboeStaleVintageError):
            co._fetch_cboe_payload("BILI", 5, on_stale="raise")
        assert co.payload_stats()["stale_tickers"]["BILI"]["last_trade"] == "2026-11-20"


def _analyze(tmp_path, counters, extra=None):
    status = {"status": "success", "tickers": [f"T{i}" for i in range(30)],
              "steps_result": {"step2_hive_analysis": {"status": "success"}},
              "scan_timing": {"counters": counters, "extra": {"gh_pages": {"success": True}, **(extra or {})},
                              "production_sync": {"outcome": "up_to_date"}}}
    p = tmp_path / "status.json"
    p.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    a = am.AlertAnalyzer(report_dir=tmp_path)
    a.analyze(p)
    return a


def _stall_alerts(a):
    return [x for x in a.alerts if "CBOE 停更" in x.message]


def _ss_alerts(a):
    return [x for x in a.alerts if "卖权行权价账本本轮大量不可得" in x.message]


class TestCboeStallAlert:

    def test_sessions_behind_skips_holiday(self):
        f = am.AlertAnalyzer._sessions_behind
        assert f("2026-12-03", "2026-12-04") == 1
        assert f("2026-11-25", "2026-11-27") == 1          # 11-26 感恩节休市
        assert f("2026-11-23", "2026-12-04") == 8
        assert f(DAY, DAY) == 0
        assert f("bad", DAY) is None

    def test_stalled_tickers_are_p1_and_listed(self, tmp_path):
        """12-04 生产形状：长期停更的报，落后 1 天的（早上短暂陈旧）不报。变异：analyze 不调 `_check_cboe_stall`。"""
        stale = {"XOM": {"last_trade": "2026-11-24", "expected": DAY},
                 "BILI": {"last_trade": "2026-11-20", "expected": DAY},
                 "AMZN": {"last_trade": "2026-12-03", "expected": DAY}}
        (h,) = _stall_alerts(_analyze(tmp_path, {"cboe": {**co.payload_stats(), "stale_tickers": stale}}))
        assert h.level == am.AlertLevel.HIGH and "2 只" in h.message and "共 30 只" in h.message
        detail = h.details["停更明细"]
        assert detail.index("BILI") < detail.index("XOM")    # 停得最久的排前面
        assert "BILI 停在 2026-11-20（落后 9 个交易日）" in detail and "AMZN" not in detail

    def test_only_one_session_behind_is_silent(self, tmp_path):
        stale = {"AMZN": {"last_trade": "2026-12-03", "expected": DAY}}
        assert _stall_alerts(_analyze(tmp_path, {"cboe": {**co.payload_stats(), "stale_tickers": stale}})) == []

    def test_missing_counter_is_skipped_not_silent(self, tmp_path):
        a = _analyze(tmp_path, {"cboe": {"hits": 0, "fetches": 0}})     # 旧版计数，没有这个键
        assert _stall_alerts(a) == [] and any("CBOE 停更检查" in s for s in a.checks_skipped)

    def test_unjudgeable_dates_are_skipped_not_silent(self, tmp_path):
        a = _analyze(tmp_path, {"cboe": {**co.payload_stats(), "stale_tickers": {"XOM": {"last_trade": None}}}})
        assert _stall_alerts(a) == [] and any("判不了" in s for s in a.checks_skipped)


def _ss(recorded, unavailable_tickers):
    reasons = {}
    for r in unavailable_tickers.values():
        reasons[r] = reasons.get(r, 0) + 1
    v = {"recorded": recorded, "unavailable_n": len(unavailable_tickers), "unavailable_reasons": reasons,
         "unavailable_tickers": unavailable_tickers, "errors": 0}
    return {"as_of": DAY, "n_tickers": recorded + len(unavailable_tickers),
            "per_tenor": {"monthly": dict(v), "weekly": dict(v)}}


class TestSellStrikeCoverageAlert:

    def test_majority_unavailable_is_p2(self, tmp_path):
        """11-24 起的生产形状：14 记 / 16 不可得。变异：analyze 不调 `_check_sell_strike_coverage`；只在 0 行时报。"""
        un = {f"S{i}": "stale_vintage" for i in range(16)}
        (h,) = _ss_alerts(_analyze(tmp_path, {"sell_strike": _ss(14, un)}))
        assert h.level == am.AlertLevel.MEDIUM
        assert "月度 16/30 只没记上（53%）" in h.message and "周度" in h.message
        assert "S0:stale_vintage" in h.details["没记上的票"]

    def test_normal_day_is_silent(self, tmp_path):
        assert _ss_alerts(_analyze(tmp_path, {"sell_strike": _ss(29, {"BRK-B": "stale_vintage"})})) == []

    def test_not_run_is_skipped(self, tmp_path):
        a = _analyze(tmp_path, {"sell_strike": None})
        assert _ss_alerts(a) == [] and any("卖权行权价账本覆盖检查" in s for s in a.checks_skipped)


class TestPushedCounter:

    def test_note_counter_reaches_counters_and_reset_clears(self):
        """变异：counters() 不并入推进来的计数；reset() 不清（上一轮的值漏进下一轮）。"""
        stt.reset()
        assert stt.counters()["sell_strike"] is None                 # 没推 ⇒ None，不是 {}
        v = _ss(29, {"BRK-B": "stale_vintage"})
        stt.note_counter("sell_strike", v)
        v["n_tickers"] = -1                                           # 推进去的是副本
        assert stt.counters()["sell_strike"]["n_tickers"] == 30
        stt.reset()
        assert stt.counters()["sell_strike"] is None

    def test_unknown_name_raises(self):
        with pytest.raises(ValueError):
            stt.note_counter("sell_strik", {})

    def test_daily_report_hook_pushes_it(self):
        """接线：日报钩子里确有 `note_counter("sell_strike", ...)`（删了这行 ⇒ P2 永远是 checks_skipped）。"""
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1] / "alpha_hive_daily_report.py").read_text(encoding="utf-8")
        assert '_timing.note_counter("sell_strike", _ssl.stats())' in src
