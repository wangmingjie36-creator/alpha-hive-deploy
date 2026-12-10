"""experiments/purge_iv_history_yahoo_rows.py（v0.45.865）：只删 Yahoo 链的行、只删删完仍 ≥ 63 天的票、先备份、扫描在跑时不动。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "experiments"))
import purge_iv_history_yahoo_rows as P  # noqa: E402


def _rows(n, start=0):
    return [{"date": f"2026-{1 + (i // 28):02d}-{1 + (i % 28):02d}", "iv": 30.0 + i * 0.01} for i in range(start, start + n)]


class TestClassify:
    def test_drops_only_matching_yahoo_dates(self):
        rows = _rows(70)
        yahoo = {rows[-1]["date"]: rows[-1]["iv"], rows[-2]["date"]: 99.0}   # 一天值相同、一天对不上
        c = P.classify(rows, yahoo, 63)
        assert c["drop_dates"] == [rows[-1]["date"]]
        assert [m[0] for m in c["mismatch"]] == [rows[-2]["date"]]
        assert (c["days_before"], c["days_after"], c["ready"], c["need"]) == (70, 69, True, 0)

    def test_not_ready_when_falls_below_min(self):
        rows = _rows(65)
        yahoo = {r["date"]: r["iv"] for r in rows[-5:]}
        c = P.classify(rows, yahoo, 63)
        assert c["days_after"] == 60 and not c["ready"] and c["need"] == 3

    def test_same_day_rewrite_uses_last_row(self):
        """同日先写 Yahoo 值、重扫又写 CBOE 值 ⇒ 有效值是 CBOE 的 ⇒ 不删（与 _read_index 后写覆盖同口径）。"""
        rows = _rows(70) + [{"date": "2026-01-01", "iv": 55.5}]
        c = P.classify(rows, {"2026-01-01": 30.0}, 63)
        assert c["drop_dates"] == [] and c["mismatch"] == [("2026-01-01", 55.5, 30.0)]


def _setup(tmp_path, ticker, rows, yahoo_dates, marker=True):
    cache = tmp_path / "cache"
    cache.mkdir(exist_ok=True)
    (cache / f"iv_history_{ticker}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    if marker:
        (cache / f".iv_index_migrated_{ticker}").write_text("v0.43.21\n")
    by = {r["date"]: r["iv"] for r in rows}
    for d in yahoo_dates:
        (cache / f"options_snapshot_{ticker}_{d}.json").write_text(json.dumps({"chain_source": "yfinance", "iv_raw_observed": by[d]}))
    return cache


class TestApply:
    def test_deletes_ready_holds_rest_and_backs_up(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "scan_running", lambda: False)
        a_rows, b_rows = _rows(70), _rows(65)
        cache = _setup(tmp_path, "AAA", a_rows, [r["date"] for r in a_rows[-3:]])
        _setup(tmp_path, "BBB", b_rows, [r["date"] for r in b_rows[-5:]])
        b_before = (cache / "iv_history_BBB.jsonl").read_bytes()
        bk = tmp_path / "bk"
        assert P.main(["--cache-dir", str(cache), "--backup-dir", str(bk), "--apply"]) == 0
        left = [json.loads(ln)["date"] for ln in (cache / "iv_history_AAA.jsonl").read_text().splitlines()]
        assert left == [r["date"] for r in a_rows[:-3]]
        assert (cache / "iv_history_BBB.jsonl").read_bytes() == b_before       # 删完会跌破 63 ⇒ 不动
        man = json.loads((bk / "manifest.json").read_text())
        assert len(man["removed"]["AAA"]) == 3 and man["held"]["BBB"]["need"] == 3
        assert (bk / "iv_history_AAA.jsonl").read_text().count("\n") == 70     # 备份是原文件

    def test_idempotent_second_run_changes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "scan_running", lambda: False)
        rows = _rows(70)
        cache = _setup(tmp_path, "AAA", rows, [rows[-1]["date"]])
        P.main(["--cache-dir", str(cache), "--backup-dir", str(tmp_path / "bk1"), "--apply"])
        after = (cache / "iv_history_AAA.jsonl").read_bytes()
        P.main(["--cache-dir", str(cache), "--backup-dir", str(tmp_path / "bk2"), "--apply"])
        assert (cache / "iv_history_AAA.jsonl").read_bytes() == after
        assert not (tmp_path / "bk2").exists()

    def test_refuses_while_scan_running(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "scan_running", lambda: True)
        rows = _rows(70)
        cache = _setup(tmp_path, "AAA", rows, [rows[-1]["date"]])
        before = (cache / "iv_history_AAA.jsonl").read_bytes()
        with pytest.raises(SystemExit):
            P.main(["--cache-dir", str(cache), "--backup-dir", str(tmp_path / "bk"), "--apply"])
        assert (cache / "iv_history_AAA.jsonl").read_bytes() == before

    def test_missing_marker_is_not_touched(self, tmp_path, monkeypatch):
        """没有迁移标记 ⇒ load_iv_history 会把删掉的行从快照合并回来 ⇒ 不动。"""
        monkeypatch.setattr(P, "scan_running", lambda: False)
        rows = _rows(70)
        cache = _setup(tmp_path, "AAA", rows, [rows[-1]["date"]], marker=False)
        before = (cache / "iv_history_AAA.jsonl").read_bytes()
        P.main(["--cache-dir", str(cache), "--backup-dir", str(tmp_path / "bk"), "--apply"])
        assert (cache / "iv_history_AAA.jsonl").read_bytes() == before

    def test_dry_run_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "scan_running", lambda: False)
        rows = _rows(70)
        cache = _setup(tmp_path, "AAA", rows, [rows[-1]["date"]])
        before = (cache / "iv_history_AAA.jsonl").read_bytes()
        P.main(["--cache-dir", str(cache)])
        assert (cache / "iv_history_AAA.jsonl").read_bytes() == before
