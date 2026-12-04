"""接货页「此刻浮动」的纳斯达克兜底（v0.45.841）守卫。离线：HTTP 一律注入。每组回答一句「谁会红」：

  · 解析（`TestParse`）：页头「AS OF」时刻、合约按 drillDownURL 认（不靠不带年份的「Jan 15」）、看跌取 p_ 列、
    「--」当缺失不当 0、只认同一个到期日 + 同一个行权价；
  · 不用陈旧 / 判不了的（`TestHonest`）：AS OF 不是此刻那一场 ⇒ stale_vintage 整份不用；读不出时刻 ⇒ 原因码；
    收盘后页头价不当标的现价；股票查不到再按 ETF 查；网络错如实带原因；
  · 服务端（`TestServiceFallback`）：只在 CBOE 报那三种原因时兜底，取到了标 source=nasdaq 并带 CBOE 原因，
    没取到仍返回 CBOE 结果 + fallback 原因（不吞）；CBOE 取到了 / 其他原因不碰纳斯达克；注入了 CBOE 函数而没注入纳斯达克 ⇒ 不出网；
  · 原因码都有人话（`TestLabels`）。
"""
from __future__ import annotations

import json
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import sell_put_wheel as W
from alphabot import nasdaq_options as N
from alphabot import wheel as WH
from alphabot.service import AlphaBotService
from tests.test_alphabot_wheel_live import NOW_ET, PUT, _Clock, _q, _quotes, _st

ET = ZoneInfo("America/New_York")
XOM_PUT = "XOM270115P00140000"
LIVE_NOW = datetime(2026, 12, 1, 11, 0, tzinfo=ET)        # 周二盘中


def _row(strike, ymd="270115", root="xom", p_bid="0.53", p_ask="0.61", **kw):
    return {"expirygroup": "", "expiryDate": "Jan 15", "strike": f"{strike:.2f}", "p_Bid": p_bid, "p_Ask": p_ask,
            "p_Last": "0.58", "p_Openinterest": "4,387", "p_Volume": "25", "c_Bid": "23.70", "c_Ask": "25.00",
            "drillDownURL": f"/market-activity/stocks/{root}/option-chain/call-put-options/{root}---{ymd}c{int(strike * 1000):08d}",
            **kw}


def _payload(rows, as_of="LAST TRADE: $163.315 (AS OF DEC 1, 2026 10:51 AM ET)"):
    head = {"expirygroup": "January 15, 2027", "expiryDate": None, "strike": None, "drillDownURL": None}
    return json.dumps({"data": {"lastTrade": as_of, "table": {"rows": [head, *rows]}}, "status": {"rCode": 200}}).encode()


class _Get:
    def __init__(self, *bodies):
        self.bodies, self.urls = list(bodies), []

    def __call__(self, url):
        self.urls.append(url)
        b = self.bodies.pop(0)
        if isinstance(b, Exception):
            raise b
        return b


class TestParse:
    def test_last_trade(self):
        px, ts = N.parse_last_trade("LAST TRADE: $1,163.31 (AS OF DEC 1, 2026 12:05 PM ET)")
        assert px == 1163.31 and ts == datetime(2026, 12, 1, 12, 5, tzinfo=ET)
        assert N.parse_last_trade("LAST TRADE: $1.00 (AS OF DEC 1, 2026 12:05 AM ET)")[1].hour == 0
        assert N.parse_last_trade("LAST TRADE: $1.00") is None and N.parse_last_trade(None) is None

    def test_picks_put_by_drilldown(self):
        get = _Get(_payload([_row(135.0), _row(140.0), _row(140.0, ymd="261218", p_bid="9", p_ask="9.5")]))
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=get)
        assert r["available"] and r["source"] == "nasdaq"
        assert r["quotes"][XOM_PUT] == {"bid": 0.53, "ask": 0.61, "last": 0.58, "oi": 4387.0, "volume": 25.0}
        assert "fromdate=2027-01-15&todate=2027-01-15" in get.urls[0] and "assetclass=stocks" in get.urls[0]

    def test_dashes_are_missing_not_zero(self):
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(_payload([_row(140.0, p_bid="--")])))
        assert r["quotes"][XOM_PUT]["bid"] is None
        assert W.mark_of(r["quotes"][XOM_PUT]) is None, "缺 bid 必须算不出 mid"

    def test_contract_absent_stays_none(self):
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(_payload([_row(135.0)])))
        assert r["available"] and r["quotes"][XOM_PUT] is None

    def test_one_request_per_expiry(self):
        a, b = "NVDA261211P00160000", "NVDA270115P00160000"
        get = _Get(_payload([_row(160.0, ymd="261211", root="nvda", p_bid="7.7", p_ask="7.8")]),
                   _payload([_row(160.0, root="nvda", p_bid="11.7", p_ask="11.8")]))
        r = N.quote_held("NVDA", [b, a], now_et=LIVE_NOW, http_get=get)
        assert len(get.urls) == 2 and r["quotes"][a]["bid"] == 7.7 and r["quotes"][b]["bid"] == 11.7


class TestHonest:
    def test_stale_as_of_rejects_whole_payload(self):
        old = "LAST TRADE: $160.00 (AS OF NOV 24, 2026 4:00 PM ET)"
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(_payload([_row(140.0)], as_of=old)))
        assert not r["available"] and r["reason"] == "stale_vintage"
        assert r["vintage_date"] == "2026-11-24" and r["expected_date"] == "2026-12-01"
        assert r["quotes"] == {XOM_PUT: None}

    def test_unparsable_as_of(self):
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(_payload([_row(140.0)], as_of="LAST TRADE: n/a")))
        assert not r["available"] and r["reason"] == "nasdaq_as_of_unparsable"

    def test_after_close_quotes_but_no_underlying(self):
        evening = datetime(2026, 12, 1, 19, 0, tzinfo=ET)
        r = N.quote_held("XOM", [XOM_PUT], now_et=evening, http_get=_Get(_payload([_row(140.0)])))
        assert r["available"] and r["session_live"] is False
        assert r["underlying_price"] is None and r["reason"] == "price_unavailable"
        assert r["quotes"][XOM_PUT]["bid"] == 0.53

    def test_date_only_header_after_close_still_gives_quotes(self):
        """v0.45.855：收盘后一阵起页头只剩日期（12-03 16:49 ET 实测）。日期照样核对这一场；时刻记成日期本身、不编；不给现价。"""
        evening = datetime(2026, 12, 1, 18, 0, tzinfo=ET)
        head = "LAST TRADE: $161.36 (AS OF DEC 1, 2026)"
        r = N.quote_held("XOM", [XOM_PUT], now_et=evening, http_get=_Get(_payload([_row(140.0)], as_of=head)))
        assert r["available"] and r["vintage_date"] == "2026-12-01" and r["payload_last_trade_time"] == "2026-12-01"
        assert r["underlying_price"] is None and r["reason"] == "price_unavailable" and r["quotes"][XOM_PUT]["ask"] == 0.61
        old = "LAST TRADE: $161.36 (AS OF NOV 24, 2026)"
        r = N.quote_held("XOM", [XOM_PUT], now_et=evening, http_get=_Get(_payload([_row(140.0)], as_of=old)))
        assert not r["available"] and r["reason"] == "stale_vintage"
        assert N.parse_last_trade_date("LAST TRADE: $1.00 (AS OF FOO 1, 2026)") is None

    def test_date_only_header_during_the_session_gives_no_price(self):
        """盘中若只给日期：报价照给，但现价判不了是不是此刻的 ⇒ 不给（自动买回因此判不了，不会按它平）。"""
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW,
                         http_get=_Get(_payload([_row(140.0)], as_of="LAST TRADE: $161.36 (AS OF DEC 1, 2026)")))
        assert r["available"] and r["session_live"] is True and r["underlying_price"] is None

    def test_live_gives_underlying(self):
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(_payload([_row(140.0)])))
        assert r["underlying_price"] == 163.315 and r["reason"] is None

    def test_stock_not_found_then_etf(self):
        e = urllib.error.HTTPError("u", 400, "bad", {}, None)
        get = _Get(e, _payload([_row(140.0)]))
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=get)
        assert r["available"] and "assetclass=etf" in get.urls[1]

    def test_not_found_anywhere(self):
        e = urllib.error.HTTPError("u", 400, "bad", {}, None)
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(e, e))
        assert not r["available"] and r["reason"] == "nasdaq_symbol_not_found"

    def test_network_error_named(self):
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(urllib.error.HTTPError("u", 403, "x", {}, None)))
        assert r["reason"] == "nasdaq_fetch_error:HTTPError:403"
        r = N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(TimeoutError()))
        assert r["reason"] == "nasdaq_fetch_error:TimeoutError"

    def test_bad_json_and_symbol(self):
        assert N.quote_held("XOM", [XOM_PUT], now_et=LIVE_NOW, http_get=_Get(b"<html>"))["reason"] == "nasdaq_bad_json"
        assert N.quote_held("XOM", ["NVDA270115P00140000"], now_et=LIVE_NOW, http_get=_Get())["reason"] == "nasdaq_bad_symbol"


class _Fn:
    def __init__(self, q):
        self.q, self.calls = q, []

    def __call__(self, t, syms):
        self.calls.append(t)
        return self.q[t]


def _svc(monkeypatch, cboe, nasdaq=None):
    monkeypatch.setattr(W, "load_state", lambda: _st())
    return AlphaBotService(bars_fn=lambda t: {"available": False, "bars": []}, clock=_Clock(), now_fn=lambda: NOW_ET,
                           wheel_quote_fn=cboe, wheel_nasdaq_fn=nasdaq)


class TestServiceFallback:
    @pytest.mark.parametrize("why", sorted(AlphaBotService.WHEEL_NASDAQ_FALLBACK_REASONS))
    def test_used_when_cboe_fails(self, monkeypatch, why):
        q = _quotes()
        q["AAA"] = _q(available=False, reason=why, vintage_date="2026-11-24")
        nq = _Fn({"AAA": {**_q(quotes={PUT: {"bid": 1.0, "ask": 1.2}}, px=101.0), "source": "nasdaq"}})
        s = _svc(monkeypatch, _Fn(q), nq)
        d = s.wheel_live()
        assert nq.calls == ["AAA"], "只对 CBOE 取不到的那只票问纳斯达克"
        a = d["quotes"]["AAA"]
        assert a["available"] and a["source"] == "nasdaq" and a["cboe_reason"] == why and a["cboe_vintage_date"] == "2026-11-24"
        assert d["fetched"]["AAA"]["source"] == "nasdaq"
        assert d["nav"] == pytest.approx(100000.0 + 5400.0 - 110.0 - 260.0), "兜底报价按同一口径进净值"
        assert s.stats["wheel_nasdaq_used"] == 1 and s.stats["wheel_live_failures"] == 0

    def test_both_fail_keeps_cboe_reason_and_names_fallback(self, monkeypatch):
        q = _quotes()
        q["AAA"] = _q(available=False, reason="stale_vintage")
        nq = _Fn({"AAA": {"available": False, "reason": "stale_vintage", "vintage_date": "2026-11-30"}})
        s = _svc(monkeypatch, _Fn(q), nq)
        d = s.wheel_live()
        a = d["quotes"]["AAA"]
        assert not a["available"] and a["reason"] == "stale_vintage"
        assert a["fallback"] == {"source": "nasdaq", "reason": "stale_vintage", "vintage_date": "2026-11-30"}
        assert d["nav"] is None and s.stats["wheel_nasdaq_failed"] == 1 and s.stats["wheel_live_failures"] == 1

    def test_raising_fallback_is_named(self, monkeypatch):
        q = _quotes()
        q["AAA"] = _q(available=False, reason="stale_vintage")

        def boom(t, syms):
            raise RuntimeError("x")
        d = _svc(monkeypatch, _Fn(q), boom).wheel_live()
        assert d["quotes"]["AAA"]["fallback"]["reason"] == "exception:RuntimeError"

    def test_not_used_when_cboe_ok_or_other_reason(self, monkeypatch):
        nq = _Fn({})
        _svc(monkeypatch, _Fn(_quotes()), nq).wheel_live()
        q = _quotes()
        q["AAA"] = _q(available=False, reason="snapshot_mode")
        _svc(monkeypatch, _Fn(q), nq).wheel_live()
        assert nq.calls == []

    def test_injected_cboe_without_nasdaq_never_goes_online(self, monkeypatch):
        monkeypatch.setattr(N, "quote_held", lambda *a, **k: pytest.fail("注入了 CBOE 函数却去问了真纳斯达克"))
        q = _quotes()
        q["AAA"] = _q(available=False, reason="stale_vintage")
        d = _svc(monkeypatch, _Fn(q)).wheel_live()
        assert d["quotes"]["AAA"]["reason"] == "stale_vintage" and d["quotes"]["AAA"]["fallback"] is None


class TestLabels:
    def test_every_nasdaq_reason_has_words(self):
        import re
        src = open(N.__file__, encoding="utf-8").read()
        codes = set(re.findall(r'"(nasdaq_[a-z_]+)', src)) - {"nasdaq_last_trade"}   # 那个是现价来源标签，不是原因码
        assert codes and codes <= set(WH.QUOTE_REASON_ZH), codes - set(WH.QUOTE_REASON_ZH)
        assert {"stale_vintage", "vintage_unverifiable", "price_unavailable"} <= set(WH.QUOTE_REASON_ZH)

    def test_page_stamp_text_handles_date_only_header(self):
        """v0.45.855：页头只剩日期时不许截出一个空的时刻。node 真跑；node 缺失 ⇒ 红（不 skip）。"""
        import shutil
        import subprocess
        from tests.test_alphabot_wheel import STATIC
        node = shutil.which("node")
        assert node, "需要 node 来真跑接货页此刻浮动的文案"
        page = STATIC / "pages" / "wheel_live.js"
        assert "export function nasdaqStampText" in page.read_text(encoding="utf-8")
        (STATIC / "lib.js").read_text(encoding="utf-8")                # 选测登记表看不到 node 里的读
        script = (f"const {{ nasdaqStampText: f }} = await import({json.dumps(page.as_uri())});\n"
                  "console.log(JSON.stringify([f('2026-12-03T15:18:00'), f('2026-12-03'), f(null)]));\n")
        r = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr[:600]
        timed, dated, none = json.loads(r.stdout.strip().splitlines()[-1])
        assert timed == "，页头时刻 15:18（合约报价不带时刻）"
        assert dated == "，页头只有日期 2026-12-03（没有时刻；合约报价不带时刻）" and none == ""

    def test_page_names_the_source(self):
        from tests.test_alphabot_wheel import STATIC
        js = (STATIC / "pages" / "wheel_live.js").read_text(encoding="utf-8")
        assert 'f.source === "nasdaq"' in js and "q.fallback" in js and "纳斯达克" in js
