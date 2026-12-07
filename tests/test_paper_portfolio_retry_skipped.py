"""纸面组合整天跳过后的补跑（v0.45.858）。

事故：2026-12-01 / 12-04 代理探活全败 ⇒ 直连 ⇒ Yahoo 429 ⇒ 持仓日线一次都没取到 ⇒ 整天跳过（v0.45.535 的设计：不开仓、
不写净值）。跳过本身是对的；缺的是「出站恢复之后没人再试」。本文件锁两层：

1. `paper_portfolio.retry_skipped` / CLI `run --retry-skipped`：只在「当天被整天跳过」时补；补完的账本与「那天正常跑」逐字节相同；
   有净值行 / 账本已跑过更晚日期 / 当天没有扫描快照 ⇒ 不取数、不写账本。
2. 编排器 Step 6a 的 bash 分发（抽真实片段、替身 run_step）：何时重探代理、重试几次、什么算补上了、什么情形不重试。

变异自证见各类末尾（每条都必须让同一用例的结果变）。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys

import pytest

import paper_portfolio as pp
import scan_timing
from tests._orchestrator import repo_orchestrator_text
from tests.test_fg_exposure_gate_forward_test import _S_D1, _S_D2, _S_D3
from tests import test_fg_selfproof_ohlc_outage as _outage
from tests.test_fg_selfproof_ohlc_outage import _equity, _ledger_bytes, _seed_live

world = _outage.world   # 复用「真 _fetch_ohlc + 假 yfinance」夹具（赋值而非 import：import 一个 fixture 会被 ruff 当成被参数遮蔽）


def _run_day(d):
    pp._PRICE_CACHE.clear()
    return pp.run_for_date(d)


def _skipped_d2(world):
    """D1 正常开 NVDA；D2 yfinance 全断 ⇒ 整天跳过。返回 D2 跳过后的账本字节。"""
    _seed_live()
    _run_day(_S_D1)
    world.fake.down = {"ALL"}
    res = _run_day(_S_D2)
    assert res["skipped"] == "ohlc_unavailable"
    world.fake.down = set()
    return _ledger_bytes()


class TestRetrySkipped:
    def test_check_only_says_needs_retry_and_touches_nothing(self, world):
        before = _skipped_d2(world)
        calls = world.fake.calls
        out = pp.retry_skipped(_S_D2, check_only=True)
        assert out["outcome"] == "needs_retry"
        assert _ledger_bytes() == before and world.fake.calls == calls, "check-only 不许取数、不许写账本"

    def test_recovered_ledger_equals_a_normal_run_of_that_day(self, world):
        """补上后的账本 == D1、D2 都正常跑（中间没出过故障）的账本——入场价是 D2 当天收盘，不是补跑时刻的任何东西。
        变红的变异：补跑改走别的开仓路径 / 在补跑里多记一次出场。"""
        _skipped_d2(world)
        out = pp.retry_skipped(_S_D2)
        assert out["outcome"] == "recovered" and isinstance(out["nav"], float)
        retried = _ledger_bytes()
        assert _S_D2 in _equity(pp.EQUITY_FILE)
        for f in (pp.POSITIONS_FILE, pp.CLOSED_FILE, pp.EQUITY_FILE, pp.META_FILE):
            f.unlink()
        _seed_live()
        _run_day(_S_D1)
        _run_day(_S_D2)
        assert retried == _ledger_bytes()

    def test_still_down_stays_skipped_and_writes_nothing(self, world):
        before = _skipped_d2(world)
        world.fake.down = {"ALL"}
        out = pp.retry_skipped(_S_D2)
        assert out["outcome"] == "still_skipped" and out["ohlc_unavailable"] == ["NVDA"]
        assert _ledger_bytes() == before and _S_D2 not in _equity(pp.EQUITY_FILE)

    def test_day_already_in_the_ledger_is_a_noop_without_network(self, world):
        _seed_live()
        _run_day(_S_D1)
        before, calls = _ledger_bytes(), world.fake.calls
        out = pp.retry_skipped(_S_D1)
        assert out["outcome"] == "already_done"
        assert _ledger_bytes() == before and world.fake.calls == calls, "已有净值行 ⇒ 零取数"

    def test_refuses_to_backfill_before_a_later_run(self, world):
        """12-01 的形状：D2 被跳过之后 D3 又跑过了 ⇒ 再补 D2 会让持仓 / 现金 / 出场顺序错位。"""
        _skipped_d2(world)
        _run_day(_S_D3)
        before, calls = _ledger_bytes(), world.fake.calls
        out = pp.retry_skipped(_S_D2)
        assert out["outcome"] == "refused_later_run" and out["last_run_date"] == _S_D3
        assert _ledger_bytes() == before and world.fake.calls == calls

    def test_no_snapshots_for_that_day_means_no_row(self, world):
        """D3 没有扫描快照（夹具只给 D1 / D2 / D4 写了）：没扫描就不该凭空长出净值行。"""
        _seed_live()
        _run_day(_S_D1)
        _run_day(_S_D2)
        before = _ledger_bytes()
        out = pp.retry_skipped(_S_D3)
        assert out["outcome"] == "no_scan_data" and _ledger_bytes() == before

    # ── 有牙：把关键判据拿掉，同一用例的结果必须变 ──
    def test_teeth_later_run_guard(self, world, monkeypatch):
        _skipped_d2(world)
        _run_day(_S_D3)
        monkeypatch.setattr(pp, "_load_meta", lambda: {"cash": 0.0, "last_run_date": None})
        calls = world.fake.calls
        bad = pp.retry_skipped(_S_D2, check_only=True)
        assert bad["outcome"] == "needs_retry", "拿掉「账本已跑过更晚日期」的判据后本该变成放行——否则上一条没牙"
        assert world.fake.calls == calls

    def test_teeth_scan_data_guard(self, world, monkeypatch):
        _seed_live()
        _run_day(_S_D1)
        _run_day(_S_D2)
        monkeypatch.setattr(pp, "_load_snapshots_for_date", lambda d: [{"x": 1}])
        assert pp.retry_skipped(_S_D3, check_only=True)["outcome"] == "needs_retry"

    def test_exit_code_table(self):
        assert pp.RETRY_EXIT_CODES == {"already_done": 0, "recovered": 0, "needs_retry": 10, "still_skipped": 10,
                                       "refused_later_run": 11, "no_scan_data": 12, "scan_not_skipped": 13}

    # ── 只在「扫描自己报了整天跳过」时补（编排器用）：Step 2 中途死掉的日子快照可能只落一半，不能拿来开仓 ──
    def _scan_timing(self, monkeypatch, tmp_path, date, pp_counter):
        st = tmp_path / "scan_timing.json"
        st.write_text(json.dumps({"date": date, "counters": {"paper_portfolio": pp_counter}}), encoding="utf-8")
        monkeypatch.setattr(scan_timing, "default_path", lambda: st)

    @pytest.mark.parametrize("date, counter", [
        (_S_D2, None),                                                   # 扫描没跑到纸面组合
        (_S_D2, {"as_of": _S_D2, "ok": True, "error": None}),            # 跑了、没跳过（净值行没写出来另有原因）
        (_S_D2, {"as_of": _S_D2, "ok": False, "error": "Boom"}),        # 抛了（另有 P2）
        ("2026-09-01", {"skipped": "ohlc_unavailable"}),                 # 上一天的文件
    ])
    def test_scan_gate_refuses_when_the_scan_did_not_report_a_skip(self, world, monkeypatch, tmp_path, date, counter):
        before = _skipped_d2(world)
        calls = world.fake.calls
        self._scan_timing(monkeypatch, tmp_path, date, counter)
        out = pp.retry_skipped(_S_D2, require_scan_skip=True)
        assert out["outcome"] == "scan_not_skipped"
        assert _ledger_bytes() == before and world.fake.calls == calls
        assert pp.retry_skipped(_S_D2, require_scan_skip=True, check_only=True)["outcome"] == "scan_not_skipped"

    def test_scan_gate_missing_file_refuses_and_manual_retry_ignores_the_gate(self, world, monkeypatch, tmp_path):
        _skipped_d2(world)
        monkeypatch.setattr(scan_timing, "default_path", lambda: tmp_path / "absent.json")
        assert pp.retry_skipped(_S_D2, require_scan_skip=True, check_only=True)["outcome"] == "scan_not_skipped"
        assert pp.retry_skipped(_S_D2, check_only=True)["outcome"] == "needs_retry"   # 手动补跑（12-04 那种）不带闸

    def test_scan_gate_lets_a_reported_skip_through(self, world, monkeypatch, tmp_path):
        _skipped_d2(world)
        self._scan_timing(monkeypatch, tmp_path, _S_D2, {"skipped": "ohlc_unavailable", "ohlc_unavailable": ["NVDA"]})
        assert pp.retry_skipped(_S_D2, require_scan_skip=True, check_only=True)["outcome"] == "needs_retry"
        assert pp.retry_skipped(_S_D2, require_scan_skip=True)["outcome"] == "recovered"

    def test_teeth_scan_gate(self, world, monkeypatch, tmp_path):
        _skipped_d2(world)
        self._scan_timing(monkeypatch, tmp_path, _S_D2, None)
        monkeypatch.setattr(pp, "_scan_reported_skip", lambda d: True)
        assert pp.retry_skipped(_S_D2, require_scan_skip=True, check_only=True)["outcome"] == "needs_retry"


class TestCli:
    def _main(self, monkeypatch, capsys, *argv):
        monkeypatch.setattr(sys, "argv", ["paper_portfolio.py", "run", "--retry-skipped", *argv])
        with pytest.raises(SystemExit) as ei:
            pp.main()
        return ei.value.code, capsys.readouterr().out

    def test_exit_codes(self, world, monkeypatch, capsys):
        _skipped_d2(world)
        assert self._main(monkeypatch, capsys, "--date", _S_D2, "--check-only")[0] == 10
        world.fake.down = {"ALL"}
        assert self._main(monkeypatch, capsys, "--date", _S_D2)[0] == 10
        world.fake.down = set()
        code, out = self._main(monkeypatch, capsys, "--date", _S_D2)
        assert code == 0 and "recovered" in out
        assert self._main(monkeypatch, capsys, "--date", _S_D2)[0] == 0          # 已有净值行
        assert self._main(monkeypatch, capsys, "--date", _S_D1)[0] == 0
        _run_day(_S_D3)
        assert self._main(monkeypatch, capsys, "--date", "2026-09-10")[0] == 11   # 比账本最后一天早

    def test_recovery_rewrites_the_stale_scan_timing_counter(self, world, monkeypatch, capsys, tmp_path):
        """Step 6 读 scan_timing 里的 paper_portfolio 计数出「整天跳过」P2；补上之后那一项必须改掉，别的键不动。"""
        _skipped_d2(world)
        st = tmp_path / "scan_timing.json"
        st.write_text(json.dumps({"date": _S_D2, "counters": {
            "paper_portfolio": {"as_of": _S_D2, "ok": True, "error": None, "skipped": "ohlc_unavailable",
                                "ohlc_unavailable": ["NVDA"]},
            "yfinance": {"n": 7}}}), encoding="utf-8")
        monkeypatch.setattr(scan_timing, "default_path", lambda: st)
        code, _ = self._main(monkeypatch, capsys, "--date", _S_D2)
        snap = json.loads(st.read_text(encoding="utf-8"))
        assert code == 0
        assert snap["counters"]["paper_portfolio"] == {"as_of": _S_D2, "ok": True, "error": None,
                                                       "recovered_after_retry": True}
        assert snap["counters"]["yfinance"] == {"n": 7}

    def test_unpatchable_counter_is_said_out_loud(self, world, monkeypatch, capsys, tmp_path):
        _skipped_d2(world)
        st = tmp_path / "scan_timing.json"
        st.write_text(json.dumps({"date": "1999-01-01", "counters": {"paper_portfolio": {"skipped": "x"}}}), encoding="utf-8")
        monkeypatch.setattr(scan_timing, "default_path", lambda: st)
        code, out = self._main(monkeypatch, capsys, "--date", _S_D2)
        assert code == 0 and "没改成" in out, "补上了但告警计数没改成——要说出来，不许静默"
        assert json.loads(st.read_text(encoding="utf-8"))["counters"]["paper_portfolio"] == {"skipped": "x"}


class TestPatchCounter:
    def test_only_matching_date_and_key(self, tmp_path):
        p = tmp_path / "t.json"
        p.write_text(json.dumps({"date": "2026-12-04", "counters": {"a": {"x": 1}, "b": 2}}), encoding="utf-8")
        assert scan_timing.patch_counter("2026-12-04", "a", {"y": 2}, path=p) is True
        assert json.loads(p.read_text())["counters"] == {"a": {"y": 2}, "b": 2}
        raw = p.read_bytes()
        assert scan_timing.patch_counter("2026-12-05", "a", None, path=p) is False and p.read_bytes() == raw
        assert scan_timing.patch_counter("2026-12-04", "a", None, path=tmp_path / "nope.json") is False
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        assert scan_timing.patch_counter("2026-12-04", "a", None, path=bad) is False


# ═══════════════════════ 编排器 Step 6a 的 bash 分发 ═══════════════════════

_START, _END = '【Step 6a】', '# 先写一次，让 Step 6 的告警分析看到'


class TestOrchestratorStep6a:
    def _run(self, tmp_path, *, check_rc, attempt_rcs=(), row_after_attempt=None, block_edit=None, older_rows=False):
        """替身 run_step：--check-only 返回 check_rc；补跑第 n 次返回 attempt_rcs[n-1]，并在第 row_after_attempt 次后写净值行。
        替身 `_configure_outbound` / `sleep` 只记次数 / 秒数。返回 (日志, STEPS_RESULT, 调用记录)。"""
        text = repo_orchestrator_text()
        start = text.index('log "INFO" "' + _START)
        end = text.index(_END, start)
        block = text[start:end]
        if block_edit:
            old, new = block_edit
            assert old in block, f"变异锚点没找到：{old!r}"
            block = block.replace(old, new, 1)
        data = tmp_path / "data"
        (data / "paper_portfolio_state").mkdir(parents=True)
        if older_rows:    # 真实形状：账本里只有更早的日子（12-03 之前），没有 DATE_STR 那天
            (data / "paper_portfolio_state" / "equity_curve.jsonl").write_text(
                '{"date": "2026-12-02", "nav": 1}\n{"date": "2026-12-03", "nav": 2}\n', encoding="utf-8")
        calls = tmp_path / "calls.txt"
        script = f'''
set -uo pipefail
log() {{ printf 'LOG\\t%s\\t%s\\n' "$1" "$2"; }}
DATA_DIR={shlex.quote(str(data))}
DATE_STR=2026-12-04
PROJECT_DIR=/proj
LOGFILE=/dev/null
STEPS_RESULT='{{}}'
CALLS={shlex.quote(str(calls))}
ATTEMPT_RCS=({" ".join(str(r) for r in attempt_rcs)})
ROW_AFTER={row_after_attempt if row_after_attempt is not None else 0}
N=0
_configure_outbound() {{ echo "probe" >> "$CALLS"; }}
sleep() {{ echo "sleep $1" >> "$CALLS"; }}
run_step() {{
    if [ "$1" = "--timeout" ]; then shift 2; fi
    shift
    case " $* " in
      *" --check-only "*) echo "check" >> "$CALLS"; return {check_rc};;
    esac
    N=$((N + 1))
    echo "attempt $N" >> "$CALLS"
    if [ "$ROW_AFTER" -gt 0 ] && [ "$N" -ge "$ROW_AFTER" ]; then
        echo '{{"date": "2026-12-04", "nav": 1}}' >> "$DATA_DIR/paper_portfolio_state/equity_curve.jsonl"
    fi
    return "${{ATTEMPT_RCS[$((N - 1))]:-10}}"
}}
{block}
printf 'STEPS_RESULT_JSON\\t%s\\n' "$(echo "$STEPS_RESULT" | jq -c .)"
'''
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), cwd=str(tmp_path))
        assert r.returncode == 0, f"bash 片段跑挂了：{r.stderr}"
        logs = [tuple(ln.split("\t", 2)[1:]) for ln in r.stdout.splitlines() if ln.startswith("LOG\t")]
        steps = json.loads(next(ln for ln in r.stdout.splitlines() if ln.startswith("STEPS_RESULT_JSON\t")).split("\t", 1)[1])
        return logs, steps, (calls.read_text().splitlines() if calls.exists() else [])

    def test_nothing_to_do(self, tmp_path):
        logs, steps, calls = self._run(tmp_path, check_rc=0)
        assert calls == ["check"] and steps == {}
        assert any("无需补跑" in m for _, m in logs)

    def test_recovered_on_second_attempt_reprobes_each_time_and_waits_between(self, tmp_path):
        logs, steps, calls = self._run(tmp_path, check_rc=10, attempt_rcs=(10, 0), row_after_attempt=2)
        assert calls == ["check", "probe", "attempt 1", "sleep 600", "probe", "attempt 2"], calls
        assert steps == {"step6a_paper_portfolio_retry": {"status": "success", "outcome": "recovered", "tries": 2}}
        assert any(lvl == "INFO" and "已补上（第 2 次" in m for lvl, m in logs)

    def test_never_recovers_is_loud_and_bounded(self, tmp_path):
        logs, steps, calls = self._run(tmp_path, check_rc=10, attempt_rcs=(10, 10))
        assert calls.count("probe") == 2 and calls.count("sleep 600") == 1 and "attempt 3" not in calls
        assert steps["step6a_paper_portfolio_retry"] == {"status": "unrecovered", "tries": 2, "last_rc": 10}
        assert any(lvl == "ERROR" and "仍没有净值行" in m for lvl, m in logs)

    @pytest.mark.parametrize("rc", [11, 12, 1, 124])
    def test_non_retryable_outcomes_stop_after_one_attempt(self, tmp_path, rc):
        _, steps, calls = self._run(tmp_path, check_rc=10, attempt_rcs=(rc,))
        assert calls == ["check", "probe", "attempt 1"], calls
        assert steps["step6a_paper_portfolio_retry"]["status"] == "unrecovered"
        assert steps["step6a_paper_portfolio_retry"]["last_rc"] == rc

    @pytest.mark.parametrize("rc", [11, 12, 13, 3])
    def test_check_refusal_or_crash_never_retries(self, tmp_path, rc):
        logs, steps, calls = self._run(tmp_path, check_rc=rc)
        assert calls == ["check"] and steps == {}
        assert any(lvl == "WARN" and "不补跑" in m for lvl, m in logs)

    def test_ledger_with_only_older_rows_is_not_mistaken_for_recovered(self, tmp_path):
        """账本里有 12-02 / 12-03 两行、没有 DATE_STR（12-04）⇒ 读回不能把它们当成「当天已补上」。"""
        _, steps, _ = self._run(tmp_path, check_rc=10, attempt_rcs=(10, 10), older_rows=True)
        assert steps["step6a_paper_portfolio_retry"]["status"] == "unrecovered"

    def test_recovery_is_seen_among_older_rows(self, tmp_path):
        _, steps, _ = self._run(tmp_path, check_rc=10, attempt_rcs=(10, 0), row_after_attempt=2, older_rows=True)
        assert steps["step6a_paper_portfolio_retry"]["status"] == "success"

    def test_both_calls_carry_the_scan_gate_and_the_longer_timeout(self):
        """编排器两处调用都要带 --require-scan-skip（只在扫描报了整天跳过时补）；补跑超时 900s（被杀会留半截账本）。"""
        text = repo_orchestrator_text()
        start = text.index('log "INFO" "' + _START)
        block = text[start:text.index(_END, start)]
        calls = [ln for ln in block.splitlines() if "paper_portfolio.py" in ln and "run_step" in ln]
        assert len(calls) == 2 and all("--require-scan-skip" in ln for ln in calls), calls
        assert any("--timeout 900" in ln and "--check-only" not in ln for ln in calls)

    def test_success_is_judged_by_the_ledger_not_the_exit_code(self, tmp_path):
        """退出码 0 但账本里没有当天净值行 ⇒ 不算补上。变红的变异：拿退出码当判据。"""
        _, steps, _ = self._run(tmp_path, check_rc=10, attempt_rcs=(0, 0), row_after_attempt=None)
        assert steps["step6a_paper_portfolio_retry"]["status"] == "unrecovered"

    # ── 有牙 ──
    def test_teeth_non_retryable_break(self, tmp_path):
        _, _, good = self._run(tmp_path, check_rc=10, attempt_rcs=(11,))
        _, _, bad = self._run(tmp_path / "m", check_rc=10, attempt_rcs=(11, 11),
                              block_edit=('[ "${PP_RC}" -ne 10 ] && break', 'true'))
        assert good != bad and bad.count("probe") == 2

    def test_teeth_reprobe(self, tmp_path):
        _, _, bad = self._run(tmp_path, check_rc=10, attempt_rcs=(10, 10),
                              block_edit=("        _configure_outbound\n", "        true\n"))
        assert "probe" not in bad, "拿掉重探后一次 probe 都没有——说明上面「每次重探」的断言是真在看它"

    def test_teeth_ledger_judgement(self, tmp_path):
        _, steps, _ = self._run(tmp_path, check_rc=10, attempt_rcs=(0,),
                                block_edit=('if [ -f "${PP_EQUITY_FILE}" ] && jq', 'if [ "${PP_RC}" -eq 0 ] || jq'))
        assert steps["step6a_paper_portfolio_retry"]["status"] == "success", "改成看退出码后，没有净值行也记成功——判据确实是账本"

    def test_alert_says_how_many_retries_failed(self, tmp_path):
        """补跑过仍没补上 ⇒ Step 6 的 P2 写明「已补跑 N 次」；没补跑过 ⇒ 不出这一行；补上了 ⇒ 计数被改、不再是 skipped、没有 P2。"""
        import alert_manager as am
        pp_skipped = {"as_of": "2026-12-04", "ok": True, "error": None, "skipped": "ohlc_unavailable",
                      "ohlc_unavailable": ["NVDA"]}

        def alerts(counter, steps):
            a = am.AlertAnalyzer(report_dir=tmp_path)
            a._check_paper_portfolio_run({"scan_timing": {"counters": {"paper_portfolio": counter}}, "steps_result": steps})
            return [x for x in a.alerts if "纸面组合" in x.message]

        got = alerts(pp_skipped, {"step6a_paper_portfolio_retry": {"status": "unrecovered", "tries": 2, "last_rc": 10}})
        assert len(got) == 1 and "2 次仍没补上" in str(got[0].details.get("已补跑"))
        assert "已补跑" not in alerts(pp_skipped, {})[0].details
        recovered = {"as_of": "2026-12-04", "ok": True, "error": None, "recovered_after_retry": True}
        assert alerts(recovered, {"step6a_paper_portfolio_retry": {"status": "success"}}) == []

    def test_block_sits_before_the_first_write_status(self):
        text = repo_orchestrator_text()
        assert text.index("【Step 6a】") < text.index("\nwrite_status\nlog \"INFO\" \"📄 已写入本轮状态")
