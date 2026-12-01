"""Alpha Bot 关键位到价提醒（v0.45.836）的守卫。全部离线：报价、通知、时段、时钟都注入；状态写 tmp 目录。

每组回答一句「谁会红」：
  · 方向在设的时候定、判不了现价不收、正好碰到也算（`TestRules`）；
  · 只认这一场的新鲜报价：9:30 那一轮拿到的昨天收盘、开盘前的成交、15 分钟没更新的都不判，且照实列出（`TestFreshness`）；
  · 存盘只经 ledger_io：坏文档不当成空（当成空 = 把提醒全悄悄撤了）、生效条数上限（`TestStore`）；
  · 两个 Alpha Bot 同一个状态目录只弹一次（`TestTwoProcesses`）；
  · 没在检查要看得见：不在时段 / 没生效的提醒不发请求，限流暂停、取不到报价、弹通知失败都写进状态（`TestChecker`）；
  · 测试里绝不弹真通知；AppleScript 字符串转义（`TestNotifier`）；
  · 服务 / 接口 / 页面接线与纯度（`TestService`、`TestWiring`）。
"""
from __future__ import annotations

import ast
import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import ledger_io
from alphabot import alert_watch as AW
from alphabot import price_alerts as PA

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
DAY = "2026-12-01"


def _ts(hhmm: str, day: str = DAY) -> float:
    return datetime.fromisoformat(f"{day}T{hhmm}:00").replace(tzinfo=ET).timestamp()


def _sess(live=True, day=DAY, now="10:00"):
    return {"live": live, "date_et": day, "open": "09:30", "close": "16:00", "now_et": f"{day}T{now}:00-05:00"}


def _alert(aid="a1", ticker="NVDA", level=180.0, price=175.0, source="manual", session_day=DAY):
    return PA.make_alert(alert_id=aid, ticker=ticker, level=level, price=price, source=source, note="",
                         now_iso=f"{DAY}T09:40:00-05:00", price_source="yahoo_quote", session_day=session_day)


class TestRules:
    def test_direction_from_price_at_creation(self):
        assert _alert(level=180, price=175)["direction"] == "above"
        assert _alert(level=170, price=175)["direction"] == "below"

    @pytest.mark.parametrize("kw,code", [
        ({"price": None}, "no_price"), ({"price": float("nan")}, "no_price"),
        ({"level": 175, "price": 175}, "level_at_price"), ({"level": -1}, "bad_level"),
        ({"level": "x"}, "bad_level"), ({"ticker": "_SPX"}, "index_not_supported"), ({"source": "gex"}, "bad_source"),
        ({"source": "zero_gamma", "session_day": None}, "no_session_day"),
    ])
    def test_rejects(self, kw, code):
        with pytest.raises(ValueError, match=f"^{code}$"):
            _alert(**kw)

    def test_touch_counts_and_wrong_side_does_not(self):
        up, down = _alert(level=180, price=175), _alert(level=170, price=175)
        assert PA.crossed(up, 180.0) and PA.crossed(up, 181) and not PA.crossed(up, 179.99)
        assert PA.crossed(down, 170.0) and PA.crossed(down, 160) and not PA.crossed(down, 170.01)

    def test_notification_says_frozen_level_and_not_advice(self):
        a = _alert(source="zero_gamma")
        a["note"] = "≤45 天视图 · 12-01 09:35 美东 现算"
        title, body = PA.notification_text(a, 180.5, _ts("10:02"))
        assert title == "Alpha Bot · NVDA 涨到 180.00"
        assert "10:02" in body and "180.50" in body and "之后不跟着变" in body and "不是买卖建议" in body
        assert "之后不跟着变" not in PA.notification_text(_alert(), 181, _ts("10:02"))[1]

    def test_trim_keeps_all_active(self):
        rows = [_alert(aid=f"x{i}") for i in range(3)]
        done = [{**_alert(aid=f"d{i}"), "status": "fired", "fired_at": f"{DAY}T10:00:{i:03d}"} for i in range(PA.RULES["keep_done"] + 5)]
        out = PA.trim_done(rows + done)
        assert sum(a["status"] == "active" for a in out) == 3
        assert len(out) == 3 + PA.RULES["keep_done"] and out[-1]["id"] == done[-1]["id"]


    def test_trim_orders_expired_by_when_they_expired(self):
        old_fired = [{"id": f"f{i}", "status": "fired", "created_at": "2026-01-01", "fired_at": f"2026-02-{i + 1:02d}"}
                     for i in range(PA.RULES["keep_done"])]
        just_expired = {"id": "e", "status": "expired", "created_at": "2025-12-01", "expired_at": "2026-12-01"}
        out = PA.trim_done(old_fired + [just_expired])
        assert out[-1]["id"] == "e" and "f0" not in {a["id"] for a in out}


class TestLevelAlertsLiveOneSession:
    """从水平设的只在对应那一场有效：隔天才碰到 = 历史水平叠其后价格（盲期锁住）。"""

    def test_manual_never_expires_level_does(self):
        assert _alert()["valid_through"] is None
        lv = _alert(aid="z", source="zero_gamma")
        assert lv["valid_through"] == DAY
        assert PA.expired([_alert(), lv], DAY) == []
        assert PA.expired([_alert(), lv], "2026-12-02") == ["z"]
        assert PA.expired([{**lv, "status": "fired"}], "2026-12-02") == []

    def test_evaluate_never_matches_yesterdays_level(self):
        lv = _alert(aid="z", source="zero_gamma", session_day="2026-11-30")
        ev = PA.evaluate([lv], {"NVDA": {"price": 999.0, "time": _ts("10:00")}}, _sess(), _ts("10:00"))
        assert ev["fire"] == []

    def test_checker_expires_even_when_closed_and_never_fires_it(self, tmp_path):
        ck, calls = _checker(tmp_path, sess=_sess(live=False), quotes={"NVDA": {"price": 999.0, "time": _ts("10:00")}},
                             session_day="2026-12-02")
        ck.store.add(_alert(aid="z", source="zero_gamma"))
        ck.store.add(_alert(aid="m"))
        ck.check_once()
        st = {a["id"]: a["status"] for a in ck.store.load()}
        assert st == {"z": "expired", "m": "active"} and calls.notify == [] and calls.quote == []

    @pytest.mark.parametrize("now,day", [
        ("2026-11-30T10:00", "2026-11-30"),      # 周一盘中
        ("2026-11-30T08:00", "2026-11-30"),      # 开盘前
        ("2026-11-30T16:30", "2026-12-01"),      # 收盘后 ⇒ 下一个交易日
        ("2026-12-04T17:00", "2026-12-07"),      # 周五收盘后 ⇒ 周一
        ("2026-12-24T13:30", "2026-12-28"),      # 平安夜 13:00 提前收盘、圣诞休市 ⇒ 12-28
    ])
    def test_session_day(self, now, day):
        from alphabot.service import alert_session_day
        assert alert_session_day(datetime.fromisoformat(now).replace(tzinfo=ET)) == day


class TestFreshness:
    def test_yesterdays_close_at_the_open_is_not_used(self):
        """9:30 第一轮：报价接口给的还是昨天收盘，即便它已在位置之外也不许弹。"""
        q = {"price": 190.0, "time": _ts("16:00", "2026-11-30")}
        assert PA.quote_fresh(q, _sess(now="09:30"), _ts("09:30")) == (False, "stale_quote")
        ev = PA.evaluate([_alert()], {"NVDA": q}, _sess(now="09:30"), _ts("09:30"))
        assert ev["fire"] == [] and ev["skipped"] == {"NVDA": "stale_quote"}

    def test_premarket_trade_today_is_not_used(self):
        """盘前 9:20 的成交到 9:31 只过了 11 分钟——陈旧判据挡不住，只有「不早于开盘」这一条挡得住。"""
        q = {"price": 190.0, "time": _ts("09:20")}
        assert _ts("09:31") - q["time"] < PA.RULES["max_quote_age_sec"]
        assert PA.quote_fresh(q, _sess(), _ts("09:31")) == (False, "stale_quote")

    def test_yesterday_late_print_within_age_is_not_used(self):
        """日期判据单独挡：报价时间戳是昨天（跨午夜几分钟内的假想），陈旧判据挡不住。"""
        q = {"price": 190.0, "time": _ts("23:58", "2026-11-30")}
        assert PA.quote_fresh(q, {**_sess(), "open": "00:00"}, _ts("00:05")) == (False, "stale_quote")

    def test_old_quote_is_not_used(self):
        q = {"price": 190.0, "time": _ts("10:00")}
        assert PA.quote_fresh(q, _sess(), _ts("10:00") + PA.RULES["max_quote_age_sec"] + 1)[0] is False
        assert PA.quote_fresh(q, _sess(), _ts("10:00") + 30) == (True, None)

    def test_closed_session_and_missing_quote(self):
        assert PA.quote_fresh({"price": 1, "time": _ts("10:00")}, _sess(live=False), _ts("10:00")) == (False, "session_closed")
        ev = PA.evaluate([_alert(), _alert(aid="b", ticker="AMD")], {}, _sess(), _ts("10:00"))
        assert ev["skipped"] == {"AMD": "no_quote", "NVDA": "no_quote"} and ev["checked"] == []

    def test_fresh_quote_fires_only_crossed(self):
        rows = [_alert(aid="up", level=180), _alert(aid="far", level=200), _alert(aid="dn", level=170)]
        ev = PA.evaluate(rows, {"NVDA": {"price": 180.2, "time": _ts("10:00")}}, _sess(), _ts("10:00") + 5)
        assert [f["id"] for f in ev["fire"]] == ["up"] and ev["checked"] == ["NVDA"]

    def test_inactive_alerts_never_fire(self):
        a = {**_alert(), "status": "fired"}
        ev = PA.evaluate([a], {"NVDA": {"price": 999, "time": _ts("10:00")}}, _sess(), _ts("10:00"))
        assert ev == {"fire": [], "skipped": {}, "checked": []}


class TestStore:
    def test_add_cancel_roundtrip(self, tmp_path):
        st = AW.AlertStore(lambda: tmp_path)
        st.add(_alert())
        assert [a["id"] for a in st.load()] == ["a1"]
        assert st.cancel("a1", "now") is True and st.cancel("a1", "now") is False
        assert st.load()[0]["status"] == "cancelled"

    def test_corrupt_file_is_not_treated_as_empty(self, tmp_path):
        st = AW.AlertStore(lambda: tmp_path)
        st.add(_alert())
        st.path().write_text("{not json", encoding="utf-8")
        with pytest.raises(ledger_io.LedgerCorrupt):
            st.load()
        with pytest.raises(ledger_io.LedgerCorrupt):
            st.add(_alert(aid="a2"))          # 不在坏文件上覆盖写（覆盖 = 把原来的提醒抹掉）
        assert st.path().read_text(encoding="utf-8") == "{not json"

    def test_wrong_shape_is_corrupt(self, tmp_path):
        st = AW.AlertStore(lambda: tmp_path)
        st.dir().mkdir(parents=True)
        st.path().write_text(json.dumps({"alerts": {"a": 1}}), encoding="utf-8")
        with pytest.raises(ledger_io.LedgerCorrupt):
            st.load()

    def test_active_cap(self, tmp_path):
        st = AW.AlertStore(lambda: tmp_path)
        for i in range(PA.RULES["max_active"]):
            st.add(_alert(aid=f"x{i}", level=180.0 + i))
        with pytest.raises(ValueError, match="too_many"):
            st.add(_alert(aid="over", level=999.0))

    def test_same_alert_twice_is_stored_once(self, tmp_path):
        """二次检查实测：连点两下「Zero Gamma 150」存两条一样的，到价时弹两次通知。同票同位置同方向同有效期 ⇒ 不再存。"""
        st = AW.AlertStore(lambda: tmp_path)
        st.add(_alert(aid="a1"))
        again = st.add(_alert(aid="a2"))
        assert again["id"] == "a1" and again["duplicate"] is True
        assert [a["id"] for a in st.load()] == ["a1"]
        st.add(_alert(aid="a3", level=181.0))                        # 位置不同照常加
        st.cancel("a1", "now")
        assert st.add(_alert(aid="a4"))["id"] == "a4"                 # 取消掉的不算重复
        assert sorted(a["id"] for a in st.load()) == ["a1", "a3", "a4"]

    def test_bad_record_makes_the_file_corrupt_not_a_silent_stall(self, tmp_path):
        """二次检查实测：一条生效记录缺 direction ⇒ 每轮判穿越时 KeyError，别的好提醒也一起不判、页面还写「正在检查」。
        现在读的时候就当坏文档（页面与检查器都报「提醒文件读不了」）。"""
        st = AW.AlertStore(lambda: tmp_path)
        st.add(_alert())
        good = st.load()
        for bad in ({k: v for k, v in good[0].items() if k != "direction"}, {**good[0], "level": "200"},
                    {k: v for k, v in good[0].items() if k != "id"}):
            st.path().write_text(json.dumps({"alerts": [bad]}), encoding="utf-8")
            with pytest.raises(ledger_io.LedgerCorrupt):
                st.load()
        done = {"id": "old", "status": "fired"}                       # 已结束的只要 id / status
        st.path().write_text(json.dumps({"alerts": [done, good[0]]}), encoding="utf-8")
        assert len(st.load()) == 2

    def test_claim_is_compare_and_set(self, tmp_path):
        st = AW.AlertStore(lambda: tmp_path)
        st.add(_alert())
        assert st.claim("a1", price=181, quote_time=1.0, now_iso="t", by="p1")["status"] == "fired"
        assert st.claim("a1", price=181, quote_time=1.0, now_iso="t", by="p2") is None
        assert st.load()[0]["fired_by"] == "p1"


def _checker(tmp_path, *, quotes=None, info=None, sess=None, notify=None, now=None, clock=None, session_day=DAY):
    calls = SimpleNamespace(quote=[], notify=[])

    def quote_fn(tickers):
        calls.quote.append(list(tickers))
        return quotes, (info or {"reason": None, "n_requests": 1})

    def notify_fn(title, body):
        calls.notify.append((title, body))
        return notify or (True, None)

    ck = AW.AlertChecker(AW.AlertStore(lambda: tmp_path), quote_fn=quote_fn,
                         session_fn=lambda: sess or _sess(), session_day_fn=lambda: session_day, notify_fn=notify_fn,
                         now_ts_fn=lambda: now or _ts("10:00") + 5, now_iso_fn=lambda: f"{DAY}T10:00:05-05:00",
                         clock=clock or (lambda: 1000.0))
    return ck, calls


class TestChecker:
    def test_fires_once_and_records(self, tmp_path):
        ck, calls = _checker(tmp_path, quotes={"NVDA": {"price": 181.0, "time": _ts("10:00")}})
        ck.store.add(_alert())
        r = ck.check_once()
        assert r["reason"] is None and len(calls.notify) == 1 and calls.notify[0][0].startswith("Alpha Bot · NVDA 涨到")
        a = ck.store.load()[0]
        assert a["status"] == "fired" and a["fired_price"] == 181.0 and a["notified"] is True
        ck.check_once()
        assert len(calls.notify) == 1, "一次性：弹过不再弹"
        assert ck.status["fired"] == 1

    def test_no_request_outside_session_or_without_alerts(self, tmp_path):
        ck, calls = _checker(tmp_path, sess=_sess(live=False), quotes={})
        ck.store.add(_alert())
        assert ck.check_once()["reason"] == "session_closed" and calls.quote == []
        ck2, calls2 = _checker(tmp_path / "b", quotes={})
        assert ck2.check_once()["reason"] == "no_active" and calls2.quote == []

    def test_rate_limit_pauses_then_retries(self, tmp_path):
        t = [1000.0]
        ck, calls = _checker(tmp_path, quotes=None, info={"reason": "rate_limited", "retry_after_sec": 120, "n_requests": 1},
                             clock=lambda: t[0])
        ck.store.add(_alert())
        assert ck.check_once()["reason"] == "rate_limited" and len(calls.quote) == 1
        t[0] += 60
        r = ck.check_once()
        assert r["reason"] == "rate_limited" and r["retry_after_sec"] == 60 and len(calls.quote) == 1, "暂停期内不再发请求"
        t[0] += 61
        ck.check_once()
        assert len(calls.quote) == 2

    def test_quote_failure_is_visible(self, tmp_path):
        ck, _ = _checker(tmp_path, quotes=None, info={"reason": "fetch_error", "detail": "boom", "n_requests": 1})
        ck.store.add(_alert())
        assert ck.check_once()["reason"] == "quote_fetch_error"
        assert ck.status["errors"] == 1 and ck.status["last_error"] == "boom"

    def test_notify_failure_is_recorded_not_retried(self, tmp_path):
        ck, calls = _checker(tmp_path, quotes={"NVDA": {"price": 181.0, "time": _ts("10:00")}}, notify=(False, "denied"))
        ck.store.add(_alert())
        ck.check_once()
        a = ck.store.load()[0]
        assert a["status"] == "fired" and a["notified"] is False and a["notify_error"] == "denied"
        assert ck.status["notify_failures"] == 1

    def test_corrupt_store_stops_checking_without_requests(self, tmp_path):
        ck, calls = _checker(tmp_path, quotes={})
        ck.store.add(_alert())
        ck.store.path().write_text("[", encoding="utf-8")
        assert ck.check_once()["reason"] == "store_unreadable" and calls.quote == [] and ck.status["errors"] == 1

    def test_stale_quote_listed_as_skipped(self, tmp_path):
        ck, calls = _checker(tmp_path, quotes={"NVDA": {"price": 999.0, "time": _ts("16:00", "2026-11-30")}})
        ck.store.add(_alert())
        ck.check_once()
        assert calls.notify == [] and ck.status["last_skipped"] == {"NVDA": "stale_quote"}


class TestTwoProcesses:
    def test_two_checkers_one_state_dir_notify_once(self, tmp_path):
        q = {"NVDA": {"price": 181.0, "time": _ts("10:00")}}
        a, ca = _checker(tmp_path, quotes=q)
        b, cb = _checker(tmp_path, quotes=q)
        a.store.add(_alert())
        a.check_once()
        b.check_once()
        assert len(ca.notify) + len(cb.notify) == 1

    def test_loser_sees_alert_already_fired_between_load_and_claim(self, tmp_path):
        """两边同一轮都读到「生效」、都判穿越：claim 持锁重读，后到的那边不弹。"""
        q = {"NVDA": {"price": 181.0, "time": _ts("10:00")}}
        a, ca = _checker(tmp_path, quotes=q)
        a.store.add(_alert())
        real_claim = a.store.claim

        def racing_claim(*args, **kw):
            real_claim(*args, **{**kw, "by": "other process"})      # 另一个进程抢先改了
            return real_claim(*args, **kw)
        a.store.claim = racing_claim
        a.check_once()
        assert ca.notify == [] and a.store.load()[0]["fired_by"] == "other process"


class TestNotifier:
    def test_real_notifier_refuses_under_pytest(self):
        with pytest.raises(RuntimeError, match="不许弹真的通知"):
            AW.osascript_notify("t", "b")

    def test_escaping_and_exit_code(self, tmp_path):
        seen = []
        exe = tmp_path / "osascript"
        exe.write_text("")

        def run(cmd, **kw):
            seen.append(cmd)
            return SimpleNamespace(returncode=0, stderr="")
        assert AW.osascript_notify('a "q" \\ b', "x", run=run, exe=str(exe)) == (True, None)
        assert seen[0][2] == 'display notification "x" with title "a \\"q\\" \\\\ b" sound name "Glass"'

        def bad(cmd, **kw):
            return SimpleNamespace(returncode=1, stderr="execution error\n")
        assert AW.osascript_notify("t", "b", run=bad, exe=str(exe)) == (False, "execution error")

    def test_missing_osascript(self, tmp_path):
        assert AW.osascript_notify("t", "b", run=lambda *a, **k: None, exe=str(tmp_path / "nope")) == (False, "not_macos")

    def test_subprocess_exception_is_reported(self, tmp_path):
        exe = tmp_path / "osascript"
        exe.write_text("")

        def boom(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 10)
        ok, detail = AW.osascript_notify("t", "b", run=boom, exe=str(exe))
        assert ok is False and detail.startswith("TimeoutExpired")


def _svc(tmp_path, demo=False, quote=None):
    from alphabot.service import AlphaBotService
    svc = AlphaBotService(state_dir=tmp_path, demo=demo, now_fn=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=ET))
    svc.alert_quotes = quote or (lambda ts: ({t: {"price": 175.0, "time": _ts("10:00")} for t in ts}, {"reason": None}))
    return svc


class TestService:
    def test_add_uses_quote_for_direction(self, tmp_path):
        a = _svc(tmp_path).add_alert({"ticker": "nvda", "level": 170, "source": "manual", "ref_price": 999})
        assert a["direction"] == "below" and a["created_price_source"] == "yahoo_quote" and a["ticker"] == "NVDA"

    def test_falls_back_to_page_price_and_says_so(self, tmp_path):
        svc = _svc(tmp_path, quote=lambda ts: (None, {"reason": "fetch_error"}))
        a = svc.add_alert({"ticker": "NVDA", "level": 170, "ref_price": 160})
        assert a["direction"] == "above" and a["created_price_source"] == "page"

    def test_rejects_without_any_price(self, tmp_path):
        from alphabot.service import BadRequest
        svc = _svc(tmp_path, quote=lambda ts: (None, {"reason": "fetch_error"}))
        with pytest.raises(BadRequest) as ei:
            svc.add_alert({"ticker": "NVDA", "level": 170})
        assert ei.value.param == "no_price" and "判不了" in str(ei.value)

    def test_checker_state_is_reported(self, tmp_path):
        svc = _svc(tmp_path)
        assert svc.alerts()["checker"]["reason"] == "no_checker"
        assert _svc(tmp_path / "d", demo=True).alerts()["checker"]["reason"] == "demo"
        svc.alert_checker = SimpleNamespace(status={"running": True})
        assert svc.alerts()["checker"]["active"] is True
        svc.now_fn = lambda: datetime(2026, 12, 1, 8, 0, tzinfo=ET)
        assert svc.alerts()["checker"]["reason"] == "session_closed"

    def test_level_alert_gets_its_session_and_shows_expired(self, tmp_path):
        svc = _svc(tmp_path)
        a = svc.add_alert({"ticker": "NVDA", "level": 170, "source": "zero_gamma"})
        assert a["valid_through"] == "2026-12-01"
        svc.now_fn = lambda: datetime(2026, 12, 1, 16, 5, tzinfo=ET)
        out = svc.alerts()
        assert out["alerts"][0]["status"] == "expired" and out["n_active_all"] == 0

    def test_corrupt_store_rejects_add_and_cancel_as_400(self, tmp_path):
        from alphabot.service import BadRequest
        svc = _svc(tmp_path)
        svc.add_alert({"ticker": "NVDA", "level": 170})
        svc.alert_store.path().write_text("{", encoding="utf-8")
        for fn in (lambda: svc.add_alert({"ticker": "NVDA", "level": 160}), lambda: svc.cancel_alert("x")):
            with pytest.raises(BadRequest) as ei:
                fn()
            assert ei.value.param == "store_unreadable"
        assert svc.alert_store.path().read_text(encoding="utf-8") == "{"

    def test_corrupt_store_reported(self, tmp_path):
        svc = _svc(tmp_path)
        svc.add_alert({"ticker": "NVDA", "level": 170})
        svc.alert_store.path().write_text("{", encoding="utf-8")
        svc.alert_checker = SimpleNamespace(status={"running": True})
        out = svc.alerts()
        assert out["store_error"] and out["checker"]["reason"] == "store_unreadable"

    def test_api_roundtrip(self, tmp_path):
        from starlette.testclient import TestClient
        from alphabot.server import create_app
        svc = _svc(tmp_path)
        c = TestClient(create_app(svc, port=8765), base_url="http://127.0.0.1:8765")
        assert svc.alert_checker is None, "不起轮询的 create_app 不该建检查线程"
        H = {"X-AlphaBot": "1"}
        assert c.post("/api/alerts", json={"ticker": "NVDA", "level": 180}).status_code == 403
        a = c.post("/api/alerts", json={"ticker": "NVDA", "level": 180, "source": "zero_gamma", "note": "n"}, headers=H).json()
        assert a["direction"] == "above" and a["label"] == "Zero Gamma（n）"
        r = c.post("/api/alerts", json={"ticker": "NVDA", "level": 175}, headers=H)
        assert r.status_code == 400 and r.json()["param"] == "level_at_price"
        lst = c.get("/api/alerts?ticker=NVDA").json()
        assert [x["id"] for x in lst["alerts"]] == [a["id"]] and lst["checker"]["reason"] == "no_checker"
        assert c.delete(f"/api/alerts/{a['id']}", headers=H).json() == {"cancelled": True}
        assert c.delete(f"/api/alerts/{a['id']}", headers=H).status_code == 400

    def test_test_notify_uses_checker_notifier(self, tmp_path):
        svc = _svc(tmp_path)
        svc.alert_checker = SimpleNamespace(status={"running": True}, notify_fn=lambda t, b: (False, "denied"))
        assert svc.alert_test_notify() == {"ok": False, "detail": "denied"}


class TestWiring:
    def test_price_alerts_is_pure(self):
        tree = ast.parse((ROOT / "alphabot" / "price_alerts.py").read_text(encoding="utf-8"))
        bad = []
        for n in ast.walk(tree):
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]
                bad += [m for m in mods if m.split(".")[0] in {"os", "subprocess", "requests", "urllib", "socket", "time", "ledger_io", "yfinance"}]
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in {"now", "today", "open", "write_text", "read_text"}:
                bad.append(n.func.attr)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "open":
                bad.append("open")
        assert bad == []

    def test_page_help_and_claude_md(self):
        tk = (ROOT / "alphabot/static/pages/ticker.js").read_text(encoding="utf-8")
        assert 'import { alertsPanel } from "./alerts.js"' in tk and "alertsPanel(alertBox" in tk
        js = (ROOT / "alphabot/static/pages/alerts.js").read_text(encoding="utf-8")
        assert "之后水平怎么变它都不跟" in js and "不是买卖建议" in js and "/api/alerts/test-notify" in js
        help_js = (ROOT / "alphabot/static/pages/help.js").read_text(encoding="utf-8")
        assert "到价提醒" in help_js and "勿扰" in help_js
        assert "price_alerts" in (ROOT / "alphabot/CLAUDE.md").read_text(encoding="utf-8")

    def test_alert_modules_do_not_import_sell_strike(self):
        for f in ("price_alerts.py", "alert_watch.py"):
            src = (ROOT / "alphabot" / f).read_text(encoding="utf-8")
            assert "sell_strike" not in src
