#!/usr/bin/env python3
"""接货型卖 put 账本的盘中开仓入口（v0.45.810，用户 2026-11-23 定；v0.45.853 起时段只按美东判）：launchd 每分钟跑一次
`--tick`，到了美东 15:30 且当天还没跑过 → `sell_put_wheel.run_for_date(今天, phase="open")`：结算 + 赚到权利金 90% 的 put
按 ask 买回（v0.45.850）+ 按那一刻 CBOE 报价（延迟约 15 分钟）的 bid 开仓。

为什么在盘中
------------
此前开仓在收盘后的扫描里、按收盘那份报价「成交」——收盘后已经成交不了，真下单最早是下一个交易日，跳空时
（2026-11-20 → 11-23 的 NVDA 110P：5.75 → 0.60）账本记的是拿不到的价。改到盘中：决定与成交用同一份报价。
为什么是 15:30：用户选的时刻；本机 24~25 个交易日的盘中快照实测，一天里各时段的 iv30 与收盘差不到 ±0.2 个波动率点、
没有稳定更好的时段，所以时刻本身不是在「挑价」。

为什么每分钟核对、不按钟点触发（v0.45.853）
------------------------------------------
v0.45.810 的 plist 用 `StartCalendarInterval`，按生成那天的本机时差把美东 15:30 写成本地钟点（温哥华 13:30）。本机时区
America/Vancouver 常年 UTC−7、美东要换夏令时 ⇒ 美东 2027-03-14 换钟后 15:30 ET 是本地 12:30，13:30 触发时已是 16:30 ET，
落在窗口外：每个交易日只记 outside_window、不开仓、当晚 P2，一直到 2027-11-07 换回。现在 plist 里没有钟点：launchd 每
`TICK_SEC` 秒跑一次 `--tick`，时段全由 `tick` 按美东判 ⇒ 换夏令时、换时区都不用重装。代价：开仓落在 15:30 之后的第一次
核对（最多晚一分钟）；一天约 1440 次核对，15:30 之前的直接退出（不碰账本、不写日志；实测一次 25~45 ms）。

每次 `--tick`（`tick`）只做一件事：
  · 美东 15:30 之前：直接退出。窗口虽从 15:15 起，自动触发不提前开。
  · 休市日：直接退出、不记（当晚也没有扫描来核对）。提前收盘的半天照样在 15:30 跑：那时已收盘 ⇒ 报价不是盘中的，
    每只记 `quote_not_intraday`、不开仓（这是规则，不报警）。
  · 当天已有 ran / error（`sell_put_wheel.OPEN_SETTLED`）：直接退出——一天最多真跑一次；抛过的、开始了没跑完的都不自动重跑。
  · 15:30~15:59：先占后跑——持账本锁落一笔「已开始、没跑完」（`claim_open_run`，结局码 error），再跑 phase="open"；
    跑成了盖成 ran，抛了盖成具体的错，进程半路没了就留着它（下一分钟的核对据此不重跑）。
  · 15:59 之后当天还没有任何记录（机器睡过了窗口）⇒ 记一笔 outside_window（只记一次）。

失败要看得见
------------
· 睡过窗口 ⇒ outside_window；抛了 / 没跑完 ⇒ error；根本没跑（机器没开 / 任务没装）⇒ 没有记录。三种都由当晚收盘后
  扫描的 mark 阶段核对出来 ⇒ `open_missing` ⇒ P2。
· 跑成了但链全取不到 / RV 全算不出 ⇒ 这一轮的计数存进 meta，mark 阶段并进扫描计数，照原有 P2 报。
· `--tick` 自己抛了（账本读不了 / 日历判不了）⇒ 一行进 err 日志、退出码 1，下一分钟再核对；一直没跑成就是「没有记录」。

跑哪份代码：`~/alpha-hive-prod`（生产克隆，由每个扫描日的 production_sync 快进；launchd 无 TCC 限制）。数据根缺省
`$HOME/alpha-hive-data`，plist 不设 `ALPHA_HIVE_HOME`。plist 带与 LLM 影子任务同一组代理变量（RV 走 yfinance，
curl_cffi 不读系统代理；守卫核对两边一致）。

用法
----
  sell_put_open.py --tick          核对一次（launchd 每分钟调；规则见上）
  sell_put_open.py --now           手动现在跑一次：窗口（15:15~15:59 ET）外只记一笔 outside_window、不开仓；
                                   不等 15:30、也不看当天跑没跑过（v0.45.810 的 plist 调的就是它，未重装前行为不变）
  sell_put_open.py --print-plist   打印 launchd plist
  sell_put_open.py --install       写 plist 并（重新）登记到 launchd：任务正在跑就拒装；先卸旧任务、等它真的消失再写再装；原 plist 不同就另存 `.bak`（只留第一份）

装（要用生产克隆里的这份：`~/Desktop` 下的检出 launchd 读不了；生产克隆要先快进到含 `--install` 的版本，否则这条只报
「未知参数」、什么都不动）。装的时候若正在 15:30~15:59 ET、当天还没跑过，装完一分钟内就会跑（RunAtLoad）：
  /usr/local/bin/python3 ~/alpha-hive-prod/sell_put_open.py --install
卸（之后每个交易日当晚都会报 open_missing ⇒ P2）：
  launchctl bootout gui/$(id -u)/com.alpha.hive.sellput
"""
from __future__ import annotations

import argparse
import os
import plistlib
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional, Sequence
from zoneinfo import ZoneInfo

LABEL = "com.alpha.hive.sellput"
ET = ZoneInfo("America/New_York")
PYTHON = "/usr/local/bin/python3"
#: launchd 多久跑一次 `--tick`（秒）。开仓落在美东 15:30 之后的第一次核对 ⇒ 最多晚这么久
TICK_SEC = 60
PROXY_URL = "http://127.0.0.1:7897"
NO_PROXY = "localhost,127.0.0.1,::1,.local"
#: 与 `llm_shadow_daily.PROXY_ENV` 同一组（守卫逐项核对）
PROXY_ENV = {"HTTP_PROXY": PROXY_URL, "HTTPS_PROXY": PROXY_URL, "http_proxy": PROXY_URL, "https_proxy": PROXY_URL,
             "NO_PROXY": NO_PROXY, "no_proxy": NO_PROXY}
EXIT_OK, EXIT_ERROR, EXIT_CLOSED, EXIT_OUTSIDE = 0, 1, 2, 3


def render_plist(*, python: str, script: str, log_dir: str) -> bytes:
    """按间隔跑、不按钟点（v0.45.853）：写死钟点的 plist 按生成那天的本机时差换算美东 15:30，美东换夏令时（本机不换）就整季
    错位一小时；时段由 `tick` 按美东判。RunAtLoad：登录 / 刚装好就先核对一次（不到 15:30 直接退出）。"""
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [python, script, "--tick"],
        "StartInterval": TICK_SEC,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", **PROXY_ENV},
        "StandardOutPath": str(Path(log_dir) / "sell_put_open.out.log"),
        "StandardErrorPath": str(Path(log_dir) / "sell_put_open.err.log"),
    })


def _trading_day(d: date) -> bool:
    import sell_put_wheel as W
    return W.expected_session(d.isoformat()) == d.isoformat()


def _as_et(now_et: Optional[datetime]) -> datetime:
    """时刻一律换成美东再判（`--tick` 与 `--now` 同一口径）；不带时区的拒收——不知道它是哪只钟。"""
    now = now_et or datetime.now(ET)
    if now.tzinfo is None:
        raise ValueError("now_et 必须带时区：时段按美东判，不按本机钟")
    return now.astimezone(ET)


def _event_text(e: dict) -> str:
    """日志里的一笔成交。多腿仓位（v0.45.877）没有单一行权价 / 权利金 ⇒ 写几条腿与整笔金额。"""
    if not e.get("legs"):
        return f"{e['ticker']} {e['event']} {e.get('strike')} {e.get('expiry')} @ {e.get('close_price', e.get('premium'))}"
    legs = "/".join(f"{l['qty']:+d}{l['cp']}{l['strike']:g}" for l in e["legs"])
    usd = e["settle_value_usd"] if e["event"] == "spread_settled" else -e["net_cost_usd"]
    return f"{e['ticker']} {e['event']} {e.get('kind')} {legs} {e.get('expiry')} ×{e.get('contracts')} 现金 {usd:+.0f}"


def _run_open(now: datetime, as_of: str, runner: Optional[Callable]) -> int:
    """真跑 phase="open"，打一行结果（`--now` 与 `--tick` 共用）。抛了 / 没动账就返回了 ⇒ 记 error（当晚 mark 据此报 P2）。"""
    import sell_put_wheel as W
    try:
        r = (runner or W.run_for_date)(as_of, phase="open")
    except Exception as exc:  # noqa: BLE001 - 落一笔再退出：当晚 mark 阶段据此报 P2
        W.record_open_outcome(as_of, "error", f"{type(exc).__name__}: {exc}")
        print(f"sell_put_open: {as_of} 抛了 {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if r.get("error"):          # `_run_for_date` 没动账就返回（meta.cash 非有限）：没有 ran ⇒ 照样要红，原因记进去
        W.record_open_outcome(as_of, "error", f"没跑：{r['error']}")
        print(f"sell_put_open: {as_of} 没跑：{r['error']}", file=sys.stderr)
        return EXIT_ERROR
    ev = [_event_text(e) for e in r.get("events") or []]
    un = [f"{s['cycle']}:{s['reason']}" for s in r.get("close_unjudged") or []]
    sk = [f"{s['ticker']} {s['leg']}:{s['reason']}" for s in r.get("skipped") or []]
    print(f"sell_put_open: {as_of} {now:%H:%M} ET | 成交 {ev or '无'} | 没开 {sk or '无'} | 判不了要不要买回 {un or '无'} | 现金 {r.get('cash')}")
    return EXIT_OK


def run_now(now_et: Optional[datetime] = None, *, runner: Optional[Callable] = None,
            trading_day: Optional[Callable[[date], bool]] = None) -> int:
    """手动 `--now`（也是 v0.45.810 那份 plist 调的入口）：休市不跑不记；窗口外只记 outside_window；窗口内直接跑。"""
    import sell_put_wheel as W
    now = _as_et(now_et)
    as_of = now.date().isoformat()
    if not (trading_day or _trading_day)(now.date()):
        print(f"sell_put_open: {as_of} 休市，不跑")
        return EXIT_CLOSED
    if not W.open_window_ok(now):
        W.record_open_outcome(as_of, "outside_window", f"{now:%H:%M} ET 不在盘中开仓窗口内（机器睡眠后补触发？）")
        print(f"sell_put_open: {now:%H:%M} ET 不在窗口内，只记 outside_window")
        return EXIT_OUTSIDE
    return _run_open(now, as_of, runner)


def tick(now_et: Optional[datetime] = None, *, runner: Optional[Callable] = None,
         trading_day: Optional[Callable[[date], bool]] = None) -> int:
    """launchd 每分钟一次（v0.45.853）。时段只按美东判，规则见模块 docstring「每次 `--tick`」；不该动的时候不写、不打印。"""
    import sell_put_wheel as W
    now = _as_et(now_et)
    if (now.hour, now.minute) < tuple(W.OPEN_AT_ET):
        return EXIT_OK                       # 还没到 15:30：窗口虽从 15:15 起，自动触发不提前开
    if not (trading_day or _trading_day)(now.date()):
        return EXIT_OK                       # 休市：不记（当晚也没有扫描来核对）
    as_of = now.date().isoformat()
    rec = W.open_outcome_on(as_of)           # 不持锁先看一眼：已有结局的那几百次核对不碰锁（晚上 mark 跑时会持锁好几分钟）
    if rec and rec.get("outcome") in W.OPEN_SETTLED:
        return EXIT_OK                       # 跑成了 / 抛了 / 开始了没跑完：一天最多真跑一次，不自动重跑
    if W.open_window_ok(now):
        if W.claim_open_run(as_of, f"{now:%H:%M} ET 开始跑、没跑完（进程半路退出 / 没留下结局）；当天不再自动重跑") is not None:
            return EXIT_OK                   # 持锁再核对：刚被别的进程占了
        return _run_open(now, as_of, runner)
    if rec:
        return EXIT_OK                       # 窗口已过、当天已记过（outside_window）：只记一次
    if not W.record_open_outcome(as_of, "outside_window", f"{now:%H:%M} ET 才核对到，已过盘中开仓窗口（机器睡过了窗口？）",
                                 only_if_absent=True):
        return EXIT_OK                       # 持锁再核对时已有记录（别的进程刚写了）：不另记、不打印
    print(f"sell_put_open: {as_of} {now:%H:%M} ET 才核对到、已过窗口，只记 outside_window")
    return EXIT_OUTSIDE


# ── launchd ─────────────────────────────────────────────────────────────

def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _log_dir() -> Path:
    return Path.home() / ".claude" / "logs"


def code_dir_problem(script) -> Optional[str]:
    """这份代码 launchd 读不读得到；读得到 ⇒ None。`~/Desktop` / `~/Documents` / `~/Downloads` 下的读不了（系统的文件访问
    限制，同 `alphabot.autostart.repo_problem`）——开发检出与 worktree 都在 `~/Desktop` 下 ⇒ 只许从生产克隆装。"""
    r = Path(script).resolve()
    for name in ("Desktop", "Documents", "Downloads"):
        try:
            r.relative_to((Path.home() / name).resolve())
        except ValueError:
            continue
        return (f"{r} 在 ~/{name} 下，launchd 读不了（系统的文件访问限制）。"
                f"用生产克隆里的这份：{PYTHON} ~/alpha-hive-prod/sell_put_open.py --install")
    return None


def _launch_runner(run):
    """测试进程里不许碰真的 launchctl（会改本机已装的任务）：没注入 ⇒ 抛。"""
    if run is not None:
        return run
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("测试进程里不许调真的 launchctl：请注入 run")
    return subprocess.run


def _launchctl(run, *args: str):
    return run(["/bin/launchctl", *args], capture_output=True, text=True, check=False)


def _loaded(run) -> bool:
    return _launchctl(run, "print", f"gui/{os.getuid()}/{LABEL}").returncode == 0


def _running(run) -> bool:
    """任务此刻正在跑（`launchctl print` 顶层那行 `state = running`；嵌套的事件源写 `state = active`，不算）。"""
    r = _launchctl(run, "print", f"gui/{os.getuid()}/{LABEL}")
    if r.returncode != 0:
        return False
    m = re.search(r"^\tstate = (.+)$", r.stdout or "", re.M)
    return bool(m) and m.group(1).strip() == "running"


def _bootout_and_wait(run, sleep: Callable[[float], None], tries: int = 20) -> bool:
    """卸掉旧任务并等它真的从 launchd 里消失（bootout 返回时任务可能还在收尾，紧跟着 bootstrap 会报 Input/output error；
    同 `alphabot.autostart`）。→ 最后是否已不在。"""
    _launchctl(run, "bootout", f"gui/{os.getuid()}/{LABEL}")        # 没装过时它报错，不管
    for _ in range(tries):
        if not _loaded(run):
            return True
        sleep(0.25)
    return not _loaded(run)


def install(*, python: str = PYTHON, script=None, run=None, sleep: Callable[[float], None] = time.sleep) -> int:
    """任务正在跑就拒装 → 卸旧任务并等它消失 → 写 plist（原内容不同且还没有 `.bak` 就另存一份，回滚用；只留第一份）→ 登记 → 核对已登记。
    → 0 装好 / 1 正在跑或 launchd 那步没成 / 2 拒装（代码在 launchd 读不了的目录、解释器不是绝对路径）。"""
    run = _launch_runner(run)
    script = Path(script or __file__).resolve()
    why = code_dir_problem(script)
    if why is None and not Path(python).is_absolute():
        why = f"解释器须是绝对路径：{python!r}"
    if why:
        print(f"sell_put_open: {why}", file=sys.stderr)
        return 2
    if _running(run):
        # bootout 会 SIGTERM 正在跑的那一轮：`_finish_open` 依次写 events / lots / meta，杀在中间就是半截账
        print("sell_put_open: 任务此刻正在跑（盘中开仓进行中），等它跑完（约一分钟）再装；什么都没改", file=sys.stderr)
        return 1
    dest, logs = plist_path(), _log_dir()
    body = render_plist(python=python, script=str(script), log_dir=str(logs))
    if not _bootout_and_wait(run, sleep):
        # 先卸再写：卸不掉就什么都不写，磁盘上的 plist 与 launchd 里登记的仍是同一份
        print("sell_put_open: 旧任务卸不掉（bootout 后仍登记着），什么都没改", file=sys.stderr)
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    bak = dest.with_name(dest.name + ".bak")
    if dest.exists() and dest.read_bytes() != body and not bak.exists():
        bak.write_bytes(dest.read_bytes())          # 只留第一份：回滚到装 --tick 之前的那份，不被后来的重装盖掉
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(body)
    os.replace(tmp, dest)
    r = _launchctl(run, "bootstrap", f"gui/{os.getuid()}", str(dest))
    if r.returncode != 0 or not _loaded(run):
        print(f"sell_put_open: plist 写好了（{dest}），但 launchctl bootstrap 没成功："
              f"{(r.stderr or r.stdout or '').strip() or '无输出'}（现在没有任务在跑）", file=sys.stderr)
        return 1
    print(f"已装：{dest}\n  代码 {script}\n  解释器 {python}\n"
          f"  每 {TICK_SEC} 秒核对一次：美东 15:30 之后的第一次核对跑盘中开仓（15:59 前、当天只跑一次）\n"
          f"  日志 {logs / 'sell_put_open.out.log'}、{logs / 'sell_put_open.err.log'}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="接货账本盘中开仓入口（详见模块 docstring）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--tick", action="store_true", help="核对一次：美东 15:30 后、当天还没跑过才跑（launchd 每分钟调）")
    g.add_argument("--now", action="store_true", help="手动现在跑一次盘中开仓（窗口外只记 outside_window）")
    g.add_argument("--print-plist", action="store_true", help="打印 launchd plist 后退出")
    g.add_argument("--install", action="store_true", help="写 plist 并（重新）登记到 launchd")
    args = ap.parse_args(argv)
    if args.print_plist:
        sys.stdout.write(render_plist(python=PYTHON, script=str(Path(__file__).resolve()),
                                      log_dir=str(_log_dir())).decode())
        return EXIT_OK
    if args.install:
        return install()
    if args.tick:
        try:
            return tick()
        except Exception as exc:  # noqa: BLE001 - 没有终端：一行进 err 日志、退出码非零，下一分钟再核对
            print(f"{datetime.now(ET):%Y-%m-%d %H:%M} ET sell_put_open --tick 抛了 {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return EXIT_ERROR
    return run_now()


if __name__ == "__main__":
    sys.exit(main())
