"""Alpha Bot「标的 · 成交」子页（成交榜，v0.45.776）的守卫。全部离线（合成链注入 `fetch_fn`）。

每组回答一句「谁会红」：
  · 排名：按成交量从高到低、只收有成交的、筛→排→截断、汇总不受截断影响（`TestSelect`）；
  · 不当 0：缺成交量 / 认不出的合约单独计数、OI 为 0 时比值写空、没有中间价时约成交额写空（`TestNoFakeZero`）；
  · 不另取链：标的页刚现算过 ⇒ 成交榜不多打一次取数；这次现算没取到链 ⇒ 不拿上一次的链冒充（`TestReusesLiveChain`）；
  · 收盘后当天到期的合约照样计入总量与排名，但不拿收盘后的报价估它们的时间价值（`TestExpiredToday`）；
  · 参数先验：错参数 ⇒ 400 + 参数名、不白拉链（`TestParams`）；
  · 纯度、接线（子页 tab、帮助页章节、规则常量出自 /api/method）（`TestPurityAndWiring`）。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from alphabot import synthetic as syn
from alphabot import volume_board as VB
from alphabot.service import AlphaBotService, BadRequest, RAW_KEEP

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "alphabot" / "static"
AS_OF = "2026-09-01"


def _svc(fetch=None, **kw):
    kw.setdefault("bars_fn", lambda t: {"available": True, "source": "demo", "bars": syn.demo_bars(t, AS_OF)})
    return AlphaBotService(fetch_fn=fetch or (lambda t, as_of=None: syn.demo_fetch(t, as_of=AS_OF)), **kw)


def _client(svc, port=8765):
    from starlette.testclient import TestClient
    from alphabot.server import create_app
    return TestClient(create_app(svc, port=port), base_url=f"http://127.0.0.1:{port}")


def _c(cp, k, vol, oi=1000.0, bid=1.0, ask=1.2, exp="2026-09-18", **kw):
    return {"symbol": f"X{exp}{cp}{k}", "cp": cp, "strike": k, "expiry": exp, "dte": 17, "volume": vol, "oi": oi,
            "bid": bid, "ask": ask, "iv": 0.4, "delta": 0.3 if cp == "C" else -0.3, **kw}


def _raw(contracts, S=100.0):
    return {"as_of": AS_OF, "underlying_price": S, "contracts": contracts, "session_live": True}


P = VB.parse_params({})


class TestSelect:
    def test_ranked_by_volume_desc_and_untraded_dropped(self):
        full = VB.build(_raw([_c("C", 105, 50), _c("P", 95, 900), _c("C", 110, 0), _c("P", 90, 300)]))
        out = VB.select(full, P)
        assert [r["volume"] for r in out["rows"]] == [900, 300, 50]
        assert [r["rank"] for r in out["rows"]] == [1, 2, 3]
        assert out["summary"]["n_traded"] == 3

    def test_summary_covers_whole_scope_not_just_listed(self):
        rows = [_c("C", 100 + i, 10 + i) for i in range(60)] + [_c("P", 90, 5)]
        out = VB.select(VB.build(_raw(rows)), VB.parse_params({"limit": "25"}))
        assert len(out["rows"]) == 25
        tot = sum(10 + i for i in range(60)) + 5
        assert out["summary"]["total_volume"] == tot
        assert out["summary"]["top_volume_share_pct"] == round(sum(r["volume"] for r in out["rows"]) / tot * 100, 1)
        assert out["rows"][0]["volume_share_pct"] == round(69 / tot * 100, 2)

    def test_side_and_expiry_filters(self):
        rows = [_c("C", 105, 100), _c("P", 95, 200), _c("P", 95, 999, exp="2026-10-16")]
        full = VB.build(_raw(rows))
        out = VB.select(full, VB.parse_params({"side": "put", "expiry": "2026-09-18"}))
        assert [(r["side"], r["volume"]) for r in out["rows"]] == [("put", 200)]
        assert out["summary"]["call_volume"] == 0 and out["summary"]["put_volume"] == 200
        with pytest.raises(VB.ParamError) as ei:
            VB.select(full, VB.parse_params({"expiry": "2030-01-18"}))
        assert ei.value.param == "expiry"

    def test_vol_oi_sort_pushes_small_volume_and_zero_oi_last(self):
        lo = VB.RULES["vol_oi_min_volume"]
        rows = [_c("C", 101, lo - 1, oi=1),          # 比值最大，但成交量太小
                _c("C", 102, 5000, oi=0),             # OI 为 0：比值空
                _c("C", 103, 2000, oi=1000),          # 2×
                _c("C", 104, 600, oi=100)]            # 6×
        out = VB.select(VB.build(_raw(rows)), VB.parse_params({"sort": "vol_oi"}))
        assert [r["strike"] for r in out["rows"]][:2] == [104, 103]
        assert {r["strike"] for r in out["rows"][2:]} == {101, 102}

    def test_time_value_estimate_and_otm_sign(self):
        out = VB.select(VB.build(_raw([_c("C", 110, 10, bid=2.0, ask=3.0), _c("P", 110, 5, bid=11.0, ask=11.4)])), P)
        call = next(r for r in out["rows"] if r["side"] == "call")
        put = next(r for r in out["rows"] if r["side"] == "put")
        assert call["intrinsic"] == 0 and call["tv_notional_est"] == 10 * 2.5 * 100      # 虚值：全是时间价值
        assert put["intrinsic"] == 10.0 and put["time_value"] == 1.2                      # 实值：中间价 11.2 − 内在 10
        assert put["tv_notional_est"] == 5 * 1.2 * 100
        assert call["otm_pct"] == 10.0 and put["otm_pct"] == -10.0      # 110 的 put 在 100 现价下是实值

    def test_deep_itm_does_not_inflate_its_side(self):
        """v0.45.786 的起因：深度实值长期 put 一张 $190 多、几乎全是内在价值；连内在价值一起算会让 Put 侧看上去钱多得多。"""
        rows = [_c("C", 105, 1000, bid=1.0, ask=1.2),                       # 虚值 call：时间价值 1.1
                _c("P", 300, 1000, bid=200.0, ask=201.0, exp="2028-12-15")]  # 深度实值 put：内在 200、时间价值 0.5
        s = VB.select(VB.build(_raw(rows)), P)["summary"]
        assert s["call_tv_notional_est"] == pytest.approx(1000 * 1.1 * 100)
        assert s["put_tv_notional_est"] == 1000 * 0.5 * 100
        assert s["put_tv_notional_est"] < s["call_tv_notional_est"]

    def test_mid_below_intrinsic_counts_and_clamps_to_zero(self):
        out = VB.select(VB.build(_raw([_c("P", 120, 50, bid=19.0, ask=19.6), _c("P", 120, 0, bid=19.0, ask=19.6,
                                                                               exp="2026-10-16")])), P)
        r = out["rows"][0]
        assert r["time_value"] == 0 and r["time_value_below_intrinsic"] is True and r["tv_notional_est"] == 0
        assert out["summary"]["n_time_value_below_intrinsic"] == 1        # 没成交的那张不计

    def test_zero_dte_share(self):
        rows = [_c("C", 105, 100, bid=1.0, ask=1.0, dte=0), _c("C", 105, 300, bid=1.0, ask=1.0, exp="2026-10-16")]
        s = VB.select(VB.build(_raw(rows)), P)["summary"]
        assert s["zero_dte_tv_share_pct"] == 25.0

    def test_no_volume_today_is_reported_not_empty_success(self):
        out = VB.select(VB.build(_raw([_c("C", 105, 0), _c("P", 95, 0)])), P)
        assert out["rows"] == [] and out["reason"] == "no_volume_today"


class TestNoFakeZero:
    def test_missing_volume_and_unparseable_are_counted(self):
        rows = [_c("C", 105, None), _c("X", 100, 50), _c("P", 95, 10)]
        full = VB.build(_raw(rows))
        assert full["counts"] == {"n_contracts": 3, "n_unparseable": 1, "n_volume_missing": 1, "n_traded": 1}

    def test_zero_oi_ratio_and_missing_mid_are_none(self):
        out = VB.select(VB.build(_raw([_c("C", 105, 50, oi=0, bid=None), _c("P", 95, 20, bid=1.5, ask=1.0)])), P)
        r0, r1 = out["rows"]
        assert r0["vol_oi"] is None and r0["tv_notional_est"] is None and r0["time_value"] is None
        assert r1["tv_notional_est"] is None                    # ask < bid：不是有效报价

    @pytest.mark.parametrize("raw,reason", [(None, "no_chain"), ({"underlying_price": None, "contracts": [1]},
                                            "underlying_price_unavailable"), (_raw([]), "no_contracts")])
    def test_unavailable_reasons_are_registered(self, raw, reason):
        full = VB.build(raw)
        assert full == {"data_available": False, "reason": reason}
        assert reason in VB.REASONS


class TestExpiredToday:
    """v0.45.883：取链层为了算 gamma 把当天到期、已收盘的合约从 `contracts` 剔除，成交榜此前直接沿用 ⇒ 总成交量少三到七成，
    页面还写「其中当天到期占 0%」（2026-12-24 收盘后 NVDA：页面 161 万张，实际 327 万张）。"""
    GONE = [_c("C", 101, 900, oi=100, bid=0.0, ask=0.01, exp=AS_OF, dte=0), _c("P", 99, 300, bid=0.1, ask=0.07, exp=AS_OF, dte=0)]
    LEFT = [_c("C", 105, 200, bid=1.0, ask=1.0), _c("P", 95, 100, bid=1.0, ask=1.0)]

    def _out(self, p=P):
        return VB.select(VB.build(_raw(self.LEFT) | {"session_live": False, "expired_today": self.GONE}), p)

    def test_they_count_in_totals_and_ranking(self):
        o = self._out()
        s = o["summary"]
        assert (s["total_volume"], s["call_volume"], s["put_volume"]) == (1500, 1100, 400)
        assert [r["volume"] for r in o["rows"]] == [900, 300, 200, 100] and [r["expired"] for r in o["rows"]] == [True, True, False, False]
        assert (s["expired_volume"], s["expired_volume_pct"], s["n_expired_traded"]) == (1200, 80.0, 2)
        assert AS_OF in o["expiries"], "到期日下拉里要选得到"

    def test_after_close_quotes_are_not_used_and_share_is_unknown_not_zero(self):
        o = self._out()
        top = o["rows"][0]
        assert all(top[k] is None for k in ("bid", "ask", "mid", "time_value", "tv_notional_est", "iv", "delta"))
        assert top["vol_oi"] == 9.0, "成交量与 OI 是真的，比值照给"
        s = o["summary"]
        assert s["zero_dte_tv_share_pct"] is None, "估不出来就是不知道，不能写成 0%"
        assert s["call_tv_notional_est"] == 200 * 1.0 * 100 and s["put_tv_notional_est"] == 100 * 1.0 * 100

    def test_filter_to_that_expiry(self):
        o = self._out(VB.parse_params({"expiry": AS_OF, "side": "put"}))
        assert [r["volume"] for r in o["rows"]] == [300] and o["summary"]["expired_volume_pct"] == 100.0

    def test_a_side_nobody_can_estimate_is_unknown_not_zero(self):
        only = self._out(VB.parse_params({"expiry": AS_OF}))["summary"]
        assert only["call_tv_notional_est"] is None and only["put_tv_notional_est"] is None, "表里每行都是「—」，合计不能写 $0"
        calls = self._out(VB.parse_params({"side": "call"}))["summary"]
        assert calls["call_tv_notional_est"] == 200 * 100 and calls["put_tv_notional_est"] == 0, "没有合约落在范围里：就是 0"

    def test_in_session_nothing_changes(self):
        s = VB.select(VB.build(_raw([_c("C", 105, 100, bid=1.0, ask=1.0, dte=0)] + self.LEFT)), P)["summary"]
        assert s["zero_dte_tv_share_pct"] == 25.0 and s["expired_volume"] == 0 and s["n_expired_traded"] == 0

    def test_only_expired_contracts_left_is_still_a_board(self):
        o = VB.select(VB.build(_raw([]) | {"expired_today": self.GONE}), P)
        assert o["data_available"] and o["summary"]["total_volume"] == 1200

    def test_the_live_chain_carries_them_to_the_board_but_not_into_gamma(self):
        def fetch(t, as_of=None):
            raw, why = syn.demo_fetch(t, as_of=AS_OF)
            gone = [{**c, "expiry": AS_OF, "dte": 0, "volume": 5000.0, "oi": 1e7, "gamma": 9.0} for c in raw["contracts"][:4]]
            return {**raw, "expired_today": gone}, why
        plain, svc = _svc(), _svc(fetch)
        assert svc.live("NVDA")["views"] == plain.live("NVDA")["views"], "GEX 那边一点都不能变"
        a, b = plain.volume_board("NVDA")["summary"], svc.volume_board("NVDA")["summary"]
        assert b["total_volume"] == a["total_volume"] + 20000 and b["expired_volume"] == 20000

    def test_page_says_so(self):
        js = (STATIC / "pages" / "volume.js").read_text(encoding="utf-8")
        assert "s.expired_volume" in js and "当天到期、已收盘的" in js and "x.expired" in js and "估不出来，不在内" in js


class TestReusesLiveChain:
    def _counting(self):
        calls = []

        def fetch(t, as_of=None):
            calls.append(t)
            return syn.demo_fetch(t, as_of=AS_OF)
        return fetch, calls

    def test_board_after_live_does_not_fetch_again(self):
        fetch, calls = self._counting()
        svc = _svc(fetch)
        assert svc.live("NVDA")["data_available"]
        n = len(calls)
        out = svc.volume_board("NVDA")
        assert out["data_available"] and out["rows"]
        assert len(calls) == n, "成交榜另取了一次链"
        # 和标的页是同一份链：总成交量 = 那份链逐合约加总
        raw, _ = syn.demo_fetch("NVDA", as_of=AS_OF)
        assert out["summary"]["total_volume"] == sum(c["volume"] for c in raw["contracts"] if c["volume"])

    def test_force_refetches(self):
        fetch, calls = self._counting()
        svc = _svc(fetch)
        svc.volume_board("NVDA")
        n = len(calls)
        svc.volume_board("NVDA", {"force": "1"})
        assert len(calls) > n

    def test_evicted_chain_triggers_one_recompute(self):
        fetch, calls = self._counting()
        svc = _svc(fetch)
        others = ["AAPL", "MSFT", "TSLA", "AMD", "META"][:RAW_KEEP]
        for t in ["NVDA", *others]:
            svc.live(t)
        assert "NVDA" not in svc._raw_last
        n = len(calls)
        out = svc.volume_board("NVDA")
        assert out["data_available"] and len(calls) == n + 1
        assert len(svc._raw_last) <= RAW_KEEP

    def test_failed_refetch_does_not_reuse_previous_chain(self):
        state = {"ok": True}

        def fetch(t, as_of=None):
            return syn.demo_fetch(t, as_of=AS_OF) if state["ok"] else (None, "cboe_http_error")
        svc = _svc(fetch)
        assert svc.volume_board("NVDA")["data_available"]
        state["ok"] = False
        out = svc.volume_board("NVDA", {"force": "1"})
        assert out["data_available"] is False and out["fetch_failed"] is True
        assert "NVDA" not in svc._raw_last


    def test_previous_chain_stays_readable_while_recomputing(self):
        """二次检查 #2：现算一开始就清旧链 ⇒ 轮询线程重算同一只票的那几秒里，成交榜读不到链、以为被挤掉、再多打一次取数。
        旧链要留到这次取到新链（或确定取不到）为止。"""
        seen = []
        svc = None

        def fetch(t, as_of=None):
            if svc is not None and svc._raw_last:
                seen.append(t in svc._raw_last)
            return syn.demo_fetch(t, as_of=AS_OF)
        svc = _svc(fetch)
        svc.live("NVDA")
        seen.clear()
        svc.live("NVDA", force=True)
        assert seen == [True], "重算进行中旧链已被清掉"

    def test_ticker_refresh_then_board_fetches_once(self):
        """二次检查 #1：「重新拉取」= 标的页 live(force) + 成交榜请求。页面不带 force ⇒ 整个过程只取一次链。"""
        calls = []
        svc = _svc(lambda t, as_of=None: calls.append(t) or syn.demo_fetch(t, as_of=AS_OF))
        svc.live("NVDA")
        calls.clear()
        svc.live("NVDA", force=True)                 # 顶部「重新拉取」
        svc.volume_board("NVDA")                     # 随后本页自己的请求（不带 force）
        assert calls == ["NVDA"]
        js = (STATIC / "pages" / "volume.js").read_text(encoding="utf-8")
        code = "\n".join(ln for ln in js.splitlines() if not ln.lstrip().startswith("//"))
        assert "force" not in code, "成交榜页又带上了 force：同一次「重新拉取」会打两遍 CBOE"

class TestParams:
    @pytest.mark.parametrize("q,param", [({"side": "both"}, "side"), ({"sort": "iv"}, "sort"), ({"limit": "7"}, "limit"),
                                         ({"limit": "x"}, "limit"), ({"expiry": "9/18"}, "expiry"), ({"foo": "1"}, "foo")])
    def test_bad_params_rejected_before_fetch(self, q, param):
        calls = []
        svc = _svc(lambda t, as_of=None: calls.append(t) or syn.demo_fetch(t, as_of=AS_OF))
        with pytest.raises(BadRequest) as ei:
            svc.volume_board("NVDA", q)
        assert ei.value.param == param and calls == []

    def test_http_route(self):
        c = _client(_svc())
        r = c.get("/api/volume-board/NVDA?side=call&sort=time_value&limit=25")
        assert r.status_code == 200
        body = r.json()
        assert body["params"] == {"side": "call", "sort": "time_value", "limit": 25, "expiry": None}
        assert body["rows"] and all(x["side"] == "call" for x in body["rows"])
        ests = [x["tv_notional_est"] for x in body["rows"] if x["tv_notional_est"] is not None]
        assert ests == sorted(ests, reverse=True)
        bad = c.get("/api/volume-board/NVDA?sort=iv")
        assert bad.status_code == 400 and bad.json().get("param") == "sort"


# ─────────────────────────────── 纯度与接线

ALLOWED_IMPORTS = {"__future__", "math", "typing"}
FORBIDDEN = {"open", "Path", "os", "time", "datetime", "now", "today", "requests", "urlopen", "__import__"}


def _violations(src: str):
    out = []
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Import):
            out += [a.name for a in n.names if a.name.split(".")[0] not in ALLOWED_IMPORTS]
        elif isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] not in ALLOWED_IMPORTS:
            out.append(n.module)
        elif isinstance(n, ast.Name) and n.id in FORBIDDEN:
            out.append(n.id)
        elif isinstance(n, ast.Attribute) and n.attr in FORBIDDEN:
            out.append(n.attr)
    return out


class TestPurityAndWiring:
    SRC = ROOT / "alphabot" / "volume_board.py"

    def test_module_is_pure(self):
        assert _violations(self.SRC.read_text(encoding="utf-8")) == []

    @pytest.mark.parametrize("inject", ["import os\n", "import sell_strike_levels\n", "x = open('f')\n",
                                        "from datetime import datetime\n"])
    def test_purity_has_teeth(self, inject):
        assert _violations(self.SRC.read_text(encoding="utf-8") + inject)

    def test_ticker_tab_and_help_section(self):
        tk = (STATIC / "pages" / "ticker.js").read_text(encoding="utf-8")
        assert '["volume", "成交"]' in tk and 'volume: "volume"' in tk
        assert re.search(r"\{[^}]*\bvolume\b[^}]*\}\[tab\]", tk)
        assert '  ["volume", "标的 · 成交榜"' in (STATIC / "pages" / "help.js").read_text(encoding="utf-8")

    def test_page_reads_rules_from_server_not_hardcoded(self):
        js = (STATIC / "pages" / "volume.js").read_text(encoding="utf-8")
        assert "R.vol_oi_min_volume" in js                         # 阈值只经 rules 给页面
        assert not re.search(r"不足\s*\d+\s*张", js)               # 不在页面里写死这个数
        m = _client(_svc()).get("/api/method").json()["volume_board"]
        assert m["vol_oi_min_volume"] == VB.RULES["vol_oi_min_volume"] and m["raw_keep"] == RAW_KEEP
        assert set(m["reasons"]) == set(VB.REASONS)
