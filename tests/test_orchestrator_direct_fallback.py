"""编排器「退回直连」必须真的是直连（v0.45.496）。

2026-10-12：代理探活失败 ⇒ 编排器 `unset HTTPS_PROXY…` 并写「本轮退回直连」。但 macOS 上
`urllib.request.getproxies()` 在环境变量为空时经 `_scproxy` 读**系统代理**（Clash Verge 开着
「系统代理」⇒ 127.0.0.1:7897），requests 同源 ⇒ 扫描整小时仍走那个坏掉的代理，所有 HTTPS 主机
`SSLEOFError`，期权快照 0 份。修法：退回直连时 `no_proxy='*'`。

本文件把仓库编排器里**原样**的代理段抽出来用 bash 跑（不另抄一份逻辑），探活对准一个必然拒连的
本机端口（127.0.0.1:9 ⇒ socket connect 就失败，不出网），再在跑完后的环境里起解释器看它解析出什么。

为什么不只在 macOS 上断言 `getproxies()`：Linux / CI 上没有系统代理，修前修后 `getproxies()` 都是空，
那条断言在那里恒真。平台无关的不变式是「环境变量里有 no_proxy=* 且没有 http/https 代理」——
`getproxies_environment()` 非空 ⇒ macOS 不再回落到系统配置；bypass 对任意主机为真。
macOS 上额外断言真实的 `getproxies()`（本机开着系统代理时修前会红）。
"""

import os
import subprocess
import sys

import pytest

from tests._orchestrator import repo_orchestrator_text

_START = 'PROXY_URL="${ALPHA_HIVE_PROXY:-http://127.0.0.1:7897}"'
_END = "unset _proxy_ok\n"

# 跑完代理段后在同一环境里探一次：环境变量层 / 真实 getproxies / bypass / requests
_PROBE = r'''
import json, os, sys, urllib.request
out = {
    "env": {k: v for k, v in os.environ.items() if "proxy" in k.lower()},
    "env_proxies": urllib.request.getproxies_environment(),
    "proxies": urllib.request.getproxies(),
    "bypass": bool(urllib.request.proxy_bypass_environment("cdn.cboe.com")),
}
try:
    import requests
    out["requests"] = requests.utils.get_environ_proxies("https://cdn.cboe.com/")
except ImportError:
    out["requests"] = None
print("PROBE=" + json.dumps(out))
'''


def _proxy_block() -> str:
    text = repo_orchestrator_text()
    i = text.index(_START)
    j = text.index(_END, i) + len(_END)
    return text[i:j]


def _run(proxy_setting: str, extra_env=None):
    script = (
        "set -uo pipefail\n"
        'log() { echo "[$1] ${*:2}"; }\n'
        + _proxy_block()
        + '\n"$PYTHON3" -c "$PROBE_SRC"\n'
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHON3": sys.executable,
        "PROBE_SRC": _PROBE,
        "ALPHA_HIVE_PROXY": proxy_setting,
        # v0.45.504：探活失败会间隔重探（缺省 4 次 × 60s）；测试对准拒连端口，间隔置 0 免得白等 3 分钟
        "ALPHA_HIVE_PROXY_PROBE_INTERVAL": "0",
        # v0.45.878：快速重探的节奏在 test_scan_price_gate::TestProxyReprobe 里测；这里关掉，行数断言照旧
        "ALPHA_HIVE_PROXY_PROBE_QUICK_DELAYS": "",
    }
    # 用户 site（numpy / requests 等）按 HOME 解析，conftest 钉的 PYTHONUSERBASE 要带上
    for k in ("PYTHONUSERBASE",):
        if k in os.environ:
            env[k] = os.environ[k]
    env.update(extra_env or {})
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    import json
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith("PROBE=")]
    assert lines, f"代理段没跑到探针：rc={r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}"
    return json.loads(lines[-1][len("PROBE="):]), r.stdout


# 终端里手工跑时 shell 带着代理变量 —— 退回直连必须把它们也清掉
_TERMINAL_ENV = {"HTTPS_PROXY": "http://127.0.0.1:7897", "http_proxy": "http://127.0.0.1:7897",
                 "ALL_PROXY": "socks5://127.0.0.1:7897"}


@pytest.mark.parametrize("setting,label", [
    ("http://127.0.0.1:9", "探活失败"),
    ("none", "显式关闭"),
])
@pytest.mark.parametrize("extra", [None, _TERMINAL_ENV], ids=["launchd", "terminal"])
def test_direct_fallback_is_really_direct(setting, label, extra):
    probe, stdout = _run(setting, extra)
    # 平台无关：环境变量层只剩 no_proxy=*（⇒ macOS 不再回落到系统代理），对任意主机 bypass
    # （getproxies_environment 把**任何** *_proxy 变量都收进来，ALPHA_HIVE_PROXY 会成为 'alpha_hive'
    #  这个协议 —— 无害，所以只看真会被用到的几个键）
    env_p = probe["env_proxies"]
    assert env_p.get("no") == "*", (label, env_p)
    assert not {k for k in env_p if k in ("http", "https", "all")}, (label, env_p)
    assert probe["bypass"] is True, label
    if probe["requests"] is not None:
        assert probe["requests"] == {}, (label, probe["requests"])
    # 真实解析结果：不得有 http / https（macOS 上开着系统代理时，修前这条红）
    assert not {k for k in probe["proxies"] if k in ("http", "https", "all")}, (label, probe["proxies"])
    # 自证没报错 —— ERROR 行只该在「清了还解析出代理」时出现
    assert "[ERROR]" not in stdout, stdout
    if setting == "none":
        assert "显式关闭" in stdout
    else:
        assert "探活失败" in stdout and "no_proxy=*" in stdout


def test_self_check_goes_red_when_proxy_still_resolves(tmp_path):
    """自证本身有牙：解释器在 no_proxy=* 下仍报告代理时，必须打 ERROR（不能只写「退回直连」）。"""
    fake = tmp_path / "fakepy"
    # 假解释器：探活一律失败；自证脚本（含 getproxies）一律打印代理并退 1；探针照常交给真解释器
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "-c" ] && [[ "$2" == *getproxies\\(\\).items* ]]; then '
        "echo \"{'https': 'http://127.0.0.1:7897'}\"; exit 1; fi\n"
        'if [ "$1" = "-c" ] && [[ "$2" == *socket.socket* ]]; then exit 1; fi\n'
        f'exec "{sys.executable}" "$@"\n'
    )
    fake.chmod(0o755)
    _, stdout = _run("http://127.0.0.1:9", {"PYTHON3": str(fake)})
    assert "[ERROR]" in stdout and "并非直连" in stdout, stdout


def _failure_lines(stdout):
    retries = [ln for ln in stdout.splitlines() if "探活失败（第" in ln]
    final = [ln for ln in stdout.splitlines() if "次全部失败" in ln]
    assert len(retries) == 3 and len(final) == 1, stdout
    return retries + final


#: 本机回环连接周期性卡住时的样子（v0.45.875：2026-12-14 实测恰好每 63 秒一次、超过 3 秒，与 pytest / 编排器无关）。
_LOOPBACK_STALL = "端口连不上（TimeoutError"


def _run_without_stall(proxy_setting, run=_run, attempts=3):
    """跑代理段；撞上回环卡顿就整次重跑。断言不放宽：每次都超时 ⇒ 原样返回，让调用方红。"""
    for _ in range(attempts):
        _, stdout = run(proxy_setting)
        if _LOOPBACK_STALL not in stdout:
            break
    return stdout


@pytest.mark.parametrize("stalls, expect_runs, clean", [(0, 1, True), (1, 2, True), (99, 3, False)])
def test_stall_retry_is_bounded_and_never_hides_a_persistent_timeout(stalls, expect_runs, clean):
    runs = []

    def run(url):
        runs.append(url)
        return None, f"x {_LOOPBACK_STALL}: timed out）" if len(runs) <= stalls else "x HTTPS 隧道不可用（…）"
    assert (_LOOPBACK_STALL not in _run_without_stall("u", run)) is clean and len(runs) == expect_runs


def test_probe_failure_logs_port_reason():
    """v0.45.848：端口拒连 ⇒ 每次重探与最后一行都写明是哪一层、什么异常。"""
    stdout = _run_without_stall("http://127.0.0.1:9")
    for ln in _failure_lines(stdout):
        assert "端口连不上（ConnectionRefusedError" in ln, ln


def test_probe_failure_logs_tunnel_reason():
    """端口开着但转发坏了（连上就断）⇒ 原因必须是隧道那层，不能和端口拒连混成一句。"""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        stdout = _run_without_stall(f"http://127.0.0.1:{srv.getsockname()[1]}")
    finally:
        srv.close()
    for ln in _failure_lines(stdout):
        assert "HTTPS 隧道不可用（" in ln and "端口连不上" not in ln, ln


def test_probe_interpreter_crash_keeps_last_line(tmp_path):
    """探活解释器自己崩（多行 stderr）⇒ 判失败，日志只留最后一行，不把 traceback 摊进日志。"""
    fake = tmp_path / "fakepy"
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "-c" ] && [[ "$2" == *socket.socket* ]]; then '
        'printf "Traceback\\n  File x\\nBoomError: bad\\n" >&2; exit 1; fi\n'
        f'exec "{sys.executable}" "$@"\n'
    )
    fake.chmod(0o755)
    _, stdout = _run("http://127.0.0.1:9", {"PYTHON3": str(fake)})
    for ln in _failure_lines(stdout):
        assert "BoomError: bad" in ln, ln
    assert "Traceback" not in stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="系统代理回落只存在于 macOS 的 _scproxy")
def test_bare_unset_is_not_direct_when_system_proxy_on():
    """负对照：只 unset、不设 no_proxy 时，本机若开着系统代理，Python 仍会走它 ——
    证明上面那组断言在本机测的是真问题，不是恒真。系统代理没开就没有可对照的东西。"""
    import urllib.request
    sys_proxies = urllib.request.getproxies_macosx_sysconf()
    if not {k for k in sys_proxies if k in ("http", "https")}:
        pytest.skip("本机系统代理未开启，无从构造负对照")
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}
    r = subprocess.run([sys.executable, "-c",
                        "import urllib.request;print(sorted(urllib.request.getproxies()))"],
                       env=env, capture_output=True, text=True, timeout=30)
    assert "https" in r.stdout, r.stdout


# ---- v0.45.878：探活失败那一刻的取证（真解释器、真 netstat，不出网） ----

def _forensics_lines(stdout):
    return [ln for ln in stdout.splitlines() if "↳ 取证：" in ln]


def test_forensics_logged_once_per_failed_attempt_on_refused_port():
    """拒连端口：每次探活失败各取证一次（4 次），且取证不改变结论（照样退回直连）。
    走 `_run_without_stall`：连通格偶尔撞上本机回环卡顿（v0.45.875）不该让这条红，所以连通格只要求「至少一行」。"""
    stdout = _run_without_stall("http://127.0.0.1:9")
    lines = _forensics_lines(stdout)
    assert len(lines) == 4, stdout
    assert "次全部失败" in stdout and "no_proxy=*" in stdout
    assert any("解释器连代理端口 ConnectionRefusedError" in ln and "连对照端口 通" in ln for ln in lines), lines
    if sys.platform == "darwin":           # nc 的 `-G`（连接超时）只有 macOS 认；Linux 的 nc 连对照端口也报 rc=1
        assert any("nc 连代理端口 不通 rc=1" in ln and "连对照端口 通" in ln.split("nc 连代理端口")[1]
                   for ln in lines), lines
    for ln in lines:
        if sys.platform == "darwin":
            assert "监听队列 无此端口" in ln and "无进程监听" in ln, ln
        else:
            # 别的平台没有 macOS 的 netstat -L / process:pid 列 / kern.waketime：这里只核对各项都在、没编数，
            # 不断言内容（CI 上 netstat 可能根本不存在）
            assert "监听队列" in ln and ("监听进程" in ln or "无进程监听" in ln) and "唤醒" in ln, ln


def test_forensics_names_the_listener_and_its_queue(tmp_path):
    """端口开着但隧道坏：取证要连得通、读出监听队列和是谁在监听（这里就是本测试进程）。"""
    import re
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        stdout = _run_without_stall(f"http://127.0.0.1:{srv.getsockname()[1]}")
    finally:
        srv.close()
    lines = _forensics_lines(stdout)
    assert len(lines) == 4, stdout
    # 至少有一行两下都连通（单次撞上回环卡顿不该让这条红）
    nc = r"nc 连代理端口 通 \d+ms、连对照端口 通 \d+ms" if sys.platform == "darwin" else r"nc 连代理端口 "   # `-G` 只有 macOS 认
    assert any(re.search(r"解释器连代理端口 通 \d+ms（0.5s 后再连 通 \d+ms）、连对照端口 通 \d+ms；" + nc, ln)
               for ln in lines), lines
    if sys.platform == "darwin":
        for ln in lines:
            assert re.search(r"监听队列 \d+/\d+/16(；| )", ln), ln
            # 测试会话套着写沙箱，setuid 的 /bin/ps 在里面 exec 不了 ⇒ 状态如实写「读不到」，进程号照样要有
            assert re.search(rf"监听进程 \S+\({os.getpid()}\) ", ln), ln
            # 开机后没睡过 ⇒ kern.waketime 是 0，取证如实写另一句（v0.45.881：12-23 重启后这条一直红）
            assert re.search(r"距上次唤醒 \d+s|唤醒时刻为 0（开机后可能没睡过）", ln), ln
            assert re.search(r"电源 (AC Power|Battery Power|UPS Power)( \d+%)?$", ln), ln


def test_forensics_crash_never_changes_the_verdict(tmp_path):
    """取证脚本自己崩：探活结论不变、日志只留最后一行、不摊 traceback。"""
    fake = tmp_path / "fakepy"
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "-c" ] && [[ "$2" == *kern.waketime* ]]; then '
        'printf "Traceback\\n  File x\\nForensicBoom: no\\n" >&2; exit 1; fi\n'
        f'exec "{sys.executable}" "$@"\n'
    )
    fake.chmod(0o755)
    probe, stdout = _run("http://127.0.0.1:9", {"PYTHON3": str(fake)})
    lines = _forensics_lines(stdout)
    assert len(lines) == 4 and all(ln.endswith("取证：ForensicBoom: no") for ln in lines), stdout
    assert "Traceback" not in stdout and "次全部失败" in stdout
    assert probe["env_proxies"].get("no") == "*"


def _fake_tools(tmp_path, netstat_anv: str, waketime: str):
    """在 PATH 最前面放假的 netstat / sysctl / pmset（取证按 PATH 找命令；后两个 Linux 上没有或读不出）。别的命令照常走真的。"""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    (d / "netstat").write_text(
        "#!/bin/bash\n"
        'case "$*" in *-anv*) cat <<\'EOF\'\n' + netstat_anv + "\nEOF\n;; *) echo 'Listen  Local Address';; esac\n")
    (d / "sysctl").write_text("#!/bin/bash\necho '" + waketime + "'\n")
    (d / "pmset").write_text("#!/bin/bash\necho \"Now drawing from 'AC Power'\"\n")
    for f in d.iterdir():
        f.chmod(0o755)
    return {"PATH": f"{d}:{os.environ.get('PATH', '/usr/bin:/bin')}"}


def test_forensics_says_unrecognised_not_absent_when_netstat_format_changes(tmp_path):
    """netstat 的列变了、认不出 process:pid ⇒ 必须写「认不出」，不许写成「无进程监听」（那是另一个结论）。"""
    anv = ("Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n"
           "tcp4       0      0  127.0.0.1.9            *.*                    LISTEN     0 0 131072 131072")
    stdout = _run_without_stall("http://127.0.0.1:9", run=lambda u: _run(u, _fake_tools(tmp_path, anv, "{ sec = 0, usec = 0 }")))
    lines = _forensics_lines(stdout)
    assert len(lines) == 4, stdout
    for ln in lines:
        assert "有 1 个监听但认不出进程" in ln and "无进程监听" not in ln, ln
        assert "唤醒时刻为 0" in ln and "读不到" not in ln.split("；")[-1], ln


def test_forensics_reads_listener_from_any_column_position(tmp_path):
    """process:pid 不在 LISTEN 后第 5 格（别的 macOS 版本）也认得出；名字里带冒号也照样拆对。"""
    anv = "tcp4  0  0  127.0.0.1.9  *.*  LISTEN  0 0  my:proxy:4242  00180"
    stdout = _run_without_stall("http://127.0.0.1:9", run=lambda u: _run(u, _fake_tools(tmp_path, anv, "{ sec = 1, usec = 0 }")))
    lines = _forensics_lines(stdout)
    assert len(lines) == 4 and all("监听进程 my:proxy(4242) " in ln for ln in lines), stdout


def test_forensics_skips_listener_checks_for_non_loopback_proxy():
    """代理不在回环地址 ⇒ 本机的监听队列 / 监听进程说明不了它，不查、明说，不写「无此端口」「无进程监听」。
    0.0.0.0:9 在本机秒拒，不出网。"""
    stdout = _run_without_stall("http://0.0.0.0:9")
    lines = _forensics_lines(stdout)
    assert len(lines) == 4, stdout
    for ln in lines:
        assert "代理不在本机回环地址" in ln and "无此端口" not in ln and "无进程监听" not in ln, ln
