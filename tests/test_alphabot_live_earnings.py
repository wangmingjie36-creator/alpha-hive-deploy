"""标的页「卖权」子页的财报状态（v0.45.883）的守卫。全部离线：合成链 + 合成账本，不打网。

此前 `service.live` 没把财报日接给现算 ⇒ 每只票恒为黄色「未知」，到期前真有财报也不提醒。每组回答一句「谁会红」：
  · 到期前 / 到期后对**此刻选中的到期日**现判，不照抄账本那一行（`TestJudgedOnTheLiveExpiry`）；
  · 判不了写原因；指数与宽基 / 板块 ETF 写「不适用」，不写「未知」（`TestUnknownAndNotApplicable`）；
  · 单只股票的杠杆 ETF 看正股的财报，不能写成「没有财报」（`TestSingleStockEtf`）；演示模式不读账本（`TestReadOnly`）；
  · 「怎么卖」的到期前警告跟着亮、只在真有时亮（`TestHowtoFollows`）；
  · 只读：不写账本、账本读不了不连坐水平（`TestReadOnly`）。
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from alphabot import service as SV
from alphabot import synthetic as syn
from alphabot.service import AlphaBotService
from tests.test_alphabot_premium import _fingerprint, _ledger

AS_OF = "2026-10-09"


def _svc(root, as_of=AS_OF):
    return AlphaBotService(fetch_fn=lambda t, as_of_=None, **k: syn.demo_fetch(t, as_of=as_of),
                           bars_fn=lambda t: {"available": False, "reason": "x"}, ledger_dir=root)


def _exp(tenor="monthly", as_of=AS_OF, t="NVDA"):
    from sell_strike_report import compute_live_detail
    return compute_live_detail(t, fetch_fn=lambda x, as_of_=None, **k: syn.demo_fetch(x, as_of=as_of))["tenors"][tenor]["expiry"]


def _cautions(d, tenor="monthly", structure="short_put"):
    return {c["code"]: c["level"] for c in d["howto"]["tenors"][tenor][structure]["route"]["cautions"]}


class TestJudgedOnTheLiveExpiry:
    def test_before_and_after(self, tmp_path):
        exp = date.fromisoformat(_exp())
        for delta, want in ((-1, "before_expiry"), (0, "before_expiry"), (1, "after_expiry")):
            day = (exp + timedelta(days=delta)).isoformat()
            d = _svc(_ledger(tmp_path / f"l{delta}", [(AS_OF, "NVDA", "recorded", {"earnings_date": day})])).live("NVDA")
            assert d["tenors"]["monthly"]["earnings_status"] == want, (delta, exp)
            assert d["earnings"]["status"] == "known" and d["earnings"]["date"] == day and d["earnings"]["scan_date"] == AS_OF

    def test_does_not_copy_the_ledger_rows_verdict(self, tmp_path):
        """账本那行按它当天的到期日判「到期后」；过几天现算换了更远的到期日，就该变成「到期前」。"""
        later = "2026-10-13"                 # 离那次扫描 2 个交易日，还在「扫描太旧」的界限之内
        old_exp, new_exp = _exp(), _exp(as_of=later)
        assert old_exp < new_exp, "夹具前提：到期日真的换了"
        day = new_exp
        led = _ledger(tmp_path / "led", [(AS_OF, "NVDA", "recorded", {"earnings_date": day})])
        from sell_strike_ledger import TENORS, _load_shard, _shard_paths
        row = next(r for r in _load_shard(_shard_paths("monthly", led)[-1])[0] if r["ticker"] == "NVDA")
        assert "monthly" in TENORS and row["earnings_status"] == "after_expiry"
        assert _svc(led, later).live("NVDA")["tenors"]["monthly"]["earnings_status"] == "before_expiry"

    def test_scan_says_none_is_none_not_unknown(self, tmp_path):
        d = _svc(_ledger(tmp_path / "l", [(AS_OF, "NVDA", "recorded", {"earnings_date": None})])).live("NVDA")
        assert d["tenors"]["monthly"]["earnings_status"] == "none" and d["earnings"]["status"] == "none"


    def test_an_old_scan_is_unknown_with_the_reason(self, tmp_path):
        led = _ledger(tmp_path / "led", [(AS_OF, "NVDA", "recorded", {"earnings_date": "2026-11-20"})])
        d = _svc(led, "2026-10-26").live("NVDA")
        assert d["tenors"]["monthly"]["earnings_status"] == "unknown" and d["earnings"]["reason"].startswith("scan_too_old")
        assert "{}" not in d["earnings"]["reason_zh"]


class TestUnknownAndNotApplicable:
    def test_not_in_recent_scans(self, tmp_path):
        d = _svc(_ledger(tmp_path / "l", [(AS_OF, "JNJ", "recorded", {"earnings_date": "2026-10-20"})])).live("NVDA")
        assert d["tenors"]["monthly"]["earnings_status"] == "unknown"
        assert d["earnings"]["status"] == "unknown" and d["earnings"]["reason_zh"], "判不了要写为什么"

    @pytest.mark.parametrize("t", ["_SPX", "XLK", "SPY"])
    def test_index_and_etf_are_not_applicable(self, tmp_path, t):
        e = _svc(tmp_path / "none").live(t)["earnings"]
        assert e["status"] == "not_applicable" and "没有财报" in e["reason_zh"]

    def test_etf_list_never_contains_a_stock_from_the_watchlist(self):
        """写错一只个股进这份名单 ⇒ 它的财报永远不提醒。名单里有的，每日扫描名单里不该有（指数 ETF 除外）。"""
        import config
        assert not SV.NO_EARNINGS_ETFS & (set(config.WATCHLIST) - {"SPY", "QQQ", "IWM", "DIA"})


class TestSingleStockEtf:
    def test_follows_the_underlying(self, tmp_path):
        """NVDL 是 NVDA 的两倍杠杆 ETF、用户的自选。写成「不适用（ETF 没有财报）」⇒ NVDA 财报前卖它的 put 一条提醒都没有。"""
        exp = date.fromisoformat(_exp(t="NVDL"))
        led = _ledger(tmp_path / "l", [(AS_OF, "NVDA", "recorded", {"earnings_date": exp.isoformat()})])
        d = _svc(led).live("NVDL")
        assert d["tenors"]["monthly"]["earnings_status"] == "before_expiry"
        assert (d["earnings"]["status"], d["earnings"]["of"], d["earnings"]["date"]) == ("known", "NVDA", exp.isoformat())
        assert _cautions(d)["earnings_before_expiry"] == "warn"
        assert _svc(led).live("NVDA")["earnings"]["of"] is None

    def test_no_single_stock_etf_is_listed_as_having_no_earnings(self):
        assert not SV.NO_EARNINGS_ETFS & set(SV.SINGLE_STOCK_ETFS)
        import config
        known = SV.NO_EARNINGS_ETFS | set(SV.SINGLE_STOCK_ETFS) | set(config.WATCHLIST)
        assert set(SV.YF_NO_WATCH_TICKERS) <= known, "本机常看的票里多了一只既不在扫描名单、又没归类的：是 ETF 就登记它看谁的财报"


class TestHowtoFollows:
    def test_warning_lights_only_when_it_is_before_expiry(self, tmp_path):
        exp = date.fromisoformat(_exp())
        hit = _svc(_ledger(tmp_path / "a", [(AS_OF, "NVDA", "recorded", {"earnings_date": exp.isoformat()})])).live("NVDA")
        miss = _svc(_ledger(tmp_path / "b", [(AS_OF, "NVDA", "recorded", {"earnings_date": (exp + timedelta(days=9)).isoformat()})])).live("NVDA")
        assert _cautions(hit)["earnings_before_expiry"] == "warn"
        assert not {"earnings_before_expiry", "earnings_unknown"} & set(_cautions(miss))


class TestReadOnly:
    def test_ledger_untouched(self, tmp_path):
        led = _ledger(tmp_path / "l", [(AS_OF, "NVDA", "recorded", {"earnings_date": "2026-10-20"})])
        before = _fingerprint(led)
        _svc(led).live("NVDA")
        assert _fingerprint(led) == before

    def test_demo_does_not_read_the_ledger(self, tmp_path):
        """演示模式横幅写着「不读账本」：不能把真账本里的财报日配在合成链上。"""
        led = _ledger(tmp_path / "l", [(AS_OF, "NVDA", "recorded", {"earnings_date": "2026-10-20"})])
        svc = AlphaBotService(demo=True, fetch_fn=lambda t, as_of_=None, **k: syn.demo_fetch(t, as_of=AS_OF),
                              bars_fn=lambda t: {"available": False, "reason": "x"}, ledger_dir=led)
        d = svc.live("NVDA")
        assert d["earnings"]["status"] == "unknown" and d["earnings"]["date"] is None and "演示模式" in d["earnings"]["reason_zh"]
        assert d["tenors"]["monthly"]["earnings_status"] == "unknown"

    def test_a_broken_reader_does_not_take_the_levels_down(self, tmp_path, monkeypatch):
        svc = _svc(tmp_path / "x")
        monkeypatch.setattr(svc, "_premium_earnings", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
        d = svc.live("NVDA")
        assert d["data_available"] and d["views"] and d["tenors"]["monthly"]["earnings_status"] == "unknown"
        assert d["earnings"]["reason"] == "exception:RuntimeError"
