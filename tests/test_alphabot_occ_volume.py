"""「账户」子页（v0.45.867）：OCC 按账户类型的每日期权成交量。

样本取自 2026-12-11 NVDA 的真实返回（`reportFormat=volume&reportView=raw`，原样保留 `\\r\\r\\n` 行尾与首行缩进），只截了三个交易所。
完整返回 20 个交易所合计：客户 4,628,980 / 自营 233,472 / 做市商 5,312,256（与 `reportFormat=percent` 逐交易所逐位对上）。

守的是用户 12-13 定「按 OCC 教程做」时附带的限制：只在打开页面时取、一次有上限、请求间留间隔、出错即停不重试且冷却期内
「刷新」也不破、已完成的交易日只存三列合计不再重取、User-Agent 如实不带个人信息、只有 service 引用本模块。
"""
from __future__ import annotations

import ast
import json
import re
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from alphabot import occ_volume as OV
from alphabot import synthetic as syn
from alphabot.service import AlphaBotService

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")

REAL_1211 = ("        H12112026      12112026\r\r\n"
             "NVDA  NVDA  A000251505000037836000280717\r\r\n"
             "NVDA  NVDA  B000254669000018635000416644\r\r\n"
             "NVDA  NVDA  C000621299000021154000638267\r\r\n")


def report(sym: str, d: date, rows) -> str:
    out = f"        H{d:%m%d%Y}      {d:%m%d%Y}\r\r\n"
    for exch, c, f, m in rows:
        out += f"{sym}  {sym}  {exch}{c:09d}{f:09d}{m:09d}\r\r\n"
    return out


# ─────────────────────────────────────────── 解析
class TestParse:
    def test_real_sample(self):
        r, why, _ = OV.parse_report(REAL_1211, "NVDA", date(2026, 12, 11))
        assert why is None
        assert r == {"date": "2026-12-11", "customer": 251505 + 254669 + 621299, "firm": 37836 + 18635 + 21154,
                     "market_maker": 280717 + 416644 + 638267, "n_exchanges": 3}

    def test_not_published_gives_latest_date(self):
        r, why, detail = OV.parse_report("Report date cannot be greater than 12/11/2026\r\n", "NVDA", date(2026, 12, 12))
        assert r is None and why == "not_published" and detail == "2026-12-11"

    def test_empty_body(self):
        assert OV.parse_report("", "ZZZZQ", date(2026, 12, 11))[1] == "empty"
        assert OV.parse_report("  \r\n", "ZZZZQ", date(2026, 12, 11))[1] == "empty"

    def test_header_only_is_empty(self):
        assert OV.parse_report("        H12112026      12112026\r\r\n", "NVDA", date(2026, 12, 11))[1] == "empty"

    def test_date_mismatch_rejects_whole(self):
        r, why, detail = OV.parse_report(REAL_1211, "NVDA", date(2026, 12, 10))
        assert r is None and why == "date_mismatch" and detail == "2026-12-11"

    def test_symbol_mismatch_rejects_whole(self):
        assert OV.parse_report(REAL_1211, "AAPL", date(2026, 12, 11))[1] == "symbol_mismatch"

    def test_one_bad_line_rejects_whole(self):
        bad = REAL_1211 + "NVDA  NVDA  D00016046800000130800017217\r\r\n"      # 少一位
        r, why, _ = OV.parse_report(bad, "NVDA", date(2026, 12, 11))
        assert r is None and why == "unparseable"

    def test_duplicate_exchange_rejects_whole(self):
        dup = REAL_1211 + "NVDA  NVDA  A000000001000000001000000001\r\r\n"
        assert OV.parse_report(dup, "NVDA", date(2026, 12, 11))[1] == "unparseable"

    def test_param_error_message(self):
        assert OV.parse_report("Report format is invalid. \r\n", "NVDA", date(2026, 12, 11))[1] == "occ_message"


class TestUrlAndSymbol:
    def test_url_follows_occ_example(self):
        u = OV.build_url("NVDA", date(2026, 12, 11))
        assert u == ("https://marketdata.theocc.com/onn-volume-search?productKind=options&underlying=nvda&options=nvda"
                     "&reportType=D&reportDate=20261211&reportFormat=volume&reportView=raw")

    @pytest.mark.parametrize("raw,want", [("nvda", "NVDA"), (" AAPL ", "AAPL"), ("BRK.B", None), ("_SPX", None), ("", None),
                                          ("TOOLONGX", None), ("A1", None)])
    def test_norm_symbol(self, raw, want):
        assert OV.norm_symbol(raw) == want

    def test_user_agent_is_honest_and_personal_free(self):
        ua = OV.USER_AGENT
        assert "AlphaHive" in ua and "Mozilla" not in ua
        assert not re.search(r"@|gmail|igg|wangmingjie", ua, re.I)


class TestFetch:
    def test_http_error_is_reported_not_raised(self):
        def boom(url, headers, timeout):
            raise urllib.error.HTTPError(url, 429, "x", {}, None)
        text, meta = OV.fetch_day("NVDA", date(2026, 12, 11), boom)
        assert text is None and meta == {"reason": "http_error", "detail": "http_429"}

    def test_network_error_is_reported_not_raised(self):
        def boom(url, headers, timeout):
            raise TimeoutError()
        assert OV.fetch_day("NVDA", date(2026, 12, 11), boom)[1]["reason"] == "fetch_error"

    def test_sends_user_agent(self):
        seen = {}

        def http(url, headers, timeout):
            seen.update(headers)
            return 200, REAL_1211
        OV.fetch_day("NVDA", date(2026, 12, 11), http)
        assert seen == {"User-Agent": OV.USER_AGENT}


class TestDerive:
    def test_share_and_multiple(self):
        days = [{"date": f"2026-11-{10 + i:02d}", "customer": 900, "firm": 100, "market_maker": 1000} for i in range(5)]
        days.append({"date": "2026-11-20", "customer": 600, "firm": 400, "market_maker": 1000})
        rows = OV.derive(days)
        assert rows[0]["firm_share_pct"] == 10.0 and rows[0]["firm_vs_median"] is None     # 前序不足 5 天
        assert rows[-1]["firm_share_pct"] == 40.0 and rows[-1]["firm_vs_median"] == 4.0
        assert rows[-1]["total"] == 2000 and rows[-1]["median_basis_days"] == 5

    def test_zero_side_is_none_not_zero(self):
        rows = OV.derive([{"date": "2026-11-10", "customer": 0, "firm": 0, "market_maker": 5}])
        assert rows[0]["firm_share_pct"] is None


# ─────────────────────────────────────────── 服务层
class Harness:
    """2026-12-12（周六）美东 10:00：最近的交易日是 12-11（周五）；OCC 只公布到 12-11。"""

    def __init__(self, tmp_path, now=datetime(2026, 12, 12, 10, 0, tzinfo=ET), latest=date(2026, 12, 11)):
        self.dir = tmp_path / "state"
        self.t = 1000.0
        self.now = now
        self.latest = latest
        self.calls: list = []
        self.sleeps: list = []
        self.fail_on: set = set()
        self.empty_syms: set = set()

    def http(self, url, headers, timeout):
        q = dict(kv.split("=") for kv in url.split("?", 1)[1].split("&"))
        d = datetime.strptime(q["reportDate"], "%Y%m%d").date()
        sym = q["underlying"].upper()
        self.calls.append((sym, d))
        if d in self.fail_on:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
        if d > self.latest:
            return 200, f"Report date cannot be greater than {self.latest:%m/%d/%Y}\r\n"
        if sym in self.empty_syms:
            return 200, ""
        firm = 400 if d == self.latest else 100
        return 200, report(sym, d, [("A", 900, firm, 1000)])

    def svc(self, **kw):
        return AlphaBotService(bars_fn=lambda t: {"available": True, "source": "demo", "bars": syn.demo_bars(t, "2026-09-01")},
                               state_dir=self.dir, clock=lambda: self.t, now_fn=lambda: self.now,
                               **({"occ_http_fn": self.http, "occ_sleep_fn": self.sleeps.append,
                                   "compare_root": self.home} | kw))

    @property
    def home(self):
        """每日扫描记录的目录（v0.45.869 判当天到期先查它）——一律临时目录，不读真实数据根。"""
        p = self.dir.parent / "home"
        p.mkdir(parents=True, exist_ok=True)
        return p


class TestService:
    def test_first_open_backfills_window(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        r = hz.svc().occ_volume("nvda")
        n = OV.RULES["days"]
        assert r["available"] and r["symbol"] == "NVDA" and len(r["rows"]) == n
        assert r["rows"][-1]["date"] == "2026-12-11" and r["rows"][-1]["firm_share_pct"] == pytest.approx(400 / 1300 * 100, abs=0.01)
        assert r["rows"][-1]["firm_vs_median"] == 4.0
        assert r["requests"] == n == len(hz.calls)
        assert hz.calls[0][1] == date(2026, 12, 11)                    # 新的先问
        assert len(hz.sleeps) == n - 1 and all(s == OV.RULES["request_gap_sec"] for s in hz.sleeps)
        assert r["stopped"] is None and r["pending"] == [] and r["missing"] == []

    def test_window_only_trading_days(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        r = hz.svc().occ_volume("NVDA")
        ds = [row["date"] for row in r["rows"]]
        assert "2026-11-26" not in ds                                   # 感恩节休市
        assert all(datetime.fromisoformat(x).weekday() < 5 for x in ds)

    def test_finished_days_never_refetched(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        hz.svc().occ_volume("NVDA")
        hz.calls.clear()
        r = hz.svc().occ_volume("NVDA")                                  # 新进程：从状态目录读回
        assert hz.calls == [] and r["requests"] == 0 and len(r["rows"]) == OV.RULES["days"]

    def test_store_holds_only_totals(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        hz.svc().occ_volume("NVDA")
        d = json.loads((hz.dir / "occ_volume" / "NVDA.json").read_text(encoding="utf-8"))
        assert set(d) == {"symbol", "days", "empty"}
        assert set(next(iter(d["days"].values()))) == {"customer", "firm", "market_maker", "n_exchanges"}
        assert "H1211" not in json.dumps(d)                              # 原始正文不落盘

    def test_budget_caps_requests(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 5)
        hz = Harness(tmp_path)
        r = hz.svc().occ_volume("NVDA")
        assert r["requests"] == 5 and len(hz.calls) == 5 and r["stopped"]["reason"] == "budget"
        assert len(r["missing"]) == OV.RULES["days"] - 5

    def test_unpublished_day_is_pending_and_not_reasked(self, tmp_path):
        hz = Harness(tmp_path, now=datetime(2026, 12, 14, 11, 0, tzinfo=ET))   # 周一盘中：12-14 还没公布
        svc = hz.svc()
        r = svc.occ_volume("NVDA")
        assert r["pending"] == ["2026-12-14"] and r["latest_published"] == "2026-12-11"
        assert r["rows"][-1]["date"] == "2026-12-11"
        hz.calls.clear()
        r2 = svc.occ_volume("AAPL")                                       # 最新公布日各票共用：别的票不再问 12-14
        assert (("AAPL", date(2026, 12, 14))) not in hz.calls and r2["pending"] == ["2026-12-14"]

    def test_pending_rechecked_after_ttl(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path, now=datetime(2026, 12, 14, 11, 0, tzinfo=ET))
        svc = hz.svc()
        svc.occ_volume("NVDA")
        hz.calls.clear()
        hz.t += OV.RULES["pending_ttl_sec"] + 1
        hz.latest = date(2026, 12, 14)
        r = svc.occ_volume("NVDA")
        assert hz.calls == [("NVDA", date(2026, 12, 14))] and r["rows"][-1]["date"] == "2026-12-14" and r["pending"] == []

    def test_http_error_stops_pass_and_cools_down(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        hz.fail_on = {date(2026, 12, 9)}
        svc = hz.svc()
        r = svc.occ_volume("NVDA")
        assert hz.calls[-1] == ("NVDA", date(2026, 12, 9)) and len(hz.calls) == 3    # 11、10、9：9 出错即停，不重试
        assert r["stopped"]["reason"] == "http_error" and r["stopped"]["detail"] == "http_403"
        assert [x["date"] for x in r["rows"]] == ["2026-12-10", "2026-12-11"]          # 已取到的照样显示
        hz.calls.clear()
        hz.fail_on = set()
        r2 = svc.occ_volume("NVDA", refresh=True)                       # 「刷新」不破冷却
        assert hz.calls == [] and r2["stopped"]["reason"] == "http_error" and r2["stopped"]["retry_after_sec"] > 0
        hz.t += OV.RULES["fail_ttl_sec"] + 1
        r3 = svc.occ_volume("NVDA")
        assert r3["stopped"] is None and len(r3["rows"]) == OV.RULES["days"]

    def test_unknown_symbol_stops_after_one_request(self, tmp_path):
        hz = Harness(tmp_path)
        hz.empty_syms = {"ZZZZQ"}
        r = hz.svc().occ_volume("ZZZZQ")
        assert len(hz.calls) == 1 and not r["available"] and r["stopped"]["reason"] == "empty"

    def test_bad_format_rejected_and_stops(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc(occ_http_fn=lambda url, h, t: (200, "<html>maintenance</html>\n<p>x</p>"))
        r = svc.occ_volume("NVDA")
        assert not r["available"] and r["stopped"]["reason"] == "unparseable"
        assert not (hz.dir / "occ_volume" / "NVDA.json").exists()

    def test_index_demo_and_no_fetcher(self, tmp_path):
        hz = Harness(tmp_path)
        assert hz.svc().occ_volume("SPX")["reason"] == "index"
        assert hz.svc().occ_volume("BRK.B")["reason"] == "bad_symbol"
        assert AlphaBotService(demo=True, state_dir=tmp_path / "d").occ_volume("NVDA")["reason"] == "demo"
        bare = AlphaBotService(bars_fn=lambda t: {"available": False, "bars": []}, state_dir=tmp_path / "x")
        assert bare.occ_volume("NVDA")["reason"] == "no_fetcher"              # 注入了日线而没给取数函数 ⇒ 不出网

    def test_unreadable_store_is_reported_and_refetched(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        p = hz.dir / "occ_volume" / "NVDA.json"
        p.parent.mkdir(parents=True)
        p.write_text("{坏", encoding="utf-8")
        r = hz.svc().occ_volume("NVDA")
        assert r["notes"] and "读不了" in r["notes"][0] and len(r["rows"]) == OV.RULES["days"]

    def test_rules_in_method(self, tmp_path):
        m = Harness(tmp_path).svc().meta_texts()
        assert m["occ_volume"]["days"] == OV.RULES["days"] and m["occ_volume"]["doc_url"] == OV.DOC_URL


# ─────────────────────────────────────────── 只在打开页面时取：只有 service 引用本模块
class TestSameDayExpiry:
    L = {"2026-12-07": ["2026-12-07", "2026-12-09", "2026-12-11", "2026-12-14"],
         "2026-12-09": ["2026-12-09", "2026-12-11", "2026-12-14"]}

    def test_uses_latest_archive_before_the_day(self):
        assert OV.same_day_expiry("2026-12-09", self.L) == (True, "2026-12-07")
        assert OV.same_day_expiry("2026-12-10", self.L) == (False, "2026-12-09")
        assert OV.same_day_expiry("2026-12-11", self.L) == (True, "2026-12-09")

    def test_same_day_archive_only_as_fallback(self):
        assert OV.same_day_expiry("2026-12-07", self.L) == (True, "2026-12-07")

    def test_unknown_not_guessed(self):
        assert OV.same_day_expiry("2026-12-04", self.L) == (None, None)            # 没有存档 ⇒ 不按星期猜
        assert OV.same_day_expiry("2026-12-15", {"2026-12-09": ["2026-12-09", "2026-12-11"]}) == (None, "2026-12-09")  # 存档列不到那么远
        far = {"2026-11-20": ["2026-11-20", "2027-01-15"]}
        assert OV.same_day_expiry("2026-12-10", far)[0] is None                    # 超出 lookback
        assert OV.same_day_expiry("2026-12-10", {"2026-12-09": None}) == (None, None)  # 读坏的存档不算

    def test_derive_type_median_uses_prior_same_kind_only(self):
        days = [{"date": f"2026-12-{d:02d}", "customer": 900, "firm": f, "market_maker": 1000}
                for d, f in [(1, 100), (2, 10), (3, 100), (4, 10), (7, 10), (8, 100), (9, 10), (10, 100)]]
        exp = {"2026-12-01": False, "2026-12-02": True, "2026-12-03": False, "2026-12-04": True,
               "2026-12-07": True, "2026-12-08": False, "2026-12-09": True}       # 12-10 判不了
        rows = {r["date"]: r for r in OV.derive(days, exp)}
        assert rows["2026-12-07"]["type_median_share_pct"] is None              # 同类前序只有 2 天
        assert rows["2026-12-08"]["type_basis_days"] == 0 and rows["2026-12-08"]["type_median_share_pct"] is None   # 同类前序 2 天不够
        assert rows["2026-12-09"]["type_basis_days"] == 3 and rows["2026-12-09"]["type_median_share_pct"] == 1.1
        assert rows["2026-12-10"]["same_day_expiry"] is None and rows["2026-12-10"]["type_median_share_pct"] is None
        sm = OV.summary(list(rows.values()))["by_expiry"]
        assert sm["expiry"]["n"] == 4 and sm["no_expiry"]["n"] == 3 and sm["unknown"] == 1
        assert sm["no_expiry"]["median_firm_share_pct"] == 10.0

    def test_no_flags_keeps_old_shape(self):
        rows = OV.derive([{"date": "2026-12-01", "customer": 9, "firm": 1, "market_maker": 10}])
        assert rows[0]["same_day_expiry"] is None and OV.summary(rows)["by_expiry"]["unknown"] == 1


class TestServiceExpiry:
    @staticmethod
    def _archive(root, day, exps, raw=None):
        import gzip
        import json as _j
        p = root / "intraday" / day / "NVDA.chain.json.gz"
        p.parent.mkdir(parents=True, exist_ok=True)
        body = raw if raw is not None else _j.dumps({"contracts": [{"expiry": e, "cp": "C"} for e in exps]}).encode()
        with gzip.open(p, "wb") as f:
            f.write(body)

    def test_flags_from_archives(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        self._archive(hz.dir, "2026-12-07", ["2026-12-07", "2026-12-09", "2026-12-11", "2026-12-14"])
        self._archive(hz.dir, "2026-12-09", ["2026-12-09", "2026-12-11", "2026-12-14"])
        r = hz.svc().occ_volume("NVDA")
        by = {x["date"]: x["same_day_expiry"] for x in r["rows"]}
        assert by["2026-12-08"] is False and by["2026-12-09"] is True and by["2026-12-10"] is False and by["2026-12-11"] is True
        assert by["2026-12-04"] is None and by["2026-11-13"] is None                # 存档之前：判不了
        assert r["expiry_info"]["first_archive"] == "2026-12-07" and r["summary"]["by_expiry"]["unknown"] > 0

    def test_corrupt_archive_reported(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        self._archive(hz.dir, "2026-12-09", [], raw=b"not json")
        r = hz.svc().occ_volume("NVDA")
        assert any("2026-12-09" in n and "读不了" in n for n in r["notes"])
        assert all(x["same_day_expiry"] is None for x in r["rows"])

    def test_no_network_for_expiry(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        self._archive(hz.dir, "2026-12-09", ["2026-12-09", "2026-12-11"])
        svc = hz.svc()
        svc.occ_volume("NVDA")
        n = len(hz.calls)
        svc.occ_volume("NVDA")
        assert len(hz.calls) == n                                                   # 判到期只读本机存档


class TestScanExpiry:
    """v0.45.869：先查每日扫描记录（OracleBee full_chain_oi 的到期日），判不了再查期权链存档。"""

    @staticmethod
    def _scan(home, day, per, raw=None):
        import json as _j
        body = raw if raw is not None else _j.dumps({
            t: {"agent_details": {"OracleBeeEcho": {"details": {"full_chain_oi": {
                "call_exp_oi": {"100.0": {e: 10 for e in exps}}, "put_exp_oi": {"90.0": {exps[-1]: 5}}}}}}}
            for t, exps in per.items()})
        (home / f".swarm_results_{day}.json").write_text(body, encoding="utf-8")

    def test_flags_from_scans(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        self._scan(hz.home, "2026-12-07", {"NVDA": ["2026-12-07", "2026-12-09", "2026-12-11", "2026-12-14"]})
        self._scan(hz.home, "2026-12-09", {"NVDA": ["2026-12-09", "2026-12-11", "2026-12-14"]})
        r = hz.svc().occ_volume("NVDA")
        by = {x["date"]: x["same_day_expiry"] for x in r["rows"]}
        assert by["2026-12-08"] is False and by["2026-12-09"] is True and by["2026-12-10"] is False and by["2026-12-11"] is True
        assert by["2026-12-04"] is None
        ei = r["expiry_info"]
        assert ei["first_scan"] == "2026-12-07" and ei["source"]["2026-12-10"] == "scan" and ei["basis"]["2026-12-10"] == "2026-12-09"
        assert ei["source"]["2026-12-04"] is None and ei["basis"]["2026-12-04"] is None

    def test_scan_wins_archive_fills_gap(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        # 扫描记录说 12-10 没到期；存档（故意写反）说到期 ⇒ 以扫描记录为准
        self._scan(hz.home, "2026-12-09", {"NVDA": ["2026-12-09", "2026-12-11", "2026-12-14"]})
        TestServiceExpiry._archive(hz.dir, "2026-12-09", ["2026-12-10", "2026-12-11"])
        # 12-02：扫描没有，存档有 ⇒ 用存档
        TestServiceExpiry._archive(hz.dir, "2026-12-01", ["2026-12-02", "2026-12-05"])
        r = hz.svc().occ_volume("NVDA")
        by = {x["date"]: x["same_day_expiry"] for x in r["rows"]}
        ei = r["expiry_info"]
        assert by["2026-12-10"] is False and ei["source"]["2026-12-10"] == "scan"
        assert by["2026-12-02"] is True and ei["source"]["2026-12-02"] == "archive"

    def test_ticker_not_in_scan(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        self._scan(hz.home, "2026-12-09", {"TSLA": ["2026-12-09", "2026-12-11"]})
        r = hz.svc().occ_volume("NVDA")
        assert all(x["same_day_expiry"] is None for x in r["rows"])
        assert r["expiry_info"]["first_scan"] is None and not any("读不了" in n for n in r["notes"])

    def test_alias_brk(self, tmp_path):
        hz = Harness(tmp_path)
        self._scan(hz.home, "2026-12-09", {"BRK-B": ["2026-12-11"]})
        assert hz.svc()._occ_scan_listing("BRK.B", "2026-12-09") == (["2026-12-11"], None)

    def test_corrupt_scan_reported_and_parsed_once(self, tmp_path, monkeypatch):
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)
        self._scan(hz.home, "2026-12-08", {}, raw="{broken")
        self._scan(hz.home, "2026-12-09", {"NVDA": ["2026-12-09", "2026-12-11", "2026-12-14"]})
        svc = hz.svc()
        r = svc.occ_volume("NVDA")
        assert any("2026-12-08" in n and "扫描记录读不了" in n for n in r["notes"])
        assert {x["date"]: x["same_day_expiry"] for x in r["rows"]}["2026-12-10"] is False
        reads = []
        orig = Path.read_text
        monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (reads.append(self.name), orig(self, *a, **k))[1])
        svc.occ_volume("NVDA")
        assert ".swarm_results_2026-12-09.json" not in reads                       # 未改过的扫描记录不重读


class TestExpiryTier:
    """v0.45.870：有到期的日子再分主到期（同一周里这份记录 OI 最大那批）/ 次到期。"""

    def test_major_minor(self):
        # 周五（12-04）的前一份记录：周一 12-07、周三 12-09、周五 12-11
        oi = {"2026-12-07": 60.0, "2026-12-09": 100.0, "2026-12-11": 300.0, "2026-12-18": 900.0}
        assert OV.expiry_tier("2026-12-07", oi) == "minor"
        assert OV.expiry_tier("2026-12-09", oi) == "minor"
        assert OV.expiry_tier("2026-12-11", oi) == "major"          # 下一周的月度那批更大，但不在同一周

    def test_friday_major_because_basis_is_day_before(self):
        # 钉住隐含前提：周五的依据是周四的记录，本周周一 / 三已到期、不在表里 ⇒ 周五只剩它 = 主
        thu = {"2026-12-11": 50.0, "2026-12-14": 80.0}
        assert OV.expiry_tier("2026-12-11", thu) == "major"

    def test_thursday_week_not_weekday_guess(self):
        # 12-25 休市：那周周四 12-24 收尾。前一天的记录里本周只剩 12-24 ⇒ 主（不按「周五才是主」猜）
        assert OV.expiry_tier("2026-12-24", {"2026-12-24": 40.0, "2026-12-28": 10.0, "2026-12-31": 90.0}) == "major"
        # 若同周还挂着更大的一批（例如周一的记录看本周三 / 四），周三就是次
        assert OV.expiry_tier("2026-12-23", {"2026-12-23": 30.0, "2026-12-24": 40.0}) == "minor"

    def test_tie_and_unknown(self):
        assert OV.expiry_tier("2026-12-09", {"2026-12-09": 5.0, "2026-12-11": 5.0}) == "major"
        assert OV.expiry_tier("2026-12-09", {"2026-12-09": None, "2026-12-11": 5.0}) is None   # OI 读不出不猜
        assert OV.expiry_tier("2026-12-09", {"2026-12-09": 5.0, "2026-12-11": None}) is None
        assert OV.expiry_tier("2026-12-10", {"2026-12-09": 5.0}) is None
        assert OV.expiry_tier("2026-12-09", None) is None

    def test_derive_three_classes(self):
        days, expiry, tiers = [], {}, {}
        # 主到期占比 4%，次到期 1%，没到期 2%，各 4 天；另一天有到期但主次不明
        plan = [("major", 40), ("minor", 10), ("none", 20)] * 4 + [("expiry", 99)]
        for i, (k, firm) in enumerate(plan):
            d = (date(2026, 9, 1) + timedelta(days=i)).isoformat()
            days.append({"date": d, "customer": 1000 - firm, "firm": firm, "market_maker": 1000})
            expiry[d] = k != "none"
            if k in ("major", "minor"):
                tiers[d] = k
        rows = OV.derive(days, expiry, tiers)
        last_major = [r for r in rows if r["type_key"] == "major"][-1]
        assert last_major["type_basis_days"] == 3 and last_major["type_median_share_pct"] == 4.0    # 只和主到期比
        last_minor = [r for r in rows if r["type_key"] == "minor"][-1]
        assert last_minor["type_median_share_pct"] == 1.0
        odd = rows[-1]
        assert odd["type_key"] == "expiry" and odd["expiry_tier"] is None and odd["type_median_share_pct"] is None
        sm = OV.summary(rows)["by_expiry"]
        assert sm["major"] == {"n": 4, "median_firm_share_pct": 4.0} and sm["minor"]["median_firm_share_pct"] == 1.0
        assert sm["tier_unknown"] == 1 and sm["expiry"]["n"] == 9 and sm["no_expiry"]["n"] == 4      # 原有键不变

    def test_service_tier_uses_same_record(self, tmp_path, monkeypatch):
        import json as _j
        monkeypatch.setitem(OV.RULES, "max_requests_per_call", 50)
        hz = Harness(tmp_path)

        def scan(day, oi):
            body = {"NVDA": {"agent_details": {"OracleBeeEcho": {"details": {"full_chain_oi": {
                "call_exp_oi": {"100.0": oi}, "put_exp_oi": {"90.0": {e: 1 for e in oi}}}}}}}}
            (hz.home / f".swarm_results_{day}.json").write_text(_j.dumps(body), encoding="utf-8")
        scan("2026-12-04", {"2026-12-07": 50, "2026-12-09": 80, "2026-12-11": 400})
        scan("2026-12-08", {"2026-12-09": 80, "2026-12-11": 400})
        scan("2026-12-10", {"2026-12-11": 400, "2026-12-14": 60})
        # 存档故意写反：存档里 12-09 那批最大 ⇒ 若误用存档的 OI，12-09 会被判成主
        TestServiceExpiry._archive(hz.dir, "2026-12-08", ["2026-12-09"])
        r = hz.svc().occ_volume("NVDA")
        by = {x["date"]: x for x in r["rows"]}
        assert by["2026-12-07"]["expiry_tier"] == "minor" and by["2026-12-09"]["expiry_tier"] == "minor"
        assert by["2026-12-11"]["expiry_tier"] == "major" and by["2026-12-10"]["expiry_tier"] is None
        assert r["expiry_info"]["tier"]["2026-12-11"] == "major"

    def test_archive_oi_sum_and_none(self, tmp_path):
        import gzip
        import json as _j
        hz = Harness(tmp_path)
        p = hz.dir / "intraday" / "2026-12-08" / "NVDA.chain.json.gz"
        p.parent.mkdir(parents=True, exist_ok=True)
        cs = [{"expiry": "2026-12-09", "oi": 3.0}, {"expiry": "2026-12-09", "oi": 4}, {"expiry": "2026-12-11", "oi": None}]
        with gzip.open(p, "wb") as f:
            f.write(_j.dumps({"contracts": cs}).encode())
        oi, note = hz.svc()._occ_archive_oi("NVDA", "2026-12-08")
        assert note is None and oi == {"2026-12-09": 7.0, "2026-12-11": None}


class TestAnalysisNotes:
    def test_analysis_reaches_page_and_help(self):
        assert len(OV.ANALYSIS) >= 5 and OV.public_rules()["analysis"] == list(OV.ANALYSIS)
        js = (ROOT / "alphabot" / "static" / "pages" / "occ.js").read_text(encoding="utf-8")
        hp = (ROOT / "alphabot" / "static" / "pages" / "help.js").read_text(encoding="utf-8")
        assert "R.analysis" in js and "o.analysis" in hp

    def test_no_direction_claims(self):
        text = "".join(OV.ANALYSIS + OV.CAVEATS)
        for bad in ("聪明钱在买", "聪明钱在卖", "看涨信号", "看跌信号", "机构在买", "机构在卖"):
            assert bad not in text


class TestPaging:
    def test_default_batches_add_up_to_window(self):
        assert OV.RULES["max_requests_per_call"] * OV.RULES["page_auto_rounds"] >= OV.RULES["days"]

    def test_rounds_backfill_without_refetch(self, tmp_path):
        hz = Harness(tmp_path)
        svc = hz.svc()
        got = []
        for _ in range(OV.RULES["page_auto_rounds"]):
            r = svc.occ_volume("NVDA")
            got.append(r["requests"])
            if r["stopped"] is None:
                break
        assert sum(got) == OV.RULES["days"] == len(set(hz.calls)) and len(r["rows"]) == OV.RULES["days"]
        assert all(n <= OV.RULES["max_requests_per_call"] for n in got)

    def test_page_only_continues_on_budget(self):
        js = (ROOT / "alphabot" / "static" / "pages" / "occ.js").read_text(encoding="utf-8")
        assert 'r.stopped?.reason === "budget"' in js and "page_auto_rounds" in js
        assert "setTimeout" not in js and "setInterval" not in js       # 不定时续刷


class TestOnlyOnOpen:
    def test_only_service_imports_occ_volume(self):
        users = []
        for p in sorted((ROOT / "alphabot").rglob("*.py")):
            if p.name == "occ_volume.py":
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for n in ast.walk(tree):
                if isinstance(n, ast.ImportFrom) and any(a.name == "occ_volume" for a in n.names):
                    users.append(p.name)
                if isinstance(n, ast.Import) and any(a.name.endswith("occ_volume") for a in n.names):
                    users.append(p.name)
        assert users == ["service.py"]

    def test_poller_and_autostart_never_call_it(self):
        src = (ROOT / "alphabot" / "service.py").read_text(encoding="utf-8")
        poller = src[src.index("class IntradayPoller"):] if "class IntradayPoller" in src else ""
        assert "occ_volume" not in poller
        for name in ("autostart.py", "alert_watch.py", "__main__.py", "launcher.py"):
            assert "occ" not in (ROOT / "alphabot" / name).read_text(encoding="utf-8").lower()
