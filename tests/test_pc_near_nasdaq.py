"""v0.45.823：不过滤近端 P/C 的 Nasdaq 补算（`pc_near_nasdaq`）——只展示，扫描末尾、评分之后跑。

全离线：`get_json` / `cboe_payload` 注入假实现，假时钟、假 sleep，一个真请求都不发。"""
from __future__ import annotations

import ast
import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import dashboard_renderer as DR
import pc_near_nasdaq as PN

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
NOW_ET = datetime(2026, 11, 25, 17, 0, tzinfo=ET)        # 周三收盘后 ⇒ 数据所属交易日 11-25
SESSION = "2026-11-25"
# 窗口内两个到期日（DTE 3 / 24）、窗外一个（DTE 114）、当天到期一个（DTE 0）
EXPIRIES = ("2026-11-25", "2026-11-28", "2026-12-19", "2027-03-19")


def _ymd(e):
    y, m, d = e.split("-")
    return f"{y[2:]}{m}{d}"


def _drill(root, e, k):
    pad = root.lower() + "-" * max(0, 6 - len(root))
    return f"/market-activity/stocks/{root.lower()}/option-chain/call-put-options/{pad}{_ymd(e)}c{int(k * 1000):08d}"


def _payload(root, oi=None, *, as_of="AS OF NOV 25, 2026", n=3, total_delta=0, extra_rows=()):
    """每个到期日 n 个行权价，call OI = oi[e][0]，put OI = oi[e][1]（字符串，含千分位）。"""
    oi = oi or {e: ("1,000", "500") for e in EXPIRIES}
    rows = []
    for e in EXPIRIES:
        rows.append({"expirygroup": e, "strike": None, "drillDownURL": None})
        for i in range(n):
            c, p = oi.get(e, ("--", "--"))
            rows.append({"strike": f"{100 + i}.00", "c_Openinterest": c, "p_Openinterest": p,
                         "drillDownURL": _drill(root, e, 100 + i)})
    rows += list(extra_rows)
    return {"data": {"totalRecord": len(rows) + total_delta, "lastTrade": f"LAST TRADE: $1 ({as_of})",
                     "table": {"rows": rows}}}


def _cboe_options(root, oi=None, n=3):
    """与 `_payload` 同一批合约的 CBOE 形态（canary 用）。"""
    oi = oi or {e: (1000, 500) for e in EXPIRIES}
    out = []
    for e in EXPIRIES:
        for i in range(n):
            c, p = oi.get(e, (0, 0))
            for cp, v in (("C", c), ("P", p)):
                out.append({"option": f"{root}{_ymd(e)}{cp}{(100 + i) * 1000:08d}", "open_interest": v})
    return out


class FakeNet:
    """`responses[ticker]` = payload dict / 异常实例；URL 里认票（`/quote/<SYM>/`），记下每次请求。"""

    def __init__(self, responses, info=None):
        self.responses, self.info, self.urls = responses, info or {}, []

    def __call__(self, url):
        self.urls.append(url)
        sym = re.search(r"/quote/([^/]+)/", url).group(1)
        src = self.info if "/info?" in url else self.responses
        v = src.get(sym)
        if isinstance(v, list):                         # 依次返回：[异常, payload] = 第一次失败、第二次成功
            v = v.pop(0) if len(v) > 1 else v[0]
        if isinstance(v, Exception):
            raise v
        if v is None:
            raise OSError(f"no fake for {sym}")
        return v


def _rec(chain_source="yfinance", pc="MISSING"):
    det = {"chain_source": chain_source, "put_call_ratio": 0.9}
    if pc != "MISSING":
        det["pc_near_unfiltered"] = pc
    return {"final_score": 5.0, "agent_details": {"OracleBeeEcho": {"details": det}}}


def _det(swarm, t):
    return swarm[t]["agent_details"]["OracleBeeEcho"]["details"]


def _cboe(vintage=SESSION, root="AAPL", **kw):
    return lambda t: {"last_trade_time": f"{vintage}T16:00:00", "options": _cboe_options(root, **kw)}


def _run(swarm, net, *, cboe=None, clock=None, started=None, now_wall=1_000_000.0, sleeps=None, report_date=SESSION):
    return PN.backfill(swarm, scan_started_at=started, now_wall=now_wall, get_json=net,
                       cboe_payload=cboe or _cboe(), clock=clock or (lambda: 0.0),
                       sleep=(sleeps.append if sleeps is not None else (lambda s: None)), now_et=NOW_ET,
                       report_date=report_date)


@pytest.fixture(autouse=True)
def _vintage_from_fake(monkeypatch):
    """假 CBOE payload 只带 `last_trade_time`；`_payload_vintage_date` 的真实现要看更多字段，这里按日期前缀取。"""
    import cboe_options as CO
    monkeypatch.setattr(CO, "_payload_vintage_date", lambda d: (d.get("last_trade_time") or "")[:10] or None)


def _base_swarm(**targets):
    s = {"AAPL": _rec("cboe", pc={"ratio": 0.5})}           # canary
    s.update(targets)
    return s


# ═══════════════════════════════ 纯函数 ═══════════════════════════════

class TestParse:
    def test_padded_roots_and_header_rows(self):
        opts, info = PN.parse_chain(_payload("CVX"), "CVX")
        assert info == {"total": info["rows"], "rows": 16, "unparsed": 0, "foreign_root": 0, "as_of": SESSION}
        assert opts[0] == {"option": "CVX261125C00100000", "open_interest": "1000"}
        assert opts[1]["option"] == "CVX261125P00100000"

    def test_brk_b_root_and_symbol(self):
        assert (PN.nasdaq_symbol("BRK-B"), PN.occ_root("BRK-B")) == ("BRK.B", "BRKB")
        opts, info = PN.parse_chain(_payload("BRKB"), "BRK-B")
        assert info["foreign_root"] == 0 and opts[0]["option"].startswith("BRKB2611")

    def test_adjusted_root_kept_for_the_occ_parser_to_drop_foreign_root_counted(self):
        extra = [{"strike": "50.00", "c_Openinterest": "9,999", "p_Openinterest": "1",
                  "drillDownURL": _drill("CVX1", "2026-12-19", 50)},
                 {"strike": "50.00", "c_Openinterest": "9,999", "p_Openinterest": "1",
                  "drillDownURL": _drill("XOM", "2026-12-19", 50)}]
        opts, info = PN.parse_chain(_payload("CVX", extra_rows=extra), "CVX")
        assert info["foreign_root"] == 1
        assert any(o["option"].startswith("CVX1") for o in opts)
        res = __import__("cboe_options").pc_near_unfiltered(opts, date(2026, 11, 25))
        assert res["call_oi"] == 6000, "CVX1 不得混进 CVX（_parse_occ 不认带数字的 root）"

    def test_as_of_parsing(self):
        assert PN._parse_date("LAST TRADE: $1 (AS OF NOV 27, 2026)") == "2026-11-27"
        assert PN._parse_date("Nov 27, 2026") == "2026-11-27"
        assert PN._parse_date("LAST TRADE: $0 (AS OF )") is None

    def test_canary_compare(self):
        base = date(2026, 11, 25)
        cb = _cboe_options("AAPL")
        na, _ = PN.parse_chain(_payload("AAPL"), "AAPL")
        assert PN.canary_compare(cb, na, base, 45) == {"ok": True, "n": 12, "missing": 0, "differ": 0}
        bad, _ = PN.parse_chain(_payload("AAPL", {"2026-11-28": ("0", "500"), "2026-12-19": ("1,000", "500")}), "AAPL")
        r = PN.canary_compare(cb, bad, base, 45)
        assert (r["ok"], r["missing"] + r["differ"]) == (False, 3)
        extra, _ = PN.parse_chain(_payload("AAPL", n=4), "AAPL")
        assert PN.canary_compare(cb, extra, base, 45)["ok"], "Nasdaq 多列的合约不算不一致（NVDA 实测）"


# ═══════════════════════════════ 补算本身 ═══════════════════════════════

class TestBackfill:
    def test_fills_only_non_cboe_none_with_the_1_to_45_day_window(self):
        swarm = _base_swarm(TMUS=_rec(pc=None), NVDA=_rec("cboe", pc=None), OLD=_rec(), **{"BRK-B": _rec(pc=None)})
        net = FakeNet({"AAPL": _payload("AAPL"), "TMUS": _payload("TMUS"), "BRK.B": _payload("BRKB")})
        sleeps = []
        st = _run(swarm, net, sleeps=sleeps)
        d = _det(swarm, "TMUS")["pc_near_unfiltered"]
        # 窗口内两个到期日（DTE 3 / 24）× 3 个行权价：put 500×6 / call 1000×6
        assert (d["ratio"], d["expiries"], d["source"], d["base_date"], d["as_of"]) == \
               (0.5, 2, "nasdaq", SESSION, SESSION)
        assert "pc_near_unfiltered_reason" not in _det(swarm, "TMUS")
        assert _det(swarm, "BRK-B")["pc_near_unfiltered"]["ratio"] == 0.5
        assert _det(swarm, "NVDA")["pc_near_unfiltered"] is None and "pc_near_unfiltered_reason" not in _det(swarm, "NVDA")
        assert "pc_near_unfiltered" not in _det(swarm, "OLD"), "819 之前的记录不碰"
        assert "fromdate=2026-11-26&todate=2027-01-09" in net.urls[1]
        assert (st["targets"], st["attempted"], st["ok"], st["requests"]) == (2, 2, 2, 3)
        assert st["canary"] == {"ticker": "AAPL", "ok": True, "n": 12, "missing": 0, "differ": 0, "why": "ok"}
        assert sleeps == [PN.PACE_S, PN.PACE_S], "请求之间按 PACE_S 隔开，第一个不等"

    def test_canary_mismatch_writes_nothing(self):
        swarm = _base_swarm(TMUS=_rec(pc=None))
        net = FakeNet({"AAPL": _payload("AAPL", {"2026-11-28": ("7", "7"), "2026-12-19": ("7", "7")}),
                       "TMUS": _payload("TMUS")})
        st = _run(swarm, net)
        assert _det(swarm, "TMUS")["pc_near_unfiltered"] is None
        assert _det(swarm, "TMUS")["pc_near_unfiltered_reason"] == "canary_mismatch"
        assert not any("/TMUS/" in u for u in net.urls), "canary 不一致就不再取别的票"
        assert st["canary"]["ok"] is False and st["reasons"] == {"canary_mismatch": 1}

    def test_no_canary_when_cboe_is_stale_everywhere(self):
        swarm = _base_swarm(TMUS=_rec(pc=None))
        net = FakeNet({"TMUS": _payload("TMUS")})
        st = _run(swarm, net, cboe=_cboe(vintage="2026-11-24"))
        assert _det(swarm, "TMUS")["pc_near_unfiltered_reason"] == "no_canary" and net.urls == []
        assert st["reasons"] == {"no_canary": 1}
        swarm2 = {"TMUS": _rec(pc=None)}                        # 本轮一只 CBOE 票都没有
        _run(swarm2, FakeNet({"TMUS": _payload("TMUS")}))
        assert _det(swarm2, "TMUS")["pc_near_unfiltered_reason"] == "no_canary"

    def test_second_canary_candidate_is_tried(self):
        swarm = _base_swarm(AMZN=_rec("cboe", pc={"ratio": 0.7}), TMUS=_rec(pc=None))
        payloads = {"AAPL": None, "AMZN": {"last_trade_time": f"{SESSION}T16:00:00", "options": _cboe_options("AMZN")}}
        net = FakeNet({"AMZN": _payload("AMZN"), "TMUS": _payload("TMUS")})
        st = _run(swarm, net, cboe=payloads.get)
        assert st["canary"]["ticker"] == "AMZN" and st["ok"] == 1

    def test_canary_request_failure_and_block(self):
        swarm = _base_swarm(TMUS=_rec(pc=None))
        _run(swarm, FakeNet({"AAPL": OSError("timeout"), "TMUS": _payload("TMUS")}))
        assert _det(swarm, "TMUS")["pc_near_unfiltered_reason"] == "canary_failed"
        swarm = _base_swarm(TMUS=_rec(pc=None))
        _run(swarm, FakeNet({"AAPL": PN.NasdaqBlocked("HTTP 403"), "TMUS": _payload("TMUS")}))
        assert _det(swarm, "TMUS")["pc_near_unfiltered_reason"] == "nasdaq_blocked"

    def test_block_mid_run_stops_everything(self):
        swarm = _base_swarm(A=_rec(pc=None), B=_rec(pc=None), C=_rec(pc=None))
        net = FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A"), "B": PN.NasdaqBlocked("HTTP 429"),
                       "C": _payload("C")})
        st = _run(swarm, net)
        assert _det(swarm, "A")["pc_near_unfiltered"] is not None
        assert {_det(swarm, x)["pc_near_unfiltered_reason"] for x in ("B", "C")} == {"nasdaq_blocked"}
        assert not any("/C/" in u for u in net.urls), "被拒后不再发请求"
        assert st["reasons"] == {"ok": 1, "nasdaq_blocked": 2}

    def test_one_failure_only_drops_that_ticker(self):
        swarm = _base_swarm(A=_rec(pc=None), B=_rec(pc=None))
        st = _run(swarm, FakeNet({"AAPL": _payload("AAPL"), "A": OSError("reset"), "B": _payload("B")}))
        assert _det(swarm, "A")["pc_near_unfiltered_reason"] == "fetch_failed"
        assert _det(swarm, "B")["pc_near_unfiltered"]["ratio"] == 0.5
        assert st["reasons"] == {"fetch_failed": 1, "ok": 1}

    def test_transient_error_is_retried_once(self):
        swarm = _base_swarm(A=_rec(pc=None))
        net = FakeNet({"AAPL": _payload("AAPL"), "A": [OSError("EOF"), _payload("A")]})
        st = _run(swarm, net)
        assert _det(swarm, "A")["pc_near_unfiltered"]["ratio"] == 0.5
        assert sum("/A/" in u for u in net.urls) == 2 and st["requests"] == 3

    def test_malformed_payload_is_retried_once(self):
        """v0.45.838：11-30 生产 BRK-B 一次空内容（HTTP 200、`data` 为空）就记 bad_payload，事后重取正常。
        内容不成形与抛异常同样重试一次；两次都不成形才记 bad_payload，不多发第三次。"""
        swarm = _base_swarm(A=_rec(pc=None))
        net = FakeNet({"AAPL": _payload("AAPL"), "A": [{"data": None}, _payload("A")]})
        st = _run(swarm, net)
        assert _det(swarm, "A")["pc_near_unfiltered"]["ratio"] == 0.5
        assert sum("/A/" in u for u in net.urls) == 2 and st["requests"] == 3 and st["reasons"] == {"ok": 1}

        swarm2 = _base_swarm(A=_rec(pc=None))
        net2 = FakeNet({"AAPL": _payload("AAPL"), "A": [{"data": None}, "not-a-dict"]})
        st2 = _run(swarm2, net2)
        assert _det(swarm2, "A")["pc_near_unfiltered_reason"] == "bad_payload"
        assert sum("/A/" in u for u in net2.urls) == 2 and st2["reasons"] == {"bad_payload": 1}

    @pytest.mark.parametrize("payload,why", [
        (_payload("A", total_delta=5), "truncated"),
        (_payload("A", extra_rows=[{"strike": "9.00", "drillDownURL": "/weird"}]), "unparsed_rows"),
        (_payload("A", as_of="AS OF NOV 24, 2026"), "stale_vintage"),
        (_payload("A", {e: ("0", "5") for e in EXPIRIES}), "no_call_oi"),
        ({"data": None}, "bad_payload"),
    ])
    def test_reject_reasons(self, payload, why):
        swarm = _base_swarm(A=_rec(pc=None))
        _run(swarm, FakeNet({"AAPL": _payload("AAPL"), "A": payload}))
        assert _det(swarm, "A")["pc_near_unfiltered"] is None
        assert _det(swarm, "A")["pc_near_unfiltered_reason"] == why

    def test_empty_as_of_falls_back_to_info_then_unknown(self):
        swarm = _base_swarm(A=_rec(pc=None), B=_rec(pc=None))
        net = FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A", as_of="AS OF "), "B": _payload("B", as_of="AS OF ")},
                      info={"A": {"data": {"primaryData": {"lastTradeTimestamp": "Nov 25, 2026"}}},
                            "B": OSError("x")})
        st = _run(swarm, net)
        assert _det(swarm, "A")["pc_near_unfiltered"]["as_of"] == SESSION
        assert _det(swarm, "B")["pc_near_unfiltered"]["as_of"] is None and st["as_of_unknown"] == 1
        swarm2 = _base_swarm(A=_rec(pc=None))
        _run(swarm2, FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A", as_of="AS OF ")},
                             info={"A": {"data": {"primaryData": {"lastTradeTimestamp": "Nov 24, 2026"}}}}))
        assert _det(swarm2, "A")["pc_near_unfiltered_reason"] == "stale_vintage"

    def test_wall_clock_budget(self):
        t = {"v": 0.0}

        def clock():
            t["v"] += 130.0         # 起点 130、上限 370：A 在 260 开取，B 在 390 已超时
            return t["v"]
        swarm = _base_swarm(A=_rec(pc=None), B=_rec(pc=None), C=_rec(pc=None))
        st = _run(swarm, FakeNet({k: _payload(k) for k in ("AAPL", "A", "B", "C")}), clock=clock)
        assert _det(swarm, "A")["pc_near_unfiltered"] is not None
        assert {_det(swarm, x).get("pc_near_unfiltered_reason") for x in ("B", "C")} == {"budget_exhausted"}
        assert st["ok"] == 1

    def test_skipped_when_the_scan_is_already_late(self):
        """3 只 ⇒ Step 2 超时取下限 1800s；已用 1000s + 预算 240s > 0.6×1800 ⇒ 整步跳过、一个请求不发。"""
        swarm = _base_swarm(A=_rec(pc=None), C=_rec("cboe", pc=None))
        net = FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A")})
        st = _run(swarm, net, started=1_000_000.0 - 1000, now_wall=1_000_000.0)
        assert _det(swarm, "A")["pc_near_unfiltered_reason"] == "skipped_late" and net.urls == []
        assert st["reasons"] == {"skipped_late": 1}
        swarm2 = _base_swarm(A=_rec(pc=None), C=_rec("cboe", pc=None))
        _run(swarm2, FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A")}), started=1_000_000.0 - 100)
        assert _det(swarm2, "A")["pc_near_unfiltered"] is not None

    def test_past_report_date_is_not_filled_with_todays_data(self):
        """`--date` 补跑旧日期：Nasdaq 只给此刻的数据 ⇒ 一个请求都不发。报告日期 ≥ 此刻交易日（周末、PT 晚间）照补。"""
        swarm = _base_swarm(A=_rec(pc=None))
        net = FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A")})
        st = _run(swarm, net, report_date="2026-11-24")
        assert _det(swarm, "A")["pc_near_unfiltered_reason"] == "past_report_date" and net.urls == []
        assert st["reasons"] == {"past_report_date": 1}
        for rd in ("2026-11-26", None):
            swarm = _base_swarm(A=_rec(pc=None))
            _run(swarm, FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A")}), report_date=rd)
            assert _det(swarm, "A")["pc_near_unfiltered"] is not None, rd

    def test_past_the_deadline_no_retry_and_no_info_request(self):
        """过了预算线：失败不再重试、`AS OF` 为空也不再补取 /info（照算、交易日记未知）——一只票最多越线一个请求。"""
        info = {"A": {"data": {"primaryData": {"lastTradeTimestamp": "Nov 25, 2026"}}}}
        on_time = FakeNet({"A": _payload("A", as_of="AS OF ")}, info=info)
        res, why, _ = PN.fetch_one("A", session=SESSION, window_days=45, get_json=on_time, out_of_time=lambda: False)
        assert (why, res["as_of"], sum("/info?" in u for u in on_time.urls)) == ("ok", SESSION, 1)

        late = FakeNet({"A": _payload("A", as_of="AS OF ")}, info=info)
        res, why, _ = PN.fetch_one("A", session=SESSION, window_days=45, get_json=late, out_of_time=lambda: True)
        assert (why, res["as_of"], sum("/info?" in u for u in late.urls)) == ("ok", None, 0)

        failing = FakeNet({"B": OSError("EOF")})
        assert PN.fetch_one("B", session=SESSION, window_days=45, get_json=failing,
                            out_of_time=lambda: True)[1] == "fetch_failed"
        assert len(failing.urls) == 1, "过线后不重试"

        empty = FakeNet({"C": [{"data": None}, _payload("C")]})
        assert PN.fetch_one("C", session=SESSION, window_days=45, get_json=empty,
                            out_of_time=lambda: True)[1] == "bad_payload"
        assert len(empty.urls) == 1, "过线后内容不成形也不重试"

    def test_never_raises(self, monkeypatch):
        swarm = _base_swarm(A=_rec(pc=None))
        monkeypatch.setattr(PN, "canary_compare", lambda *a, **k: 1 / 0)
        st = _run(swarm, FakeNet({"AAPL": _payload("AAPL"), "A": _payload("A")}))
        assert _det(swarm, "A")["pc_near_unfiltered_reason"] == "exception" and st["reasons"] == {"exception": 1}

    def test_stats_is_none_until_run(self, monkeypatch):
        monkeypatch.setattr(PN, "_stats", None)
        assert PN.stats() is None


# ═══════════════════════════════ 与别处对账 ═══════════════════════════════

class TestContracts:
    def test_step2_timeout_matches_the_orchestrator(self):
        src = (ROOT / "scripts" / "alpha-hive-orchestrator.sh").read_text(encoding="utf-8")
        assert "STEP2_TIMEOUT=$(( TICKER_COUNT * 180 ))" in src
        assert '[ "$STEP2_TIMEOUT" -lt 1800 ] && STEP2_TIMEOUT=1800' in src
        assert PN.step2_timeout_s(30) == 5400 and PN.step2_timeout_s(5) == 1800

    def test_skip_fraction_stays_below_the_alert_line(self):
        import alert_manager
        assert PN.ELAPSED_SKIP_FRACTION * 1.25 <= alert_manager.STEP2_BUDGET_USED_P1

    def test_every_reason_has_page_text(self):
        assert set(DR._PC_NEAR_NASDAQ_WHY) == set(PN.REASONS) - {"ok"}

    def test_page_shows_source_and_reason(self):
        ok = DR._pc_near_unfiltered({"chain_source": "yfinance", "pc_near_unfiltered":
                                     {"ratio": 0.5, "expiries": 9, "window_days": 45, "source": "nasdaq",
                                      "as_of": SESSION}})
        assert "0.50（≤45天 · 9 个到期日 · Nasdaq）" in DR._pc_near_unfiltered_html(ok)
        unk = DR._pc_near_unfiltered({"chain_source": "yfinance", "pc_near_unfiltered":
                                      {"ratio": 0.5, "expiries": 9, "window_days": 45, "source": "nasdaq",
                                       "as_of": None}})
        assert "Nasdaq · 交易日未核对" in DR._pc_near_unfiltered_html(unk)
        why = DR._pc_near_unfiltered({"chain_source": "yfinance", "pc_near_unfiltered": None,
                                      "pc_near_unfiltered_reason": "canary_mismatch"})
        assert "Nasdaq 补算没成：Nasdaq 与 CBOE 对照不一致" in DR._pc_near_unfiltered_html(why)
        unrun = DR._pc_near_unfiltered({"chain_source": "yfinance", "pc_near_unfiltered": None})
        assert "未补算" in DR._pc_near_unfiltered_html(unrun)

    def test_wired_after_ml_reports_and_before_index(self):
        src = (ROOT / "alpha_hive_daily_report.py").read_text(encoding="utf-8")
        body = src.split("def _save_output_files(", 1)[1].split("\n    def ", 1)[0]
        i_ml = body.index("self._generate_ml_reports(report)")
        i_bf = body.index("self._backfill_pc_near_nasdaq()")
        i_ix = body.index("self._generate_index_html(report)")
        assert i_ml < i_bf < i_ix
        assert "self._scan_started_at = start_time" in src

    def test_report_method_writes_the_file_back_and_never_raises(self, tmp_path, monkeypatch):
        import json
        import alpha_hive_daily_report as R
        sr = tmp_path / ".swarm_results_2026-11-25.json"
        sr.write_text(json.dumps({"A": _rec(pc=None)}), encoding="utf-8")
        fake = type("F", (), {"report_dir": tmp_path, "date_str": "2026-11-25", "_scan_started_at": None})()

        def _bf(data, scan_started_at, report_date):
            assert report_date == "2026-11-25", "报告日期要传进去（补跑旧日期靠它挡）"
            _det(data, "A")["pc_near_unfiltered"] = {"ratio": 0.5}
            return {"targets": 1}
        monkeypatch.setattr(PN, "backfill", _bf)
        R.AlphaHiveDailyReporter._backfill_pc_near_nasdaq(fake)
        assert _det(json.loads(sr.read_text()), "A")["pc_near_unfiltered"] == {"ratio": 0.5}

        monkeypatch.setattr(PN, "backfill", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        R.AlphaHiveDailyReporter._backfill_pc_near_nasdaq(fake)      # 不抛

    def test_module_does_not_touch_scoring_keys(self):
        """只写两个展示键：`pc_near_unfiltered` 与 `pc_near_unfiltered_reason`。"""
        src = (ROOT / "pc_near_nasdaq.py").read_text(encoding="utf-8")
        written = set()
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.Assign):
                for tgt in n.targets:
                    if isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name) and tgt.value.id == "det" \
                            and isinstance(tgt.slice, ast.Constant):
                        written.add(tgt.slice.value)
        assert written == {"pc_near_unfiltered", "pc_near_unfiltered_reason"}, written
        assert not re.search(r"final_score|dimension_scores|put_call_ratio\"\]\s*=", src.split('"""', 2)[2])

    def test_requests_go_through_the_https_gate(self):
        src = (ROOT / "pc_near_nasdaq.py").read_text(encoding="utf-8")
        body = src.split("def http_get_json(", 1)[1].split("\ndef ", 1)[0]
        assert body.index("with https_gate():") < body.index("urllib.request.urlopen(")
        assert src.count("urllib.request.urlopen(") == 1, "只许 http_get_json 里那一处、而且在闸门里"
