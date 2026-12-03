"""Alpha Bot 开盘前自动起服务（`alphabot/autostart.py`，v0.45.844）的守卫。

每组回答一句「谁会红」：
  · 时段（`TestPhase`）：只在交易日的开盘前 15 分钟 ~ 收盘才算「该有服务」；提前收盘日按 13:00；休市 / 周末不起；
    夜里的停服窗口不与交易时段重叠。日历用真的 `is_trading_day`（日期写死、不与真实钟比）。
  · 起（`TestSessionTick`）：端口空 + 配了数据根才起，且带 `--autostart`（不带 `--from-app`，否则关窗就停）；
    已有 Alpha Bot（谁起的都算）⇒ 不起第二个；端口被占 / 没数据根 / 起失败 ⇒ 失败结局 + 每天只弹一次通知；
    演示配置不起、也不算失败。
  · 停（`TestQuietTick`）：只停**自己起的**、没开窗口、不在付费调用途中、代码**确认**过时的；四个条件缺一个都不停。
  · 记录（`TestRecord`）：结局不变不重复打日志；通知弹不出不盖掉结局。
  · launchd（`TestPlist` / `TestInstall`）：按间隔跑、不写死钟点、不带代理变量；`~/Desktop` 下的代码目录拒装且不碰
    launchctl；bootstrap 失败 ⇒ 退出码 1。
  · 服务端（`TestServerReports`）：`/api/ping` 报 `autostart` / `busy`，`/api/meta.autostart` 报装没装与上次结局；
    真起一个演示服务核对 `--autostart` 传到了进程里。
全程离线：探端口、起服务、launchctl、通知一律注入假的；唯一真起的进程是演示服务（合成数据、不出网）。
"""
from __future__ import annotations

import json
import plistlib
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from alphabot import autostart as AS, launcher as LA

ET = AS.ET


def at(day: str, hm: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=ET)


TRADING = "2026-12-01"        # 周二，常规交易日
HALF_DAY = "2026-11-27"       # 感恩节次日，13:00 收盘
HOLIDAY = "2026-11-26"        # 感恩节
SATURDAY = "2026-12-05"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    return h


@pytest.fixture
def data_root(tmp_path, home):
    d = tmp_path / "data"
    d.mkdir()
    LA.save_config({"alpha_hive_home": str(d)})
    return d


class World:
    """假的端口 / 起服务 / 停服务；记下每个动作。"""

    def __init__(self, monkeypatch, state="free", info=None, spawn_error=None, stop_error=None):
        self.calls, self.notes, self.timeouts = [], [], []
        self.state, self.info = state, info or {}
        monkeypatch.setattr(LA, "probe", self.probe)
        monkeypatch.setattr(LA, "spawn_server", self.spawn)
        monkeypatch.setattr(LA, "wait_ready", lambda proc, port, log: self.calls.append(("ready", port)))
        monkeypatch.setattr(LA, "stop_running", self.stop)
        self.spawn_error, self.stop_error = spawn_error, stop_error

    def probe(self, port=LA.DEFAULT_PORT, timeout=2.0):
        self.calls.append(("probe", port))
        self.timeouts.append(timeout)
        if self.state == "alphabot":
            return {"state": "alphabot", "info": {"app": "alphabot", "version": "t", **self.info}}
        return {"state": self.state, "detail": "测试：别的程序"} if self.state == "other" else {"state": "free"}

    def spawn(self, mode, port, *, python=None, origin="--from-app"):
        self.calls.append(("spawn", mode, port, origin))
        if self.spawn_error:
            raise self.spawn_error

        class P:
            pid = 4242
        return P(), Path("/dev/null")

    def stop(self, port):
        self.calls.append(("stop", port))
        if self.stop_error:
            raise self.stop_error
        return True

    def notify(self, title, body):
        self.notes.append((title, body))

    def did(self, kind):
        return [c for c in self.calls if c[0] == kind]

    def tick(self, now, **kw):
        kw.setdefault("window_owner", lambda: None)
        kw.setdefault("code_stale", lambda port: True)
        kw.setdefault("sleep", lambda s: self.calls.append(("sleep", s)))
        return AS.tick(now, notify=self.notify, **kw)


class TestPhase:
    @pytest.mark.parametrize("day,hm,want", [
        (TRADING, "09:14", "quiet"), (TRADING, "09:15", "session"), (TRADING, "12:00", "session"),
        (TRADING, "15:59", "session"), (TRADING, "16:00", "idle"), (TRADING, "20:00", "idle"),
        (TRADING, "04:59", "idle"), (TRADING, "05:00", "quiet"),
        (HALF_DAY, "12:59", "session"), (HALF_DAY, "13:00", "idle"), (HALF_DAY, "14:00", "idle"),
        (HOLIDAY, "10:00", "idle"), (HOLIDAY, "06:00", "quiet"),
        (SATURDAY, "10:00", "idle"), (SATURDAY, "06:00", "quiet"), (SATURDAY, "01:00", "idle"),
    ])
    def test_real_calendar(self, day, hm, want):
        assert AS.phase(at(day, hm)) == want

    def test_quiet_and_session_never_overlap(self):
        """同一时刻不会既「该起」又「可以停」——否则每 10 分钟起一个停一个。"""
        for m in range(0, 24 * 60, 5):
            t = at(TRADING, f"{m // 60:02d}:{m % 60:02d}")
            assert AS.phase(t) in ("session", "quiet", "idle")
        assert AS.QUIET_FROM < AS._lead_start() < AS.OPEN_ET


class TestSessionTick:
    def test_starts_headless_when_port_is_free(self, monkeypatch, data_root):
        w = World(monkeypatch)
        rec = w.tick(at(TRADING, "09:15"))
        assert rec["outcome"] == "started" and rec["failed"] is False
        (_, mode, port, origin), = w.did("spawn")
        assert mode == {"demo": False, "home": str(data_root)} and port == LA.DEFAULT_PORT
        assert origin == "--autostart", "带 --from-app 的话关窗就把它停了"
        assert w.did("ready") and w.notes == []
        assert json.loads(AS.state_path().read_text(encoding="utf-8"))["outcome"] == "started"

    @pytest.mark.parametrize("info", [{"autostart": True}, {"from_app": True}, {}, {"demo": True}])
    def test_never_starts_a_second_instance(self, monkeypatch, data_root, info):
        """全机只许一个带轮询的实例（两个会同时追加同一份快照文件）：端口上已有 Alpha Bot，谁起的都不再起。"""
        w = World(monkeypatch, state="alphabot", info=info)
        assert w.tick(at(TRADING, "10:00"))["outcome"] == "running"
        assert w.did("spawn") == [] and w.did("stop") == []

    def test_outside_session_does_nothing_at_all(self, monkeypatch, data_root):
        w = World(monkeypatch)
        for day, hm in ((TRADING, "16:30"), (HOLIDAY, "10:00"), (SATURDAY, "11:00"), (HALF_DAY, "13:30")):
            assert w.tick(at(day, hm)) is None
        assert w.calls == [] and not AS.state_path().exists()

    def test_port_taken_by_something_else_is_a_failure(self, monkeypatch, data_root):
        w = World(monkeypatch, state="other")
        rec = w.tick(at(TRADING, "09:20"))
        assert rec["outcome"] == "port_busy" and rec["failed"] is True
        assert w.did("spawn") == [] and len(w.notes) == 1

    def test_a_restarting_server_is_not_reported_as_a_foreign_program(self, monkeypatch, data_root):
        """服务原地重启的那几秒端口有人听、没人答（探成 other）：隔一会儿再探一次才下结论，不弹假的失败通知。"""
        w = World(monkeypatch, state="other")
        real = w.probe

        def probe(port=LA.DEFAULT_PORT, timeout=2.0):
            r = real(port, timeout)
            w.state = "alphabot"                 # 第二次探时它已经起来了
            return r
        monkeypatch.setattr(LA, "probe", probe)
        rec = w.tick(at(TRADING, "10:00"))
        assert rec["outcome"] == "running" and rec["failed"] is False and w.notes == []
        assert w.did("sleep") == [("sleep", AS.RECHECK_SEC)] and len(w.did("probe")) == 2 and w.did("spawn") == []

    def test_port_freed_between_the_two_probes_starts_the_server(self, monkeypatch, data_root):
        w = World(monkeypatch, state="other")
        real = w.probe

        def probe(port=LA.DEFAULT_PORT, timeout=2.0):
            r = real(port, timeout)
            w.state = "free"
            return r
        monkeypatch.setattr(LA, "probe", probe)
        assert w.tick(at(TRADING, "10:00"))["outcome"] == "started"

    def test_without_a_data_root_it_refuses_to_guess(self, monkeypatch, home):
        """无人值守时没法问人：没配过 / 目录不在 ⇒ 不起（不退回缺省数据根、不进演示）。"""
        w = World(monkeypatch)
        assert w.tick(at(TRADING, "09:20"))["outcome"] == "no_data_root"
        LA.save_config({"alpha_hive_home": str(home / "gone")})
        rec = w.tick(at(TRADING, "09:30"))
        assert rec["outcome"] == "no_data_root" and "gone" in rec["detail"]
        assert w.did("spawn") == []

    def test_demo_config_is_skipped_not_failed(self, monkeypatch, home):
        LA.save_config({"demo": True})
        w = World(monkeypatch)
        rec = w.tick(at(TRADING, "09:20"))
        assert rec["outcome"] == "demo_config" and rec["failed"] is False
        assert w.did("spawn") == [] and w.notes == []

    def test_spawn_failure_is_recorded_and_notified(self, monkeypatch, data_root):
        w = World(monkeypatch, spawn_error=LA.LauncherError("Alpha Bot 服务启动失败（退出码 1）。\n\n日志……"))
        rec = w.tick(at(TRADING, "09:20"))
        assert rec["outcome"] == "start_failed" and "退出码 1" in rec["detail"] and "\n" not in rec["detail"]
        assert len(w.notes) == 1

    def test_unreadable_config_is_a_failure_in_session(self, monkeypatch, home):
        LA.config_path().parent.mkdir(parents=True)
        LA.config_path().write_text("{坏的", encoding="utf-8")
        w = World(monkeypatch)
        assert w.tick(at(TRADING, "09:20"))["outcome"] == "config_unreadable"
        assert w.tick(at(TRADING, "06:00")) is None, "夜里读不了配置不值得半夜弹通知"

    def test_probe_waits_long_enough_for_a_busy_server(self, monkeypatch, data_root):
        """`launcher.probe` 把超时判成 other（「别的程序占着」）：服务忙着拍快照答得慢时，2 秒的探测 = 假失败通知。"""
        w = World(monkeypatch, state="alphabot")
        w.tick(at(TRADING, "10:00"))
        w.tick(at(TRADING, "06:00"))
        assert w.timeouts and min(w.timeouts) >= 10.0, w.timeouts

    def test_port_follows_launcher_config(self, monkeypatch, data_root):
        LA.save_config({"alpha_hive_home": str(data_root), "port": 8791})
        w = World(monkeypatch)
        w.tick(at(TRADING, "09:20"))
        assert w.did("probe") == [("probe", 8791)] and w.did("spawn")[0][2] == 8791


class TestQuietTick:
    OURS = {"autostart": True, "busy": False}

    def test_stops_its_own_stale_idle_server(self, monkeypatch, data_root):
        w = World(monkeypatch, state="alphabot", info=self.OURS)
        assert w.tick(at(TRADING, "06:00"))["outcome"] == "stopped_stale"
        assert w.did("stop") == [("stop", LA.DEFAULT_PORT)]

    @pytest.mark.parametrize("info,kw,why", [
        ({"autostart": False, "from_app": True}, {}, "双击起的不碰"),
        ({}, {}, "终端起的 / 旧版本不碰"),
        ({"autostart": True, "busy": True}, {}, "付费调用在途不停"),
        ({"autostart": True, "busy": False}, {"window_owner": lambda: 123}, "开着窗口不停"),
        ({"autostart": True, "busy": False}, {"code_stale": lambda port: False}, "代码没过时不停"),
        ({"autostart": True, "busy": False}, {"code_stale": lambda port: None}, "判不了 ≠ 过时，不停"),
    ])
    def test_each_condition_alone_keeps_it_running(self, monkeypatch, data_root, info, kw, why):
        w = World(monkeypatch, state="alphabot", info=info)
        assert w.tick(at(TRADING, "06:00"), **kw) is None, why
        assert w.did("stop") == [], why

    def test_never_stops_during_session(self, monkeypatch, data_root):
        w = World(monkeypatch, state="alphabot", info=self.OURS)
        w.tick(at(TRADING, "11:00"))
        assert w.did("stop") == []

    def test_never_starts_at_night(self, monkeypatch, data_root):
        w = World(monkeypatch)
        assert w.tick(at(TRADING, "06:00")) is None and w.did("spawn") == []

    def test_stop_failure_is_visible(self, monkeypatch, data_root):
        w = World(monkeypatch, state="alphabot", info=self.OURS, stop_error=LA.LauncherError("停止请求失败：x"))
        rec = w.tick(at(TRADING, "06:00"))
        assert rec["outcome"] == "stop_failed" and rec["failed"] is True and len(w.notes) == 1

    def test_code_stale_reads_only_a_real_boolean(self, monkeypatch):
        for meta, want in (({"code": {"stale": True}}, True), ({"code": {"stale": False}}, False),
                           ({"code": {"stale": None}}, None), ({}, None), ({"code": "x"}, None), ([], None)):
            monkeypatch.setattr(LA, "_get_json", lambda url, timeout, m=meta: m)
            assert AS._code_stale(8765) is want, meta

        def boom(url, timeout):
            raise OSError("连不上")
        monkeypatch.setattr(LA, "_get_json", boom)
        assert AS._code_stale(8765) is None


class TestRecord:
    def test_same_outcome_is_logged_once_per_day(self, monkeypatch, data_root, capsys):
        w = World(monkeypatch, state="alphabot")
        for hm in ("09:20", "09:30", "09:40"):
            w.tick(at(TRADING, hm))
        assert capsys.readouterr().out.count("running") == 1
        w.tick(at("2026-12-02", "09:20"))
        assert capsys.readouterr().out.count("running") == 1, "换了一天再记一行"

    def test_failure_notifies_once_per_day(self, monkeypatch, data_root):
        w = World(monkeypatch, state="other")
        for hm in ("09:20", "09:30", "09:40"):
            w.tick(at(TRADING, hm))
        assert len(w.notes) == 1
        w.tick(at("2026-12-02", "09:20"))
        assert len(w.notes) == 2

    def test_recovery_then_new_failure_notifies_again(self, monkeypatch, data_root):
        w = World(monkeypatch, state="other")
        w.tick(at(TRADING, "09:20"))
        w.state = "alphabot"
        w.tick(at(TRADING, "09:30"))
        w.state = "other"
        w.tick(at(TRADING, "09:40"))
        assert len(w.notes) == 2

    def test_notify_failure_does_not_hide_the_outcome(self, monkeypatch, data_root, capsys):
        w = World(monkeypatch, state="other")

        def bad(title, body):
            raise RuntimeError("通知中心不在")
        rec = AS.tick(at(TRADING, "09:20"), notify=bad, sleep=lambda s: None)
        assert rec["outcome"] == "port_busy" and rec["notified"] is None, "没弹成 ⇒ 下一轮再试"
        assert "通知没弹成" in capsys.readouterr().out
        w.tick(at(TRADING, "09:30"))
        assert len(w.notes) == 1

    def test_real_notification_is_refused_under_pytest(self):
        with pytest.raises(RuntimeError, match="不许弹真的通知"):
            AS.osascript_notify("t", "b")

    def test_notification_command_failure_is_not_counted_as_notified(self, monkeypatch):
        """osascript 退出码非零原先被当成「已通知」：那天再也不会提醒。"""
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setattr(AS.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "not allowed"))
        with pytest.raises(RuntimeError, match="退出码 1"):
            AS.osascript_notify("t", "b")
        monkeypatch.setattr(AS.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
        AS.osascript_notify("t", "b")

    def test_main_exit_code_follows_failure(self, monkeypatch, data_root):
        monkeypatch.setattr(AS, "tick", lambda: {"failed": True})
        assert AS.main(["--tick"]) == 1
        monkeypatch.setattr(AS, "tick", lambda: None)
        assert AS.main(["--tick"]) == 0

        def boom():
            raise ValueError("x")
        monkeypatch.setattr(AS, "tick", boom)
        assert AS.main(["--tick"]) == 1


class TestPlist:
    def test_runs_by_interval_not_wall_clock(self, home):
        """本机时区与美东的差随夏令时变：写死钟点的 plist 每年要重新生成两次，忘了就整季错位。"""
        doc = plistlib.loads(AS.render_plist(python="/opt/py311/bin/python3", repo="/x/alpha-hive-prod"))
        assert doc["StartInterval"] == AS.TICK_SEC == 600 and "StartCalendarInterval" not in doc
        assert doc["ProgramArguments"] == ["/opt/py311/bin/python3", "-m", "alphabot.autostart", "--tick"]
        assert doc["WorkingDirectory"] == "/x/alpha-hive-prod" and doc["Label"] == AS.LABEL
        assert doc["AbandonProcessGroup"] is True and doc["RunAtLoad"] is True
        assert "ProcessType" not in doc, "后台类型可能连坐到起出来的服务进程（限速）"
        assert doc["StandardOutPath"] == doc["StandardErrorPath"] == str(home / "Library/Logs/Alpha Bot/autostart.log")

    def test_no_proxy_variables(self, home):
        """出站方式由服务启动时自己探（与双击同一条路）；plist 里写死代理 ⇒ 代理没开那天整个服务连不上网。"""
        env = plistlib.loads(AS.render_plist(python="/p", repo="/r"))["EnvironmentVariables"]
        assert not [k for k in env if "proxy" in k.lower()]
        assert env["PATH"].startswith("/usr/local/bin:")


class FakeLaunchctl:
    def __init__(self, bootstrap_rc=0):
        self.calls, self.is_loaded, self.bootstrap_rc = [], False, bootstrap_rc

    def __call__(self, cmd, **kw):
        self.calls.append(cmd[1:])
        verb = cmd[1]
        rc = 0
        if verb == "bootstrap":
            rc = self.bootstrap_rc
            self.is_loaded = rc == 0
        elif verb == "bootout":
            rc, self.is_loaded = (0 if self.is_loaded else 3), False
        elif verb == "print":
            rc = 0 if self.is_loaded else 113
        return subprocess.CompletedProcess(cmd, rc, "", "测试：失败" if rc else "")


class TestInstall:
    def test_install_writes_plist_and_bootstraps(self, home, tmp_path, capsys):
        repo = tmp_path / "alpha-hive-prod"
        repo.mkdir()
        lc = FakeLaunchctl()
        assert AS.install(python="/opt/py311/bin/python3", repo=repo, run=lc) == 0
        doc = plistlib.loads(AS.plist_path().read_bytes())
        assert doc["WorkingDirectory"] == str(repo.resolve())
        assert [c[0] for c in lc.calls] == ["bootout", "print", "bootstrap", "print"]
        assert AS.status()["installed"] is True
        assert AS.uninstall(run=lc) == 0 and not AS.plist_path().exists() and AS.status()["installed"] is False

    @pytest.mark.parametrize("sub", ["Desktop", "Documents"])
    def test_tcc_protected_repo_is_refused_before_touching_launchd(self, home, sub, capsys):
        repo = home / sub / "Alpha Hive"
        repo.mkdir(parents=True)
        lc = FakeLaunchctl()
        assert AS.install(python="/opt/py311/bin/python3", repo=repo, run=lc) == 2
        assert lc.calls == [] and not AS.plist_path().exists()
        assert "alpha-hive-prod" in capsys.readouterr().err

    def test_relative_python_is_refused(self, home, tmp_path):
        lc = FakeLaunchctl()
        assert AS.install(python="python3", repo=tmp_path, run=lc) == 2 and lc.calls == []

    def test_bootstrap_failure_is_reported(self, home, tmp_path, capsys):
        assert AS.install(python="/p", repo=tmp_path, run=FakeLaunchctl(bootstrap_rc=5)) == 1
        assert "没成功" in capsys.readouterr().err

    def test_waits_for_bootout_to_finish_before_bootstrap(self, home, tmp_path):
        """bootout 返回时任务可能还在收尾：不等就 bootstrap 会失败。假 launchctl 让它多挂两次 print。"""
        class Slow(FakeLaunchctl):
            lingering = 2

            def __call__(self, cmd, **kw):
                if cmd[1] == "bootout":
                    self.calls.append(cmd[1:])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[1] == "print" and self.lingering > 0 and not any(c[0] == "bootstrap" for c in self.calls):
                    self.lingering -= 1
                    self.calls.append(cmd[1:])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return super().__call__(cmd, **kw)
        lc, naps = Slow(), []
        assert AS.install(python="/opt/py311/bin/python3", repo=tmp_path, run=lc, sleep=naps.append) == 0
        verbs = [c[0] for c in lc.calls]
        assert verbs.index("bootstrap") > 3 and verbs[:4] == ["bootout", "print", "print", "print"] and len(naps) == 2

    def test_uninstall_that_never_unloads_is_reported(self, home, capsys):
        class Stuck(FakeLaunchctl):
            def __call__(self, cmd, **kw):
                self.calls.append(cmd[1:])
                return subprocess.CompletedProcess(cmd, 0, "", "")          # print 永远成功 = 一直登记着
        assert AS.uninstall(run=Stuck(), sleep=lambda s: None) == 1
        assert "还登记在 launchd" in capsys.readouterr().err

    def test_status_reads_last_outcome(self, monkeypatch, data_root):
        assert AS.status() == {"installed": False, "last": None, "lead_min": 15, "tick_min": 10}
        World(monkeypatch, state="alphabot").tick(at(TRADING, "10:00"))
        assert AS.status()["last"]["outcome"] == "running"
        AS.state_path().write_text("坏", encoding="utf-8")
        assert AS.status()["last"] is None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestServerReports:
    def _client(self, **kw):
        from starlette.testclient import TestClient
        from alphabot import synthetic as syn
        from alphabot.server import create_app
        from alphabot.service import AlphaBotService
        svc = AlphaBotService(fetch_fn=syn.demo_fetch, demo=True)
        return TestClient(create_app(svc, **kw), base_url="http://127.0.0.1:8765")

    def test_ping_and_meta_carry_the_origin(self, home):
        c = self._client(autostart=True)
        ping = c.get("/api/ping").json()
        assert ping["autostart"] is True and ping["busy"] is False and ping["from_app"] is False
        a = c.get("/api/meta").json()["autostart"]
        assert a["origin"] is True and a["installed"] is False and a["last"] is None
        assert self._client().get("/api/ping").json()["autostart"] is False

    def test_busy_follows_paid_calls_in_flight(self, home):
        # 对话引擎与核对器由测试自己建再注入：核对 /api/ping 读的就是它们的 busy()
        from alphabot.chat import ChatEngine
        from alphabot.thesis_claude import ThesisClaude
        from alphabot import synthetic as syn
        from alphabot.server import create_app
        from alphabot.service import AlphaBotService
        from starlette.testclient import TestClient
        svc = AlphaBotService(fetch_fn=syn.demo_fetch, demo=True)
        chat = ChatEngine(svc)
        tc = ThesisClaude(svc, chat, conditions_fn=svc.thesis_manual, dates_fn=svc.compare_dates)
        c = TestClient(create_app(svc, chat=chat, thesis_claude=tc), base_url="http://127.0.0.1:8765")
        assert c.get("/api/ping").json()["busy"] is False
        chat._inflight = 0.5
        assert c.get("/api/ping").json()["busy"] is True
        chat._inflight = 0.1 + 0.2 - 0.1 - 0.2          # 浮点残渣不算在途
        assert c.get("/api/ping").json()["busy"] is False
        tc._running["NVDA"] = {"done": 0}
        assert c.get("/api/ping").json()["busy"] is True

    def test_flag_reaches_a_real_process(self, home):
        """真起一个演示服务（合成数据、不出网）：`spawn_server(origin="--autostart")` → 进程 → `/api/ping`。"""
        port = _free_port()
        proc, log = LA.spawn_server({"demo": True}, port, python=sys.executable, origin="--autostart")
        try:
            info = LA.wait_ready(proc, port, log)["info"]
            assert info["autostart"] is True and info["from_app"] is False
            assert LA.stop_running(port) is True
            proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
