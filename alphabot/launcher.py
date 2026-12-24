"""Alpha Bot.app 双击后跑的就是这里：`/usr/local/bin/python3 -m alphabot.launcher [--reset]`。

流程（每一步失败都弹窗说清楚，并写 `~/Library/Logs/Alpha Bot/launcher.log`——「谁会红」：弹窗 + 日志）：
  1. 探测端口：已经是 Alpha Bot ⇒ 直接开浏览器，不重复起服务；被别的程序占着 ⇒ 弹窗，退出。
  2. 定数据根：读 `~/Library/Application Support/Alpha Bot/launcher.json` 的 `alpha_hive_home`；
     没有（首次启动）或目录不存在 ⇒ 弹窗让用户选一次目录（或本次用演示模式），选了才写回配置。
     GUI 程序拿不到 shell 里 export 的 `ALPHA_HIVE_HOME`，所以这一步不能省——省了就退回缺省数据根
     `~/alpha-hive-data`（v0.45.422；之前是代码目录），用户的数据根若不在那里就会静默读错目录。
  3. 后台起 `python -m alphabot`（脱离启动器进程组，启动器退出后服务继续跑），日志进 `server.log`；
     等 `/api/ping` 应答（服务进程先死了 ⇒ 弹窗附日志尾巴，不干等到超时）。
  4. 开原生窗口（pywebview，`alphabot.window`）；pywebview 不可用或给了 `--browser` ⇒ 开浏览器（原因进日志）。
     窗口只开一个：已有窗口 ⇒ 把它调到前面，不再开第二个。关窗（或 ⌘Q）⇒ 停掉**由 .app 起的**服务；
     终端里起的服务（没有 `--from-app`）关窗不停。页面「停止服务」⇒ 服务停、窗口随之自动关。
     停止服务另有 `--stop`。

启动器自己的配置 / 日志在 `~/Library`（按调用时的 `$HOME` 求值），与 Alpha Hive 数据根无关：
数据根恰恰是它要去选的东西。
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Tuple

APP_NAME = "Alpha Bot"
DEFAULT_PORT = 8765
HOST = "127.0.0.1"
READY_TIMEOUT_SEC = 90.0
SERVER_LOG_MAX_BYTES = 5 * 1024 * 1024
#: 「启动壳过时」提醒延后几秒弹（等窗口先开，见 `MacUI.notice`）
NOTICE_DELAY_SEC = 3
#: 双击时端口有人听却没应答：隔几秒再探、最多几次（合计约半分钟）才报「被别的程序占着」
BUSY_RETRIES, BUSY_RETRY_SEC, BUSY_PROBE_TIMEOUT_SEC = 4, 3.0, 5.0


class LauncherError(Exception):
    """要弹给用户看的失败（消息就是弹窗正文）。"""


# ── 路径（调用时求值：测试改 HOME 即隔离）────────────────────────────────

def support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / APP_NAME


def log_dir() -> Path:
    return Path.home() / "Library" / "Logs" / APP_NAME


def config_path() -> Path:
    return support_dir() / "launcher.json"


def installed_app() -> Path:
    """生成器缺省装到的位置（`macos_app` 的缺省 `--dest`）。装到别处的不核对（照样能用，只是没有过时提醒）。"""
    return Path.home() / "Applications" / f"{APP_NAME}.app"


def _shell_drift_seen_path() -> Path:
    return support_dir() / "shell_drift_seen.json"


def _repo_root() -> Path:
    # 代码锚点（要的就是「代码在哪」），`__file__` 才对；放函数里，不在 import 期冻结
    return Path(__file__).resolve().parent.parent


# ── 配置 ────────────────────────────────────────────────────────────────

#: 决定「双击用哪份数据」的键（见 `config_state`）：`--reset`、生成器 `--home` 改写数据根时一起处理，漏一个就重置不干净
RESET_KEYS = ("alpha_hive_home", "demo")


def load_config() -> dict:
    p = config_path()
    if not p.exists():
        return {}
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # 不回退成空配置：那会让用户莫名其妙又被问一遍目录，而坏文件还在
        raise LauncherError(f"启动器配置读不了：{p}\n{exc}\n\n删掉该文件后重新打开 Alpha Bot 即可重新选择数据目录。")
    if not isinstance(cfg, dict):
        raise LauncherError(f"启动器配置格式不对（应为 JSON 对象）：{p}")
    return cfg


def save_config(cfg: dict) -> Path:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


# ── 探测 ────────────────────────────────────────────────────────────────

def _get_json(url: str, timeout: float):
    # 不走代理：用户环境里的 http_proxy 会把回环请求也送去代理
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def probe(port: int = DEFAULT_PORT, timeout: float = 2.0) -> dict:
    """`{"state": "free" | "alphabot" | "other", "info": ..., "detail": ...}`。"""
    base = f"http://{HOST}:{port}"
    try:
        info = _get_json(base + "/api/ping", timeout)
        if isinstance(info, dict) and info.get("app") == "alphabot":
            return {"state": "alphabot", "info": info}
        return {"state": "other", "detail": "端口有应答，但不是 Alpha Bot"}
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # 0.45.388 的服务没有 /api/ping：认 /api/meta（它停不了，只能开页面）
            try:
                meta = _get_json(base + "/api/meta", timeout)
                if isinstance(meta, dict) and meta.get("app") == "Alpha Bot":
                    return {"state": "alphabot", "info": {"app": "alphabot", "version": meta.get("version"),
                                                          "demo": meta.get("demo"), "can_shutdown": False}}
            except Exception:  # noqa: BLE001 —— 认不出来就按「别的程序」报，下面有明确文案
                pass
        return {"state": "other", "detail": f"HTTP {exc.code}"}
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ConnectionRefusedError):
            return {"state": "free"}
        return {"state": "other", "detail": str(reason), "timeout": isinstance(reason, TimeoutError)}
    except ConnectionRefusedError:
        return {"state": "free"}
    except (TimeoutError, OSError, ValueError, http.client.HTTPException) as exc:
        # HTTPException（如 BadStatusLine）不是 OSError：端口上是个不说 HTTP 的服务时就是它
        return {"state": "other", "detail": f"{type(exc).__name__}: {exc}", "timeout": isinstance(exc, TimeoutError)}


# ── 弹窗 / 浏览器（macOS 走 osascript；测试注入假的）────────────────────────

class MacUI:
    """全部文本经 argv 传给 AppleScript，不拼进脚本源码（路径里的引号 / 反斜杠不会破坏脚本）。"""

    def _osa(self, lines, *argv) -> Optional[str]:
        cmd = ["/usr/bin/osascript"]
        # activate：osascript 是后台进程，不先激活的话对话框常压在别的窗口后面，看着像「双击没反应」
        for ln in ["on run argv", "activate", *lines, "end run"]:
            cmd += ["-e", ln]
        r = subprocess.run(cmd + [str(a) for a in argv], capture_output=True, text=True)
        if r.returncode != 0:          # 用户点了取消（-128）或关掉了对话框
            return None
        return r.stdout.strip()

    def alert(self, message: str) -> None:
        self._osa(['display alert "Alpha Bot" message (item 1 of argv) as critical'], message)

    def ask(self, message: str, buttons, default: str) -> Optional[str]:
        """按钮最多 3 个；返回被点的按钮文字，取消 / 关窗 ⇒ None。"""
        refs = ", ".join(f"item {i + 2} of argv" for i in range(len(buttons)))
        di = buttons.index(default) + 2
        out = self._osa([f'set r to display dialog (item 1 of argv) with title "Alpha Bot" '
                         f'buttons {{{refs}}} default button (item {di} of argv) with icon note',
                         'return button returned of r'], message, *buttons)
        return out or None

    def choose_folder(self, prompt: str) -> Optional[str]:
        out = self._osa(['POSIX path of (choose folder with prompt (item 1 of argv) '
                         'default location (path to home folder))'], prompt)
        return out or None

    def notice(self, message: str) -> None:
        """不挡启动的提醒（v0.45.487）：起一个独立的 osascript 就走，不等用户点。

        先 `delay` 几秒再 `activate`：启动器接着要开窗口，提醒若立刻弹出，会被随后打开的窗口压在后面、看着像没弹。
        """
        cmd = ["/usr/bin/osascript"]
        for ln in ["on run argv", f"delay {NOTICE_DELAY_SEC}", "activate",
                   'display alert "Alpha Bot" message (item 1 of argv) as informational', "end run"]:
            cmd += ["-e", ln]
        subprocess.Popen(cmd + [message], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)

    def open_url(self, url: str) -> None:
        subprocess.run(["/usr/bin/open", url], check=False)

    def window_unavailable(self) -> Optional[str]:
        from alphabot import window
        return window.unavailable_reason()

    def show_window(self, url: str, is_alive, on_quit) -> None:
        from alphabot import window
        window.run_window(url, is_alive, on_quit)

    def activate(self, pid: int) -> bool:
        try:
            from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            return bool(app is not None and app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps))
        except Exception:  # noqa: BLE001 —— 调不到前面就当没有，由调用方另开一个窗口
            return False


# ── 数据根 ──────────────────────────────────────────────────────────────

CHOOSE, DEMO, CANCEL = "选择数据目录…", "演示模式", "取消"


def config_state(cfg: dict) -> Tuple[str, Optional[str]]:
    """双击时启动器会怎么对待这份配置 ⇒ (状态, 数据根)。**唯一一份判断**：`resolve_mode` 与 .app 生成器的
    提示（`macos_app.main`）都读它——v0.45.436 生成器自己只看 `alpha_hive_home`，与这里「demo 优先、目录得在」
    对不上，提示说「沿用 X」双击却要重选（v0.45.439）。

    `demo`：直接演示模式（配置里 `demo: true`，只有手改会出现）/ `home`：直接用该数据根 /
    `stale`：配置了但目录不在，会问 / `first`：没配置，会问。
    """
    if cfg.get("demo") is True:
        return "demo", None
    home = cfg.get("alpha_hive_home")
    if home and Path(home).is_dir():
        return "home", str(Path(home))
    if home:
        return "stale", str(home)
    return "first", None


def resolve_mode(cfg: dict, ui) -> Optional[dict]:
    """→ `{"demo": True}` / `{"demo": False, "home": 路径}`；用户取消 ⇒ None。选了新目录会写回配置。"""
    state, home = config_state(cfg)
    if state == "demo":
        return {"demo": True}
    if state == "home":
        return {"demo": False, "home": home}
    if state == "stale":
        msg = (f"配置里的 Alpha Hive 数据根不存在了：\n{home}\n\n"
               "重新选择数据目录（与编排器 / MCP 用的 ALPHA_HIVE_HOME 同一个），或本次用演示模式。")
    else:
        msg = ("首次启动：请选择 Alpha Hive 数据根目录（与编排器 / MCP 用的 ALPHA_HIVE_HOME 同一个）。"
               "\n\n只选一次，之后记住。也可以先用演示模式（合成数据）看看。")
    while True:
        choice = ui.ask(msg, [CANCEL, DEMO, CHOOSE], CHOOSE)
        if choice == DEMO:
            return {"demo": True}
        if choice != CHOOSE:
            return None
        picked = ui.choose_folder("选择 Alpha Hive 数据根（ALPHA_HIVE_HOME）")
        if not picked:
            continue
        picked = str(Path(picked).expanduser())      # 规整尾斜杠等（osascript 的 POSIX path 带 /）
        # 不在这里核对目录内容：卖权账本目录名只许卖权模块提及（tests/test_sell_strike_integration.py 火墙）；
        # 选错了，页面的账本 / 结果页会显示账本不存在，`--reset` 后重选
        save_config({**cfg, "alpha_hive_home": picked})
        return {"demo": False, "home": picked}


# ── 起服务 ──────────────────────────────────────────────────────────────

def _open_server_log() -> tuple:
    d = log_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / "server.log"
    if p.exists() and p.stat().st_size > SERVER_LOG_MAX_BYTES:
        os.replace(p, p.with_name("server.log.1"))
    return p, open(p, "ab")


def _tail(p: Path, n: int = 12) -> str:
    try:
        return "\n".join(p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return "（日志读不到）"


def spawn_server(mode: dict, port: int, *, python: Optional[str] = None, origin: str = "--from-app") -> tuple:
    """`origin`：`--from-app`（双击起的，关窗即停）/ `--autostart`（`alphabot.autostart` 起的，关窗不停，v0.45.844）。"""
    cmd = ([python or sys.executable, "-m", "alphabot", "--port", str(port), origin]
           + (["--demo"] if mode["demo"] else []))
    env = dict(os.environ)
    env["PATH"] = "/usr/local/bin:" + env.get("PATH", "")      # 子进程再 spawn python 也走 3.11（CLAUDE.md）
    env["PYTHONUNBUFFERED"] = "1"
    if not mode["demo"]:
        env["ALPHA_HIVE_HOME"] = mode["home"]
    log_path, fh = _open_server_log()
    with fh:
        fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动：{' '.join(cmd)}"
                 f"{'' if mode['demo'] else '  ALPHA_HIVE_HOME=' + mode['home']}\n".encode("utf-8"))
        fh.flush()
        proc = subprocess.Popen(cmd, cwd=str(_repo_root()), env=env, stdin=subprocess.DEVNULL,
                                stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
    return proc, log_path


def wait_ready(proc, port: int, log_path: Path, timeout: float = READY_TIMEOUT_SEC) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        p = probe(port, timeout=1.0)
        if p["state"] == "alphabot":           # 先看端口：双击两次时另一份可能已经起来了
            return p
        rc = proc.poll()
        if rc is not None:
            raise LauncherError(f"Alpha Bot 服务启动失败（退出码 {rc}）。\n\n日志 {log_path} 末尾：\n{_tail(log_path)}")
        time.sleep(0.3)
    raise LauncherError(f"等了 {int(timeout)} 秒服务还没应答（进程 {proc.pid} 仍在跑）。\n\n日志：{log_path}\n{_tail(log_path)}")


def stop_running(port: int) -> bool:
    """`--stop`：经 `/api/shutdown` 停掉本机 Alpha Bot；没在跑 ⇒ False。"""
    p = probe(port)
    if p["state"] != "alphabot":
        return False
    if not p["info"].get("can_shutdown"):
        raise LauncherError(f"端口 {port} 上的 Alpha Bot（{p['info'].get('version')}）不支持远程停止——"
                            "它是从终端起的旧版本，去那个终端 Ctrl-C。")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://{HOST}:{port}/api/shutdown", data=b"", method="POST",
                                 headers={"X-AlphaBot": "1"})
    try:
        with opener.open(req, timeout=5):
            pass
    except (OSError, http.client.HTTPException) as exc:      # HTTPError / URLError 都是 OSError
        raise LauncherError(f"停止请求失败：{exc}")
    return True


# ── 窗口 ────────────────────────────────────────────────────────────────

def _window_pid_path() -> Path:
    return support_dir() / "window.pid"


def window_owner() -> Optional[int]:
    """正开着 Alpha Bot 窗口的启动器进程 pid；没有 / 已退出 / pid 被别的进程复用 ⇒ None。"""
    try:
        pid = int(_window_pid_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if pid == os.getpid():
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    # v0.45.573：用 pgrep（非 setuid）。测试会话的内核写沙箱里 exec 不了 setuid 的 /bin/ps；pgrep -f 在内部按**完整**
    # 命令行匹配、只输出 pid，也就没有 v0.45.412 那次「ps 管道输出被 COLUMNS 截断、标记被挤出去」的问题。
    r = subprocess.run(["/usr/bin/pgrep", "-f", r"alphabot\.launcher"], capture_output=True, text=True)
    return pid if str(pid) in r.stdout.split() else None


def _native_window(ui, browser: bool) -> bool:
    if browser:
        return False
    reason = ui.window_unavailable()
    if reason:
        _log(f"原生窗口不可用（{reason}）⇒ 用浏览器打开")
        return False
    return True


def _present(ui, url: str, port: int, *, use_window: bool, stop_on_close: bool,
             drift: Optional[dict] = None) -> int:
    announce_app_shell(ui, drift)            # 启动已成功、马上交出窗口 / 页面（原生窗口在本进程里阻塞到关窗，不能放在后面）
    if not use_window:
        ui.open_url(url)
        return 0
    pid_path = _window_pid_path()
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    done = []

    def after_close() -> None:
        """关窗后正常返回、⌘Q（进程随即 exit，只走得到 willTerminate 回调）两条路都到这里；只做一次。"""
        if done:
            return
        done.append(1)
        try:
            if pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
        if not stop_on_close:
            _log("窗口已关；服务不带 --from-app（终端、开盘前自动启动或旧版启动器起的），留着")
            return
        _log("窗口已关 ⇒ 停服务" if stop_running(port) else "窗口已关；服务已经不在了")

    # 「服务没了」只认端口空了：超时 / 忙不算——否则服务一忙窗口就被关，关完还停不掉它
    is_alive = lambda: probe(port, timeout=1.0)["state"] != "free"  # noqa: E731
    try:
        ui.show_window(url, is_alive, after_close)
    except Exception:  # noqa: BLE001 —— 窗口起不来不能让刚起的服务成孤儿：退回浏览器，服务留着
        _log(f"原生窗口出错，退回浏览器：\n{traceback.format_exc()}")
        done.append(1)
        try:
            pid_path.unlink()
        except OSError:
            pass
        ui.open_url(url)
        return 0
    after_close()
    return 0


# ── 启动壳是否过时（v0.45.487）──────────────────────────────────────────

def check_app_shell() -> Optional[dict]:
    """已装 .app 的启动壳与「本代码现在会生成的」不一致、且这处差异还没提醒过 ⇒ 要弹的提醒 `{message, fingerprint,
    parts}`；否则 None。**只算、不弹**：弹在启动成功、交出窗口 / 页面那一刻（`announce_app_shell`，v0.45.498）。

    壳在生成那一刻写死、不随代码目录更新：代码一改壳，就得有人记得 `make -C ~/alpha-hive-prod alphabot-app`
    （v0.45.436~461 每次都要）。本检查跑在启动器里——启动器在代码目录里、随扫描日快进自动更新——所以已装的旧壳
    也查得出，不用先重新生成一次才有这个功能。比的是内容（`macos_app.installed_drift`），不是版本号。
    只核对指向**本代码目录**的 .app（`--repo` 指去别处的那份由那份代码自己管）。

    提醒是附加功能，坏了不许挡住启动 ⇒ **整段**一个边界，任何异常只记日志、当没有提醒（v0.45.498：487 只包住了
    `installed_drift`，拼消息、弹、记「已提醒」都在外面，那几步一抛就成了「启动器出错」弹窗）。
    """
    try:
        return _app_shell_drift()
    except Exception as exc:  # noqa: BLE001 —— 附加功能：退回本功能之前的状态，不会更糟
        _log(f"启动壳核对失败（不影响启动）：{type(exc).__name__}: {exc}")
        return None


def _app_shell_drift() -> Optional[dict]:
    app = installed_app()
    if not app.exists():
        return None
    from alphabot import macos_app
    d = macos_app.installed_drift(app)
    if Path(d["repo"]).resolve() != _repo_root():
        _log(f"{app} 指向别的代码目录 {d['repo']}，不由本代码核对")
        return None
    if not d["parts"]:
        return None
    parts = "、".join(d["parts"])
    _log(f"启动壳过时：{parts} 与本代码现在会生成的不同")
    try:
        if json.loads(_shell_drift_seen_path().read_text(encoding="utf-8")).get("fingerprint") == d["fingerprint"]:
            return None                              # 这处差异已提醒过
    except (OSError, ValueError, AttributeError):
        pass                                         # 没记录 / 记录坏了 ⇒ 当没提醒过
    # 重新生成要沿用壳里记下的解释器（v0.45.498：此前不传 ⇒ 照提醒做就把自定义解释器换回缺省）
    hint = macos_app.regen_hint(Path(d["repo"]), d["python"])
    return {"fingerprint": d["fingerprint"], "parts": d["parts"],
            "message": f"Alpha Bot.app 的启动壳比代码旧（{parts}不同）。这次照常使用；要换上新的：{hint}，"
                       "之后重新打开 Alpha Bot。"}


def announce_app_shell(ui, drift: Optional[dict]) -> None:
    """`check_app_shell` 算出的提醒在**启动已成功、马上交出窗口 / 页面**时弹出并记「已提醒」（v0.45.498）。

    此前在启动一开始就弹：首次启动的选数据根对话框、端口被占等失败弹窗都在它之后，3 秒后提醒叠上来；失败那次
    还像是「壳旧导致启动失败」。现在失败 / 取消都不弹、也不记，下次成功启动再提。整段一个边界，坏了只记日志。
    先弹后记：没弹成就不记（下次再提）；记不下只会多提醒一次。
    """
    if not drift:
        return
    try:
        ui.notice(drift["message"])
        from hive_logger import atomic_json_write    # 可再生（丢了只是多提醒一次）⇒ 缓存写法，不是账本
        atomic_json_write(_shell_drift_seen_path(), {"fingerprint": drift["fingerprint"], "parts": drift["parts"],
                                                     "at": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception as exc:  # noqa: BLE001 —— 附加功能，坏了不许挡住启动
        _log(f"启动壳提醒没弹成或没记下（不影响启动，下次还会再提醒）：{type(exc).__name__}: {exc}")


# ── 入口 ────────────────────────────────────────────────────────────────

def run(ui, *, port: Optional[int] = None, python: Optional[str] = None, browser: bool = False) -> int:
    drift = check_app_shell()                 # 只算；弹在成功交出窗口 / 页面时（v0.45.487 / 498）
    cfg = load_config()
    port = int(port or cfg.get("port") or DEFAULT_PORT)
    url = f"http://{HOST}:{port}/"
    use_window = _native_window(ui, browser)
    if use_window:
        owner = window_owner()
        if owner is not None:
            if ui.activate(owner):
                _log(f"窗口已开着（pid {owner}）⇒ 调到前面")
                announce_app_shell(ui, drift)
                return 0
            _log(f"窗口进程 {owner} 在，但调不到前面 ⇒ 另开一个窗口")
    p = probe(port)
    # 端口有人听、只是没在时限内答（`timeout`）：多半是 Alpha Bot 正忙或正在原地重启（v0.45.845，那几秒端口不放开）——
    # 再等几次才下「被别的程序占着」的结论；别的程序（答了但不是 Alpha Bot）不重试
    for _ in range(BUSY_RETRIES):
        if not (p["state"] == "other" and p.get("timeout")):
            break
        _log("端口有人听但没应答（正忙 / 正在重启？）⇒ 稍等再探")
        time.sleep(BUSY_RETRY_SEC)
        p = probe(port, timeout=BUSY_PROBE_TIMEOUT_SEC)
    if p["state"] == "alphabot":
        _log(f"已在运行（{p['info'].get('version')}{'，演示' if p['info'].get('demo') else ''}）⇒ 只开窗口 / 页面")
        return _present(ui, url, port, use_window=use_window, stop_on_close=p["info"].get("from_app") is True,
                        drift=drift)
    if p["state"] == "other":
        raise LauncherError(f"端口 {port} 被别的程序占着（{p.get('detail')}）。\n\n"
                            f"查是谁：终端里 lsof -nP -iTCP:{port} -sTCP:LISTEN\n"
                            f"或在 {config_path()} 里改 \"port\"。")
    mode = resolve_mode(cfg, ui)
    if mode is None:
        _log("用户取消")
        return 0
    proc, log_path = spawn_server(mode, port, python=python)
    _log(f"起服务 pid={proc.pid} {'演示模式' if mode['demo'] else 'ALPHA_HIVE_HOME=' + mode['home']}")
    ready = wait_ready(proc, port, log_path)
    # 应答的不一定是刚起的这个：自启任务起的那个可能正在等代理（端口还空着、最长约一分钟，v0.45.881）、抢先占了端口，
    # 刚起的这个随即退出 ⇒ 关窗停不停看应答的是谁
    return _present(ui, url, port, use_window=use_window, stop_on_close=ready["info"].get("from_app") is True,
                    drift=drift)


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def main(argv=None, ui=None) -> int:
    ap = argparse.ArgumentParser(prog="alphabot.launcher", description="Alpha Bot.app 的启动逻辑")
    ap.add_argument("--reset", action="store_true", help="忘掉已选的数据根（下次双击重新选）")
    ap.add_argument("--stop", action="store_true", help="停掉本机正在跑的 Alpha Bot")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--browser", action="store_true", help="用浏览器打开，不开原生窗口")
    argv = sys.argv[1:] if argv is None else list(argv)
    # Finder 某些情况下会给 .app 传 `-psn_0_NNN`（进程序列号）；argparse 不认 ⇒ exit 2 只进日志、不弹窗
    args = ap.parse_args([a for a in argv if not a.startswith("-psn_")])
    ui = ui or MacUI()
    if args.reset or args.stop:                 # 终端用法：报错打印到 stderr，不弹窗、不甩 traceback
        try:
            if args.reset:
                cfg = load_config()
                for k in RESET_KEYS:             # `demo` 也要清：它优先于数据根（config_state），只清数据根等于没重置
                    cfg.pop(k, None)
                print(f"已清除数据根：{save_config(cfg)}")
                return 0
            stopped = stop_running(int(args.port or load_config().get("port") or DEFAULT_PORT))
        except LauncherError as exc:
            print(exc, file=sys.stderr)
            return 1
        print("已停止" if stopped else "没有在跑的 Alpha Bot")
        return 0
    try:
        return run(ui, port=args.port, browser=args.browser)
    except LauncherError as exc:
        _log(f"失败：{exc}")
        ui.alert(str(exc))
        return 1
    except Exception:  # noqa: BLE001 —— 双击启动没有终端，未预料的异常也必须弹出来
        tb = traceback.format_exc()
        _log(tb)
        ui.alert(f"启动器出错：\n{tb.strip().splitlines()[-1]}\n\n完整信息：{log_dir() / 'launcher.log'}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
