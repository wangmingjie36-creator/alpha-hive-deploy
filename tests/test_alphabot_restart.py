"""Alpha Bot 原地重启（`/api/restart`，v0.45.845）的守卫。

每组回答一句「谁会红」：
  · 真进程（`TestRealProcess`）：真起一个演示服务（合成数据、不出网），点重启——进程号不变、`boot` 变了，
    **重启全程端口从没空过**（窗口那边「服务还在不在」只认端口空了；空一下窗口就被关、关完还会把新服务停掉）；
    重启后照样停得掉；连着重启两次也行（第二次用的是继承来的套接字）。
  · 参数（`TestRestartArgv` / `TestExecRestart`）：新进程沿用原参数，只去掉 `--open` 与上一次的 `--inherit-fd`；
    用**启动时的环境**（探代理之前那份）——带着探过的代理变量重启就不会重新探。
  · 接口（`TestEndpoint`）：写请求头照样要；没接开关 ⇒ 400；有付费调用在途 ⇒ 409 且**不**重启；
    `/api/meta` / `/api/ping` 报 `can_restart` 与 `boot`。
  · 页面（`TestPage`）：按钮只在服务报 `can_restart` 时出现；认「新进程」靠 `boot` 变了（进程号不变，不能靠它）。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from alphabot import __main__ as MAIN, launcher as LA

REPO = Path(__file__).resolve().parent.parent


class TestRestartArgv:
    @pytest.mark.parametrize("argv,want", [
        (["--port", "8765", "--from-app"], ["--port", "8765", "--from-app", "--inherit-fd", "7"]),
        (["--open", "--port", "8765"], ["--port", "8765", "--inherit-fd", "7"]),
        (["--port", "8765", "--inherit-fd", "5", "--autostart"], ["--port", "8765", "--autostart", "--inherit-fd", "7"]),
        (["--inherit-fd=5", "--demo"], ["--demo", "--inherit-fd", "7"]),
        ([], ["--inherit-fd", "7"]),
    ])
    def test_keeps_everything_but_open_and_the_old_fd(self, argv, want):
        assert MAIN.restart_argv(argv, 7) == want

    def test_result_parses_back_to_the_same_service(self):
        """沿用的参数里 `--no-poll` / `--demo` / `--from-app` 丢一个，重启后就成了另一种服务。"""
        argv = ["--port", "8791", "--no-poll", "--demo", "--from-app", "--autostart", "--open"]
        out = MAIN.restart_argv(argv, 9)
        for flag in ("--no-poll", "--demo", "--from-app", "--autostart"):
            assert flag in out
        assert out[out.index("--port") + 1] == "8791" and "--open" not in out


class TestExecRestart:
    def test_uses_startup_environment_and_keeps_the_socket_inheritable(self):
        seen = {}
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            fd = s.fileno()
            os.set_inheritable(fd, False)
            env0 = {"HOME": "/h", "MARK": "startup"}
            MAIN.exec_restart(["--port", "1"], fd, env0, python="/opt/py311/bin/python3",
                              execve=lambda path, args, env: seen.update(path=path, args=args, env=env,
                                                                         inheritable=os.get_inheritable(fd)))
            assert seen["inheritable"] is True, "不可继承的话 exec 之后套接字就关了，端口会空一下"
        assert seen["path"] == "/opt/py311/bin/python3"
        assert seen["args"] == ["/opt/py311/bin/python3", "-m", "alphabot", "--port", "1", "--inherit-fd", str(fd)]
        assert seen["env"] is env0

    def test_main_snapshots_environment_before_probing_the_proxy(self):
        """`env0` 必须在 `outbound.configure`（会往 os.environ 写代理变量）之前取。"""
        src = (REPO / "alphabot" / "__main__.py").read_text(encoding="utf-8")
        body = src[src.index("def main("):]
        assert body.index("env0 = dict(os.environ)") < body.index("ob.configure()")
        assert "exec_restart(argv, keep, env0)" in body


class TestStopBeatsRestart:
    def test_stop_after_restart_cancels_the_restart(self):
        """重启已发起、旧进程还在收尾时又来了停止：答了「正在停止」就得真停，不能转头把自己重新起起来。"""
        how = MAIN.Exit()
        how.ask_restart()
        assert how.restart is True
        how.ask_stop()
        assert how.restart is False

    def test_restart_after_stop_is_ignored(self):
        how = MAIN.Exit()
        how.ask_stop()
        how.ask_restart()
        assert how.restart is False

    def test_main_routes_both_hooks_through_it(self):
        src = (REPO / "alphabot" / "__main__.py").read_text(encoding="utf-8")
        assert "how.ask_stop()" in src and "how.ask_restart()" in src and "if not how.restart:" in src


class TestDrainPoller:
    def test_waits_for_the_polling_thread_with_a_bound(self):
        class Th:
            joined = None

            def join(self, timeout):
                Th.joined = timeout

        class Poller:
            _thread = Th()
        MAIN.drain_poller(Poller())
        assert Th.joined == MAIN.RESTART_JOIN_SEC == 30.0

    def test_no_poller_or_never_started_is_fine(self):
        MAIN.drain_poller(None)

        class Poller:
            _thread = None
        MAIN.drain_poller(Poller())


class TestEndpoint:
    def _app(self, **kw):
        from starlette.testclient import TestClient
        from alphabot import synthetic as syn
        from alphabot.chat import ChatEngine
        from alphabot.server import create_app
        from alphabot.service import AlphaBotService
        from alphabot.thesis_claude import ThesisClaude
        svc = AlphaBotService(fetch_fn=syn.demo_fetch, demo=True)
        chat = ChatEngine(svc)
        tc = ThesisClaude(svc, chat, conditions_fn=svc.thesis_manual, dates_fn=svc.compare_dates)
        c = TestClient(create_app(svc, chat=chat, thesis_claude=tc, **kw), base_url="http://127.0.0.1:8765")
        return c, chat, tc

    def test_requires_header_and_calls_hook_once(self):
        calls = []
        c, _, _ = self._app(on_restart=lambda: calls.append(1))
        assert c.post("/api/restart").status_code == 403 and calls == []
        r = c.post("/api/restart", headers={"X-AlphaBot": "1"})
        assert r.status_code == 200 and r.json()["restarting"] is True and calls == [1]

    def test_without_hook_is_refused_and_hidden(self):
        c, _, _ = self._app()
        assert c.post("/api/restart", headers={"X-AlphaBot": "1"}).status_code == 400
        assert c.get("/api/meta").json()["can_restart"] is False
        assert c.get("/api/ping").json()["can_restart"] is False

    def test_paid_call_in_flight_blocks_restart(self):
        calls = []
        c, chat, tc = self._app(on_restart=lambda: calls.append(1))
        chat._inflight = 0.4
        r = c.post("/api/restart", headers={"X-AlphaBot": "1"})
        assert r.status_code == 409 and "付费" in r.json()["error"] and calls == []
        chat._inflight = 0.0
        tc._running["NVDA"] = {"done": 0}
        assert c.post("/api/restart", headers={"X-AlphaBot": "1"}).status_code == 409 and calls == []
        tc._running.clear()
        assert c.post("/api/restart", headers={"X-AlphaBot": "1"}).status_code == 200 and calls == [1]

    def test_no_new_paid_calls_once_restart_is_under_way(self):
        """重启已发起、进程还在收尾：再接付费调用 = 花了钱拿不到结果（核对在后台线程里跑，收尾不等它）。"""
        c, _, _ = self._app(on_restart=lambda: None)
        hdr = {"X-AlphaBot": "1"}
        assert c.post("/api/chat", headers=hdr, json={"message": "x"}).status_code != 503
        assert c.post("/api/restart", headers=hdr).status_code == 200
        for path, body in (("/api/chat", {"message": "x"}), ("/api/thesis-claude/NVDA", {"confirm": True})):
            r = c.post(path, headers=hdr, json=body)
            assert r.status_code == 503 and "重启" in r.json()["error"], path
        assert c.get("/api/chat").status_code == 200, "只挡花钱的写请求，读状态照常"

    def test_boot_is_stable_within_a_process_and_reported_in_both(self):
        c, _, _ = self._app(on_restart=lambda: None)
        a, b = c.get("/api/ping").json(), c.get("/api/ping").json()
        assert a["boot"] == b["boot"] == c.get("/api/meta").json()["boot"] and a["can_restart"] is True
        c2, _, _ = self._app(on_restart=lambda: None)
        assert c2.get("/api/ping").json()["boot"] != a["boot"], "同一个进程号下两次启动也得分得开"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _post(port: int, path: str) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"", method="POST", headers={"X-AlphaBot": "1"})
    with opener.open(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


class TestRealProcess:
    def _restart_and_watch(self, port: int, before: dict) -> tuple:
        assert _post(port, "/api/restart")["restarting"] is True
        states, deadline = [], time.monotonic() + 90
        while time.monotonic() < deadline:
            p = LA.probe(port, timeout=1.0)
            states.append(p["state"])
            if p["state"] == "alphabot" and p["info"].get("boot") != before["boot"]:
                return p["info"], states
            time.sleep(0.02)
        raise AssertionError(f"90 秒没等到新进程；见到的端口状态 {sorted(set(states))}")

    def test_restart_keeps_pid_and_never_frees_the_port(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))            # 演示服务的状态目录用 mkdtemp、从不清：圈在 tmp 里
        port = _free_port()
        proc = subprocess.Popen([sys.executable, "-m", "alphabot", "--demo", "--port", str(port), "--from-app"],
                                cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        try:
            first = LA.wait_ready(proc, port, Path(os.devnull))["info"]
            assert first["pid"] == proc.pid and first["can_restart"] is True
            second, states = self._restart_and_watch(port, first)
            assert second["pid"] == first["pid"] == proc.pid, "进程号变了 = 不是原地重启（启动器手里的进程就成了孤儿）"
            assert "free" not in states, "端口空过：窗口会被关掉，关窗还会把新起的服务停掉"
            assert second["from_app"] is True and second["demo"] is True, "原参数没带过去"
            third, states = self._restart_and_watch(port, second)     # 第二次：用的是继承来的套接字
            assert third["pid"] == proc.pid and "free" not in states and third["boot"] not in (first["boot"], second["boot"])
            assert LA.stop_running(port) is True
            assert proc.wait(timeout=30) == 0
            assert LA.probe(port, timeout=1.0)["state"] == "free", "停止后端口要真的放开（留着的那份副本没关就放不开）"
            err = proc.stderr.read()
            assert err.count("原地重启") == 2
            assert err.count(time.strftime("=== %Y-%m-%d")) == 2, "重启那行要带日期（按天切 server.log 靠它）"
        finally:
            if proc.poll() is None:
                proc.kill()


class _UI:
    """没有原生窗口 ⇒ 走「开浏览器」那条路；记下弹了什么。"""

    def __init__(self):
        self.calls = []

    def window_unavailable(self):
        return "测试：无原生窗口"

    def open_url(self, url):
        self.calls.append(("open", url))

    def notice(self, message):
        self.calls.append(("notice", message))


class TestLauncherToleratesARestartingServer:
    """原地重启的那几秒端口有人听、没人答。这时双击 .app，原先会弹「端口被别的程序占着」。"""

    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        h = tmp_path / "home"
        h.mkdir()
        monkeypatch.setenv("HOME", str(h))
        return h

    def test_probe_tells_silence_from_a_foreign_answer(self):
        with socket.socket() as silent:                       # 有人听、从不应答
            silent.bind(("127.0.0.1", 0))
            silent.listen(5)
            r = LA.probe(silent.getsockname()[1], timeout=0.3)
            assert r["state"] == "other" and r["timeout"] is True, r
        assert "timeout" not in LA.probe(_free_port(), timeout=0.3)      # 端口空：free，不带这个键
        import http.server
        import threading

        class NotUs(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"hello")

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), NotUs)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = LA.probe(srv.server_address[1], timeout=2.0)
            assert r["state"] == "other" and r["timeout"] is False, r
        finally:
            srv.shutdown()
            srv.server_close()

    def _run(self, monkeypatch, answers):
        seq, naps = list(answers), []
        monkeypatch.setattr(LA, "probe", lambda port=8765, timeout=2.0: seq.pop(0) if len(seq) > 1 else seq[0])
        monkeypatch.setattr(LA.time, "sleep", naps.append)
        ui = _UI()
        return ui, naps, (lambda: LA.run(ui, port=8765))

    def test_silent_then_alive_opens_the_page_instead_of_an_error(self, home, monkeypatch):
        busy = {"state": "other", "detail": "timed out", "timeout": True}
        alive = {"state": "alphabot", "info": {"app": "alphabot", "version": "t", "from_app": True}}
        ui, naps, go = self._run(monkeypatch, [busy, busy, alive])
        assert go() == 0 and ("open", "http://127.0.0.1:8765/") in ui.calls
        assert naps == [LA.BUSY_RETRY_SEC, LA.BUSY_RETRY_SEC]

    def test_a_foreign_program_is_reported_at_once(self, home, monkeypatch):
        ui, naps, go = self._run(monkeypatch, [{"state": "other", "detail": "HTTP 404", "timeout": False}])
        with pytest.raises(LA.LauncherError, match="被别的程序占着"):
            go()
        assert naps == [], "答了但不是 Alpha Bot：不该让人白等"

    def test_silence_that_never_ends_is_still_reported(self, home, monkeypatch):
        ui, naps, go = self._run(monkeypatch, [{"state": "other", "detail": "timed out", "timeout": True}])
        with pytest.raises(LA.LauncherError, match="被别的程序占着"):
            go()
        assert len(naps) == LA.BUSY_RETRIES


class TestPage:
    def test_button_is_gated_and_new_process_is_recognised_by_boot(self):
        js = (REPO / "alphabot" / "static" / "app.js").read_text(encoding="utf-8")
        assert "meta?.can_restart ? h(\"button\"" in js, "服务不认识重启接口时不许出现按钮"
        assert "p.boot !== before" in js and "p.pid" not in js, "原地重启进程号不变，只能靠 boot 认新进程"
        assert "\"/api/restart\", { method: \"POST\" }" in js
        assert "AbortSignal.timeout(" in js and "Date.now() < deadline" in js, "询问不设时限 ⇒ 新进程卡住时永远等不出「没等到」"
