"""关键位到价提醒（v0.45.836）的存盘、取价、弹通知与后台线程。规则（方向 / 穿越 / 报价新鲜度）在纯模块 `price_alerts`。

存盘：Alpha Bot 状态目录下 `alerts/alerts.json`，**只经 `ledger_io`**（加目录锁、原子替换、拒 NaN、读到坏文档抛
`LedgerCorrupt`）。坏文档**不当成空**——当成空等于把你设的提醒全部悄悄撤掉；这时页面和检查状态都会写「提醒文件读不了」。

两个 Alpha Bot 同时开着（程序坞那个跑生产克隆、终端里那个跑开发检出）读的是同一个状态目录，两边都会检查。
不重复弹靠「先改状态、再弹」：持目录锁重读，这条仍是生效的才改成已触发并写盘，改成功的那一边才弹（`AlertStore.claim`）。

弹通知走 `/usr/bin/osascript` 的 `display notification`。⚠️ 它返回 0 只说明命令交出去了，**不保证你看到了**
（勿扰 / 专注模式、系统设置里没允许通知都会让它静默消失）——所以页面另列「已触发」，并给一个「发一条测试通知」按钮。
测试进程里调真的弹通知直接抛错（`PYTEST_CURRENT_TEST`），测试一律注入假的。
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import ledger_io
from alphabot import price_alerts as PA

_log = logging.getLogger("alphabot.alerts")

OSASCRIPT = "/usr/bin/osascript"


def _as_applescript(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def osascript_notify(title: str, body: str, *, run=subprocess.run, exe: str = OSASCRIPT) -> Tuple[bool, Optional[str]]:
    """弹一条 macOS 通知。返回 (命令成功与否, 失败原因)。成功 ≠ 你一定看到了（见模块文档）。"""
    if os.environ.get("PYTEST_CURRENT_TEST") and run is subprocess.run:
        raise RuntimeError("测试进程里不许弹真的通知：请注入 notify_fn")
    if not Path(exe).exists():
        return False, "not_macos"
    script = f"display notification {_as_applescript(body)} with title {_as_applescript(title)} sound name \"Glass\""
    try:
        r = run([exe, "-e", script], capture_output=True, text=True, timeout=10)
    except Exception as exc:  # noqa: BLE001 - 弹不出来要记下来、页面显示，不能让检查线程死掉
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"
    if r.returncode != 0:
        return False, (r.stderr or f"exit {r.returncode}").strip()[:200]
    return True, None


class AlertStore:
    """`alerts/alerts.json` = `{"alerts": [...]}`。所有读-改-写都持 `ledger_io.locked(目录)`（跨进程互斥）。"""

    def __init__(self, dir_fn: Callable[[], Path]):
        self._dir_fn = dir_fn

    def dir(self) -> Path:
        return Path(self._dir_fn()) / "alerts"

    def path(self) -> Path:
        return self.dir() / "alerts.json"

    def load(self) -> List[dict]:
        """缺文件 ⇒ []；坏文档 ⇒ `LedgerCorrupt`（不当成空）。

        逐条也查（v0.45.836 二次检查）：一条生效记录缺 `direction` / 位置不是数，原先要到判穿越时才 `KeyError`，
        每一轮都在那里断掉——**别的好提醒也一起不判**，页面还显示「正在检查」。现在读的时候就当坏文档，页面写「提醒文件读不了」。"""
        doc = ledger_io.load_json(self.path(), default={"alerts": []})
        alerts = doc.get("alerts")
        if not isinstance(alerts, list) or not all(isinstance(a, dict) for a in alerts):
            raise ledger_io.LedgerCorrupt(f"{self.path()} 的 alerts 不是对象列表")
        for k, a in enumerate(alerts):
            why = PA.record_problem(a)
            if why:
                raise ledger_io.LedgerCorrupt(f"{self.path()} 第 {k + 1} 条提醒坏了：{why}")
        return alerts

    def _write(self, alerts: List[dict]) -> None:
        ledger_io.write_json(self.path(), {"alerts": PA.trim_done(alerts)})

    def add(self, alert: dict) -> dict:
        self.dir().mkdir(parents=True, exist_ok=True)
        with ledger_io.locked(self.dir()):
            alerts = self.load()
            same = PA.duplicate_of(alerts, alert)
            if same is not None:
                return {**same, "duplicate": True}       # 连点两下 / 重复设：不再存一条（否则到价时弹两次）
            if sum(1 for a in alerts if a.get("status") == "active") >= PA.RULES["max_active"]:
                raise ValueError("too_many")
            alerts.append(alert)
            self._write(alerts)
        return alert

    def cancel(self, alert_id: str, now_iso: str) -> bool:
        """生效的才能取消；返回改没改。"""
        if not self.path().exists():
            return False
        with ledger_io.locked(self.dir()):
            alerts = self.load()
            hit = next((a for a in alerts if a.get("id") == alert_id and a.get("status") == "active"), None)
            if hit is None:
                return False
            hit.update({"status": "cancelled", "cancelled_at": now_iso})
            self._write(alerts)
        return True

    def expire(self, ids: List[str], now_iso: str) -> List[str]:
        """把这些生效提醒改成已过期（持锁重读、仍生效才改）；返回实际改了的。"""
        if not ids:
            return []
        done = []
        with ledger_io.locked(self.dir()):
            alerts = self.load()
            for a in alerts:
                if a.get("id") in ids and a.get("status") == "active":
                    a.update({"status": "expired", "expired_at": now_iso})
                    done.append(a["id"])
            if done:
                self._write(alerts)
        return done

    def claim(self, alert_id: str, *, price: float, quote_time: float, now_iso: str, by: str) -> Optional[dict]:
        """把一条生效的提醒改成已触发；改成功返回这条（调用方去弹），已被别人改过 ⇒ None（不弹）。"""
        with ledger_io.locked(self.dir()):
            alerts = self.load()
            hit = next((a for a in alerts if a.get("id") == alert_id), None)
            if hit is None or hit.get("status") != "active":
                return None
            hit.update({"status": "fired", "fired_at": now_iso, "fired_price": price,
                        "fired_quote_time": quote_time, "fired_by": by, "notified": None})
            self._write(alerts)
            return dict(hit)

    def record_notify(self, alert_id: str, ok: bool, detail: Optional[str]) -> None:
        with ledger_io.locked(self.dir()):
            alerts = self.load()
            hit = next((a for a in alerts if a.get("id") == alert_id), None)
            if hit is not None:
                hit.update({"notified": bool(ok), "notify_error": detail})
                self._write(alerts)


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class AlertChecker:
    """常规时段里每 `check_every_sec` 秒看一次报价、判穿越、弹通知。独立线程：盘中快照一轮要拍好几只票、
    每只 4–7 秒，挂在那个线程上提醒会被拖慢。

    失败怎么被看见：每轮结果写进 `status`（`/api/alerts` 返回、页面显示）——没在检查、为什么没检查、
    上次检查是几点、哪只票没判、弹通知失败几次，都在里面；失败另打 WARNING。"""

    def __init__(self, store: AlertStore, *, quote_fn: Callable[[Iterable[str]], Tuple[Optional[Dict[str, dict]], dict]],
                 session_fn: Callable[[], dict], session_day_fn: Callable[[], str], notify_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = osascript_notify,
                 now_ts_fn: Callable[[], float] = time.time, now_iso_fn: Optional[Callable[[], str]] = None,
                 clock: Callable[[], float] = time.monotonic, sleep_sec: Optional[float] = None):
        self.store = store
        self.quote_fn = quote_fn
        self.session_fn = session_fn
        self.session_day_fn = session_day_fn
        self.notify_fn = notify_fn
        self.now_ts_fn = now_ts_fn
        self.now_iso_fn = now_iso_fn or (lambda: datetime.now().astimezone().isoformat(timespec="seconds"))
        self.clock = clock
        self.sleep_sec = PA.RULES["check_every_sec"] if sleep_sec is None else sleep_sec
        self.by = f"pid {os.getpid()}"
        self._retry_at: Optional[float] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.status = {"running": False, "checks": 0, "requests": 0, "errors": 0, "fired": 0, "notify_failures": 0,
                       "last_check_et": None, "last_reason": None, "last_skipped": {}, "last_checked": [],
                       "retry_after_sec": None, "last_error": None}

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="alphabot-alerts", daemon=True)
            self._thread.start()
            self.status["running"] = True

    def stop(self) -> None:
        self._stop.set()
        self.status["running"] = False

    def _done(self, reason: Optional[str], sess: dict, **extra) -> dict:
        self.status.update({"last_check_et": sess.get("now_et"), "last_reason": reason, **extra})
        return {"reason": reason, **extra}

    def check_once(self) -> dict:
        """跑一轮。返回 `{"reason": None 或没判的原因, "fired": [...], ...}`。"""
        sess = self.session_fn()
        self.status["checks"] += 1
        if not self.store.path().exists():
            return self._done("session_closed" if not sess.get("live") else "no_active", sess, last_skipped={}, last_checked=[])
        try:
            alerts = self.store.load()
            gone = self.store.expire(PA.expired(alerts, self.session_day_fn()), self.now_iso_fn())
        except ledger_io.LedgerError as exc:
            self.status["errors"] += 1
            _log.warning("到价提醒文件读不了，本轮不判：%s", exc)
            return self._done("store_unreadable", sess, last_error=str(exc)[:200])
        if gone:
            alerts = [{**a, "status": "expired"} if a.get("id") in gone else a for a in alerts]
        if not sess.get("live"):
            return self._done("session_closed", sess, last_skipped={}, last_checked=[])
        active = [a for a in alerts if a.get("status") == "active"]
        if not active:
            return self._done("no_active", sess, last_skipped={}, last_checked=[])
        now = self.clock()
        if self._retry_at is not None and now < self._retry_at:
            return self._done("rate_limited", sess, retry_after_sec=round(self._retry_at - now))
        tickers = sorted({a["ticker"] for a in active})
        quotes, info = self.quote_fn(tickers)
        self.status["requests"] += int(info.get("n_requests") or 0)
        if quotes is None:
            reason = info.get("reason") or "quote_failed"
            if reason == "rate_limited":
                self._retry_at = now + float(info.get("retry_after_sec") or 180)
            self.status["errors"] += 1
            _log.warning("到价提醒本轮取不到报价：%s %s", reason, info.get("detail") or "")
            return self._done("quote_" + reason if reason != "rate_limited" else reason, sess,
                              retry_after_sec=info.get("retry_after_sec"), last_error=info.get("detail"))
        self._retry_at = None
        ev = PA.evaluate(alerts, quotes, sess, self.now_ts_fn())
        fired = []
        by_id = {a["id"]: a for a in alerts}
        for f in ev["fire"]:
            try:
                got = self.store.claim(f["id"], price=f["price"], quote_time=f["quote_time"],
                                       now_iso=self.now_iso_fn(), by=self.by)
            except ledger_io.LedgerError as exc:
                self.status["errors"] += 1
                _log.warning("到价提醒改状态失败（这次不弹，下一轮再判）：%s", exc)
                continue
            if got is None:
                continue                       # 另一个 Alpha Bot 已经弹过了
            title, body = PA.notification_text(by_id[f["id"]], f["price"], f["quote_time"])
            ok, detail = self.notify_fn(title, body)
            self.status["fired"] += 1
            if not ok:
                self.status["notify_failures"] += 1
                _log.warning("到价提醒弹通知失败（%s）：%s", title, detail)
            try:
                self.store.record_notify(f["id"], ok, detail)
            except ledger_io.LedgerError as exc:
                self.status["errors"] += 1
                _log.warning("到价提醒记录弹通知结果失败：%s", exc)
            fired.append({**f, "notified": ok, "notify_error": detail})
        return self._done(None, sess, last_fired=fired, last_skipped=ev["skipped"], last_checked=ev["checked"],
                          retry_after_sec=None, last_error=None)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception as exc:  # noqa: BLE001 - 线程不能死；死了页面上就只剩旧状态
                self.status["errors"] += 1
                self.status["last_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                _log.warning("到价提醒线程异常：%s: %s", type(exc).__name__, exc, exc_info=True)
            self._stop.wait(self.sleep_sec)
