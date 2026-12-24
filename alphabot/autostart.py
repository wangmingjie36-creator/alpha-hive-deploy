"""Alpha Bot 开盘前自动起服务（v0.45.844，用户 2026-12-02 定）：launchd 每 10 分钟跑一次 `--tick`。

为什么要有：盘中快照由服务进程里的轮询线程拍，服务只在你双击 .app 时才起。实测 2026-10-06 ~ 12-01 的 40 个交易日里
两天整天没拍（10-23 服务收盘后才起、10-26 当天没起），最近 6 个交易日有 3 天第一拍晚了一到两个半小时（11-24 12:09、
11-30 10:32、12-01 10:37 ET，都对得上当天的启动时刻）。

每次 `--tick` 只做一件事（`tick`）：
  · **交易时段**（交易日的开盘前 `LEAD_MIN` 分钟 ~ 收盘，提前收盘日按 13:00）：端口上没有 Alpha Bot ⇒ 起一个不带窗口的
    服务（`--autostart`，不带 `--from-app` ⇒ 之后双击 .app 只是开窗口，关窗不停它）；已经在跑 ⇒ 什么都不做——
    **全机只许一个带轮询的实例**（两个会同时追加同一份快照文件），所以先探端口、只在端口空着时才起。
  · **夜里**（美东 `QUIET_FROM`（05:00）~ 开盘前）：端口上那个是**本任务起的**、没开着窗口、不在付费调用途中、且磁盘上的代码已
    比它新 ⇒ 停掉它，下一个交易时段起新的（否则它不带 `--from-app`、没人会停，「代码已更新」会一直挂着）。
    双击起的 / 终端起的服务一律不碰。
  · 其余时间：直接退出（不探端口、不写日志）。

数据根：与双击 .app 同一份 `launcher.json`（`launcher.config_state`）。没配过 / 目录不在 ⇒ **不起**（无人值守时没法
问人）、记 `no_data_root`；配置成演示模式 ⇒ 不起（演示不拍快照）。
出站：不在 plist 里放代理变量——服务启动时自己探本机代理（`alphabot.outbound`，与双击同一条路）；探不通会重试
约一分钟（v0.45.881，刚开机时代理常比本任务晚起），还不通 ⇒ 当天 Yahoo 走直连，页面挂「未走代理」横幅。

「这个失败，谁会红」：每次结局写 `~/Library/Application Support/Alpha Bot/autostart.json`（`/api/meta.autostart`
原样报出、页脚显示）；结局变了才打一行日志（`~/Library/Logs/Alpha Bot/autostart.log`）；失败的结局每天弹一次本机通知。
⚠️ 机器没开 / 没登录时 launchd 不跑——那天照样没有快照，这不是本任务能补的。
⚠️ 无人值守不花钱：服务里花钱的两处（对话、让 Claude 核对）都只由页面上的按钮触发，本任务不碰。

装 / 卸（plist 指向**本文件所在的代码目录**，所以要用生产克隆里的这份；`~/Desktop` 下的检出 launchd 读不了）：
  make -C ~/alpha-hive-prod alphabot-autostart        # = python -m alphabot.autostart --install
  make -C ~/alpha-hive-prod alphabot-autostart-off    # = --uninstall
  /usr/local/bin/python3 -m alphabot.autostart --status
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import subprocess
import sys
import time as _time
from datetime import datetime, time
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from alphabot import launcher as LA

LABEL = "com.alpha.hive.alphabot"
ET = ZoneInfo("America/New_York")
#: launchd 多久跑一次 `--tick`（秒）。服务中途没了（关窗 / 崩了 / 睡眠醒来）最迟这么久后补起来
TICK_SEC = 600
#: 开盘前多少分钟起服务（CBOE 延迟 15 分钟，开盘后头一两轮本来就拍不到；提前只为代理探活与载入）
LEAD_MIN = 15
#: 探端口等多久（秒）。服务正忙着拍一轮快照时 2 秒内可能答不上来；探测超时会被判成「别的程序占着」（`launcher.probe`），
#: 那就是一次假的失败通知。本任务没人在等，等久一点
PROBE_TIMEOUT_SEC = 15.0
#: 交易时段里探到「不是 Alpha Bot」时隔这么久再探一次才下结论：服务原地重启（v0.45.845）的那几秒到十几秒里，
#: 端口有人听但还没人答，单探一次会报成「被别的程序占着」
RECHECK_SEC = 20.0
OPEN_ET = time(9, 30)
#: 夜里从美东几点起才考虑停掉过时的自起服务（本机时区 America/Vancouver 常年 UTC-7，05:00 ET = 本机 02:00 或 03:00；
#: 起初写 03:00 = 本机午夜前后，用浏览器开着页面的人会被停掉——窗口探测只认得原生窗口）
QUIET_FROM = time(5, 0)
#: 这些结局算失败：每天弹一次通知、`--tick` 退出码 1
FAILURES = ("no_data_root", "port_busy", "start_failed", "config_unreadable", "stop_failed")
OUTCOME_TEXT = {
    "started": "服务不在 ⇒ 已起（不带窗口）",
    "running": "服务已在跑",
    "demo_config": "启动器配置是演示模式 ⇒ 不自动起（演示不拍快照）",
    "no_data_root": "没配数据根或目录不在 ⇒ 没法自动起；双击 Alpha Bot.app 选一次数据目录",
    "port_busy": "端口被别的程序占着 ⇒ 起不了",
    "start_failed": "起服务失败",
    "config_unreadable": "启动器配置读不了",
    "stopped_stale": "夜里停掉了过时的自起服务（磁盘上的代码已更新），下个交易时段起新的",
    "stop_failed": "夜里想停掉过时的自起服务，没停成",
}


def _lead_start() -> time:
    m = OPEN_ET.hour * 60 + OPEN_ET.minute - LEAD_MIN
    return time(m // 60, m % 60)


def _calendar(day):
    """→ (是不是交易日, 收盘时刻)。NYSE 日历的唯一实现在 `is_trading_day`（含提前收盘）。"""
    import is_trading_day as ITD
    ok = ITD.is_trading_day(day)[0]
    return ok, (ITD.session_close_et(day) if ok else None)


def phase(now_et: datetime, *, calendar: Callable = _calendar) -> str:
    """`session`（该有服务）/ `quiet`（夜里，可以停过时的自起服务）/ `idle`（什么都不做）。纯函数。"""
    t = now_et.timetz().replace(tzinfo=None)
    trading, close = calendar(now_et.date())
    if trading and _lead_start() <= t < close:
        return "session"
    if QUIET_FROM <= t < _lead_start():
        return "quiet"
    return "idle"


# ── 结局记录 ────────────────────────────────────────────────────────────

def state_path() -> Path:
    return LA.support_dir() / "autostart.json"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path() -> Path:
    return LA.log_dir() / "autostart.log"


def read_state() -> Optional[dict]:
    try:
        d = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _record(outcome: str, detail: str, now_et: datetime, *, notify: Callable[[str, str], object]) -> dict:
    """写结局；与上一条不同（或换了一天）才打日志；失败的结局同一天只弹一次通知。写不下只打日志，不改结局。"""
    prev = read_state() or {}
    day = now_et.date().isoformat()
    changed = (prev.get("outcome"), prev.get("day")) != (outcome, day)
    notified = prev.get("notified") if not changed else None
    rec = {"outcome": outcome, "detail": detail, "day": day, "at_et": now_et.isoformat(timespec="seconds"),
           "failed": outcome in FAILURES, "notified": notified}
    if changed:
        print(f"{now_et:%Y-%m-%d %H:%M} ET {outcome}：{detail or OUTCOME_TEXT.get(outcome, '')}", flush=True)
    if rec["failed"] and not notified:
        try:
            notify("Alpha Bot 自动启动失败", f"{OUTCOME_TEXT.get(outcome, outcome)}。{detail}"[:200])
            rec["notified"] = day
        except Exception as exc:  # noqa: BLE001 —— 通知弹不出不许盖掉本来的结局；日志里留一行，下一轮再试
            print(f"{now_et:%Y-%m-%d %H:%M} ET 通知没弹成：{type(exc).__name__}: {exc}", flush=True)
    try:
        from hive_logger import atomic_json_write      # 可再生（丢了只是多打一行日志 / 多弹一次）⇒ 缓存写法
        atomic_json_write(state_path(), rec)
    except Exception as exc:  # noqa: BLE001
        print(f"{now_et:%Y-%m-%d %H:%M} ET 结局没记下（{type(exc).__name__}: {exc}）：{outcome}", flush=True)
    return rec


def osascript_notify(title: str, body: str) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("测试进程里不许弹真的通知：请注入 notify")
    r = subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                        "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run",
                        title, body], capture_output=True, text=True, timeout=10, check=False)
    if r.returncode != 0:          # 命令没交出去 ⇒ 抛：`_record` 不记「已通知」，下一轮再试（返回 0 也不保证你看到了）
        raise RuntimeError(f"osascript 退出码 {r.returncode}：{(r.stderr or '').strip()[:120]}")


# ── 一次核对 ────────────────────────────────────────────────────────────

def _code_stale(port: int) -> Optional[bool]:
    """端口上的服务报的 `code.stale`；取不到 / 判不了 ⇒ None（判不了 ≠ 过时，不停）。"""
    try:
        meta = LA._get_json(f"http://{LA.HOST}:{port}/api/meta", 10.0)
    except Exception:  # noqa: BLE001
        return None
    code = meta.get("code") if isinstance(meta, dict) else None
    return code.get("stale") if isinstance(code, dict) and isinstance(code.get("stale"), bool) else None


def tick(now_et: Optional[datetime] = None, *, port: Optional[int] = None, python: Optional[str] = None,
         calendar: Callable = _calendar, notify: Callable[[str, str], object] = osascript_notify,
         window_owner: Callable[[], Optional[int]] = LA.window_owner,
         code_stale: Callable[[int], Optional[bool]] = _code_stale,
         sleep: Callable[[float], None] = _time.sleep) -> Optional[dict]:
    """跑一次核对 ⇒ 结局记录；`idle`（时段外）与夜里无事可做 ⇒ None（不写、不打日志）。"""
    now = now_et or datetime.now(ET)
    ph = phase(now, calendar=calendar)
    if ph == "idle":
        return None
    rec = lambda outcome, detail="": _record(outcome, detail, now, notify=notify)  # noqa: E731
    try:
        cfg = LA.load_config()
    except LA.LauncherError as exc:
        return rec("config_unreadable", str(exc).splitlines()[0]) if ph == "session" else None
    port = int(port or cfg.get("port") or LA.DEFAULT_PORT)
    p = LA.probe(port, timeout=PROBE_TIMEOUT_SEC)

    if ph == "quiet":
        info = p.get("info") or {}
        if p["state"] != "alphabot" or info.get("autostart") is not True:
            return None                              # 没在跑 / 不是本任务起的：不碰
        if info.get("busy") is True or window_owner() is not None or code_stale(port) is not True:
            return None                              # 有付费调用在途 / 开着窗口 / 代码没过时或判不了：留着
        try:
            LA.stop_running(port)
        except LA.LauncherError as exc:
            return rec("stop_failed", str(exc).splitlines()[0])
        return rec("stopped_stale")

    if p["state"] == "alphabot":
        info = p["info"]
        origin = "本任务起的" if info.get("autostart") is True else ("双击起的" if info.get("from_app") else "终端起的")
        return rec("running", f"{origin}{'，演示模式（不拍快照）' if info.get('demo') else ''}")
    if p["state"] == "other":
        sleep(RECHECK_SEC)
        p = LA.probe(port, timeout=PROBE_TIMEOUT_SEC)
        if p["state"] == "alphabot":
            return rec("running", "第一次没答上来（多半正在重启），隔一会儿再探就在了")
        if p["state"] == "other":
            return rec("port_busy", f"端口 {port}：{p.get('detail')}")
    state, home = LA.config_state(cfg)
    if state == "demo":
        return rec("demo_config")
    if state != "home":
        return rec("no_data_root", f"配置的目录不在了：{home}" if state == "stale" else "还没选过数据目录")
    try:
        proc, server_log = LA.spawn_server({"demo": False, "home": home}, port, python=python, origin="--autostart")
        LA.wait_ready(proc, port, server_log)
    except (LA.LauncherError, OSError) as exc:
        return rec("start_failed", str(exc).splitlines()[0])
    return rec("started", f"pid {proc.pid}，数据根 {home}")


# ── launchd ─────────────────────────────────────────────────────────────

def render_plist(*, python: str, repo: str) -> bytes:
    """按间隔跑、不按钟点：本机时区与美东的差随夏令时变（钟点写死的 plist 每年要重新生成两次），时段由 `phase` 按美东判。"""
    log = str(log_path())
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "alphabot.autostart", "--tick"],
        "WorkingDirectory": repo,
        "StartInterval": TICK_SEC,
        "RunAtLoad": True,
        # 服务进程脱离本任务的进程组后继续跑（`spawn_server` 已 start_new_session；这里再明说不许连坐）
        "AbandonProcessGroup": True,
        # 不设 ProcessType=Background：起出来的服务是本任务的子进程，可能跟着被系统按后台任务限速（没实测，不冒险）
        "EnvironmentVariables": {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
                                 "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    })


def repo_problem(repo: Path) -> Optional[str]:
    """这份代码目录能不能给 launchd 用；能 ⇒ None。`~/Desktop` / `~/Documents` 下的目录 launchd 读不了（TCC）。"""
    r = repo.resolve()
    for name in ("Desktop", "Documents", "Downloads"):
        try:
            r.relative_to((Path.home() / name).resolve())
        except ValueError:
            continue
        return (f"代码目录 {r} 在 ~/{name} 下，launchd 读不了（系统的文件访问限制）。"
                "用生产克隆里的这份：make -C ~/alpha-hive-prod alphabot-autostart")
    return None


def _launchctl(*args: str, run=subprocess.run):
    return run(["/bin/launchctl", *args], capture_output=True, text=True, check=False)


def loaded(*, run=subprocess.run) -> bool:
    return _launchctl("print", f"gui/{os.getuid()}/{LABEL}", run=run).returncode == 0


def _bootout_and_wait(*, run=subprocess.run, sleep=_time.sleep, tries: int = 20) -> bool:
    """卸掉任务并等它真的从 launchd 里消失（bootout 返回时任务可能还在收尾：紧跟着 bootstrap 会报 Input/output error，
    紧跟着判「卸没卸掉」会误报没卸成）。→ 最后是否已不在。"""
    _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}", run=run)      # 没装过时它报错，不管
    for _ in range(tries):
        if not loaded(run=run):
            return True
        sleep(0.25)
    return not loaded(run=run)


def install(*, python: Optional[str] = None, repo: Optional[Path] = None, run=subprocess.run, sleep=_time.sleep) -> int:
    repo = (repo or LA._repo_root()).resolve()
    python = python or sys.executable
    why = repo_problem(repo)
    if why is None and not Path(python).is_absolute():
        why = f"解释器须是绝对路径：{python!r}"
    if why:
        print(f"alphabot.autostart: {why}", file=sys.stderr)
        return 2
    dest = plist_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    log_path().parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(render_plist(python=python, repo=str(repo)))
    os.replace(tmp, dest)
    target = f"gui/{os.getuid()}"
    _bootout_and_wait(run=run, sleep=sleep)                       # 已装过 ⇒ 先卸再装
    r = _launchctl("bootstrap", target, str(dest), run=run)
    if r.returncode != 0 or not loaded(run=run):
        print(f"alphabot.autostart: plist 写好了（{dest}），但 launchctl bootstrap 没成功："
              f"{(r.stderr or r.stdout).strip() or '无输出'}", file=sys.stderr)
        return 1
    print(f"已装：{dest}\n  代码目录 {repo}\n  解释器 {python}\n  每 {TICK_SEC // 60} 分钟核对一次；日志 {log_path()}")
    return 0


def uninstall(*, run=subprocess.run, sleep=_time.sleep) -> int:
    gone = _bootout_and_wait(run=run, sleep=sleep)
    dest = plist_path()
    existed = dest.exists()
    if existed:
        dest.unlink()
    if not gone:
        print("alphabot.autostart: plist 删了，但任务还登记在 launchd 里（launchctl bootout 没成功）", file=sys.stderr)
        return 1
    print("已卸" if existed else "本来就没装")
    return 0


def status() -> dict:
    """给 `/api/meta` 与 `--status`：装没装（只看 plist 文件在不在，不调 launchctl）+ 上一次结局。只读。"""
    try:
        installed: Optional[bool] = plist_path().exists()
    except OSError:
        installed = None
    return {"installed": installed, "last": read_state(), "lead_min": LEAD_MIN, "tick_min": TICK_SEC // 60}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="alphabot.autostart", description="Alpha Bot 开盘前自动起服务（launchd 任务）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--tick", action="store_true", help="核对一次（launchd 每 10 分钟调）")
    g.add_argument("--install", action="store_true", help="写 plist 并登记到 launchd")
    g.add_argument("--uninstall", action="store_true", help="从 launchd 卸掉并删 plist")
    g.add_argument("--status", action="store_true", help="装没装、上一次结局")
    g.add_argument("--print-plist", action="store_true", help="只打印 plist，不装")
    args = ap.parse_args(argv)
    if args.print_plist:
        sys.stdout.write(render_plist(python=sys.executable, repo=str(LA._repo_root())).decode("utf-8"))
        return 0
    if args.install:
        return install()
    if args.uninstall:
        return uninstall()
    if args.status:
        st = status()
        print(f"plist：{'在' if st['installed'] else '不在'}（{plist_path()}）；launchd 里{'已登记' if loaded() else '没登记'}")
        last = st["last"]
        print(f"上一次结局：{last['at_et']} {last['outcome']} {last.get('detail') or ''}" if last else "还没有结局记录")
        return 0
    try:
        rec = tick()
    except Exception as exc:  # noqa: BLE001 —— 没有终端：未预料的异常进日志（launchd 的 stdout），退出码非零
        print(f"{_time.strftime('%Y-%m-%d %H:%M:%S')} 核对抛了 {type(exc).__name__}: {exc}", flush=True)
        return 1
    return 1 if rec and rec.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
