"""`/usr/local/bin/python3 -m alphabot [--port 8765] [--no-poll] [--demo]`

只绑回环地址：给了别的 `--host` ⇒ 退出码 2（账本是私有数据，局域网可见需要另做决定，不是一个参数的事）。
未设 `ALPHA_HIVE_HOME` 时读缺省数据根（与编排器 / MCP 同址，v0.45.422 起；此前要设才读得到生产）；
没设时启动就说清楚读的是哪个目录。
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import socket
import sys
import tempfile
import time
import webbrowser
from typing import Callable, Optional


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _report_outbound(state: dict) -> None:
    """出站方式写 stderr（.app 的日志文件）与结构化日志；探活失败是 WARNING（页面另有横幅）。"""
    from hive_logger import get_logger
    msg = f"出站方式 {state['mode']}：{state['detail']}"
    print(f"alphabot: {msg}", file=sys.stderr)
    log = get_logger("alphabot")
    (log.warning if state["mode"] == "unchanged" else log.info)(msg)


#: 重启前等盘中轮询线程把手上这一张快照写完的最长秒数（一轮 5 只票 20–35 秒；到点还没完也照样重启）
RESTART_JOIN_SEC = 30.0


def restart_argv(argv, fd: int) -> list:
    """原地重启（v0.45.845）时新进程的参数：原样沿用，只去掉 `--open`（否则每次重启再开一个浏览器页）和上一次的
    `--inherit-fd`，再带上这次留着的监听套接字。纯函数。"""
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
            continue
        if a == "--inherit-fd":
            skip = True
            continue
        if a == "--open" or a.startswith("--inherit-fd="):
            continue
        out.append(a)
    return out + ["--inherit-fd", str(fd)]


def exec_restart(argv, fd: int, env: dict, *, execve: Callable = os.execve, python: Optional[str] = None) -> None:
    """用**启动时的环境**（探代理之前那份）在本进程里重新载入代码：进程号不变、监听套接字不关——
    端口从头到尾有人听，窗口那边的「服务还在不在」探测不会看到端口空了（看到就会关窗并停服务）。
    用启动时的环境：`outbound.configure` 往环境里写过代理变量，带着它重启就成了「环境里已有、原样使用」，不会重新探。"""
    python = python or sys.executable
    os.set_inheritable(fd, True)
    execve(python, [python, "-m", "alphabot", *restart_argv(argv, fd)], env)


def drain_poller(poller, timeout: float = RESTART_JOIN_SEC) -> None:
    """重启前等盘中轮询线程收工（它在收尾时已被叫停）：正在写的那张快照写完再换代码；到点没完也照样往下走。"""
    th = getattr(poller, "_thread", None) if poller is not None else None
    if th is not None:
        th.join(timeout)


class Exit:
    """收尾之后做什么：`stop`（退出）还是 `restart`（原地重启）。**停止压过重启**——重启已经发起、旧进程还在收尾时
    又来了停止（点完重启马上关窗 / 点页脚停止），就该停：否则答了「正在停止」却又把自己重新起起来，
    留下一个没有窗口的服务，启动器日志里还写着「已停」。"""

    def __init__(self):
        self.restart = False
        self._stopped = False

    def ask_stop(self) -> None:
        self._stopped, self.restart = True, False

    def ask_restart(self) -> None:
        if not self._stopped:
            self.restart = True


def main(argv=None) -> int:
    env0 = dict(os.environ)                      # 探代理之前的环境：原地重启用它（见 `exec_restart`）
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="alphabot", description="Alpha Bot —— 卖权选择器本机前端")
    ap.add_argument("--host", default="127.0.0.1", help="只接受回环地址（缺省 127.0.0.1）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-poll", action="store_true", help="不跑盘中定时快照")
    ap.add_argument("--demo", action="store_true", help="演示模式：合成期权链、不读账本、不写真状态目录")
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    ap.add_argument("--from-app", action="store_true", help="由 Alpha Bot.app 启动（关掉它的窗口时服务随之停止）")
    ap.add_argument("--autostart", action="store_true",
                    help="由开盘前自动启动任务（alphabot.autostart）起的：关窗不停，夜里代码过时且没人用时由该任务停掉")
    ap.add_argument("--inherit-fd", type=int, default=None,
                    help="内部用：原地重启时沿用上一个进程留下的监听套接字（文件描述符号）")
    args = ap.parse_args(argv)
    if not _is_loopback(args.host):
        print(f"alphabot: 拒绝绑定非回环地址 {args.host!r}——Alpha Bot 只在本机运行（账本是私有数据）",
              file=sys.stderr)
        return 2

    import uvicorn
    from alphabot.server import create_app
    from alphabot.service import AlphaBotService, IntradayPoller

    outbound = None
    if args.demo:
        from alphabot import synthetic as syn
        tmp = tempfile.mkdtemp(prefix="alphabot-demo-")
        svc = AlphaBotService(fetch_fn=syn.demo_fetch, demo=True, state_dir=tmp,
                              bars_fn=lambda t: {"available": True, "source": "demo", "bars": syn.demo_bars(t)})
        poller = None
        print(f"alphabot: 演示模式（合成数据；状态写临时目录 {tmp}）", file=sys.stderr)
    else:
        if not os.environ.get("ALPHA_HIVE_HOME"):
            from hive_logger import PATHS
            # v0.45.422 起未设时取缺省数据根 ~/alpha-hive-data（与编排器同址）；此前这里警告「读的是代码目录」
            print(f"alphabot: 未设 ALPHA_HIVE_HOME ⇒ 用缺省数据根 {PATHS.home}"
                  "（与编排器同址；数据根在别处请 export ALPHA_HIVE_HOME=<数据根>）", file=sys.stderr)
        # v0.45.713：先定出站方式再建服务——yfinance 的会话在第一次取数时建，建之前环境变量必须就位
        from alphabot import outbound as ob
        # v0.45.881：冷启动时代理可能还没起来（刚开机）⇒ 重试约一分钟。原地重启不等：端口留着没人答，等久了别处会误报
        # 「端口被占」（理由见 `alphabot.outbound` docstring）
        outbound = ob.configure(
            retry_sec=ob.COLD_START_RETRY_SEC if args.inherit_fd is None else 0.0,
            on_wait=lambda msg: print(f"alphabot: {msg}", file=sys.stderr, flush=True))
        _report_outbound(outbound)
        svc = AlphaBotService()
        poller = None if args.no_poll else IntradayPoller(svc)
    holder = {}
    how = Exit()

    def _stop():
        # 与 Ctrl-C 同一条退出路径：uvicorn 收尾 → lifespan 停盘中轮询
        how.ask_stop()
        holder["server"].should_exit = True

    def _restart():
        # 原地重启（v0.45.845）：同一条退出路径收尾，`server.run()` 返回后在下面 exec 新代码
        how.ask_restart()
        holder["server"].should_exit = True

    app = create_app(svc, poller=poller, port=args.port, start_poller=poller is not None, on_shutdown=_stop,
                     from_app=args.from_app, outbound=outbound, autostart=args.autostart, on_restart=_restart)
    url = f"http://{args.host}:{args.port}/"
    print(f"alphabot: {url}", file=sys.stderr)
    if args.open:
        webbrowser.open(url)
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="warning")
    server = uvicorn.Server(config)
    holder["server"] = server
    # 监听套接字自己拿着（v0.45.845）：uvicorn 收尾时会关掉它手里那份，这里另留一份副本——原地重启时端口一直有人听。
    # 端口被占 ⇒ `bind_socket` 与原先一样记错误并退出码 1。
    sock = (socket.socket(fileno=args.inherit_fd) if args.inherit_fd is not None else config.bind_socket())
    if args.inherit_fd is not None:
        sock.set_inheritable(False)              # 为了过 execve 才设成可继承的；服务起的子进程不该拿到监听套接字
    keep = os.dup(sock.fileno())
    server.run(sockets=[sock])
    if not how.restart:
        os.close(keep)
        return 0
    drain_poller(poller)
    # 与启动器写的「=== 日期 启动」同一个形状：按天切 server.log 靠的就是这种带日期的行（其余行只有时分秒）
    print(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} 原地重启：重新载入磁盘上的代码（进程号 {os.getpid()} 不变）",
          file=sys.stderr)
    import logging
    logging.shutdown()                           # execve 不跑 atexit：日志处理器自己关一遍
    sys.stdout.flush()                           # execve 也不会替 Python 冲缓冲区
    sys.stderr.flush()
    try:
        exec_restart(argv, keep, env0)
    except OSError as exc:                       # 解释器不在了 / 没权限：服务到此为止（窗口会跟着关），原因留在日志里
        print(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} 原地重启失败，服务已停：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return 1
    return 0            # execve 不返回；走到这里只可能是测试换了假的


if __name__ == "__main__":
    sys.exit(main())
