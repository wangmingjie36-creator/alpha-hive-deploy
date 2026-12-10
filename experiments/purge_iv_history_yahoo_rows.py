#!/usr/bin/env python3
"""分批清理：IV 历史索引 `cache/iv_history_{T}.jsonl` 里来自 Yahoo 期权链的行（v0.45.865，2026-12-10，用户批准「分批删」）。

**为什么删。** IV 历史是 IV Rank 的原料（`iv_history.load_iv_history`）。CBOE 旧接口 11-24 起多数票停更（v0.45.863 已换新接口），
那段时间扫描退到 yfinance 期权链，`options_analyzer` 把 Yahoo 自带的 `impliedVolatility` 中位数写进了索引。Yahoo 的 IV 系统性偏高
（报价两家一致、差在 Yahoo 的求解器，11-29 已知、12-09 复核；`experiments/scoring_freeze_queue.md` ②）⇒ 换回 CBOE 后这些票的
IV Rank 会偏低约两个月。重算不了：那些天快照只存了 Yahoo 的 IV 中位数，`quote_set` 是空的，没有逐合约报价。

**判据。** 快照 `options_snapshot_{T}_{D}.json` 的 `chain_source == "yfinance"` 且 `iv_raw_observed` 非空，**并且**索引里 D 那天的
有效值（同日多行取最后一行，与 `_read_index` 同口径）与它相同（差 ≤ 1e-3）⇒ 删掉索引里 D 那天的所有行。值对不上的只报告、不删
（同日重扫可能已经换成 CBOE 的值）。

**为什么分批。** IV Rank 要 ≥ `iv_history.IV_RANK_MIN_DAYS`（63）天才用真实 IV，否则退回 HV 代理（`iv_rank_source="hv_proxy"`）。
2026-12-10 一次全删会让 15 只票跌破 63 天，几天后又切回来（真实 → 代理 → 真实的来回会给归档信号添噪声）。所以 `--apply`
**只删「删完仍 ≥ 63 天」的票**，其余列为「待删」并写出还差几个扫描日；之后每隔几天重跑本脚本即可，已删的行不会再被选中（幂等）。

**安全。** 缺省 dry-run 只打印；`--apply` 必须给 `--backup-dir`（新建目录），先逐字节拷原文件、写清单（删了哪几行、原值），再经
`ledger_io.write_jsonl` 原子重写。索引有生产写入方（扫描里 `options_analyzer` 调 `append_observation`）⇒ 有扫描进程在跑时拒绝 `--apply`。
迁移标记 `.iv_index_migrated_{T}` 全在 ⇒ `load_iv_history` 不会把删掉的行从快照合并回来；标记缺失的票拒绝动（会被合并回来）。
不开世代、不登冻结例外（与 863 的「B 不开世代」同一处理，用户 2026-12-10 确认）。
"""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MATCH_TOL = 1e-3


def effective(rows):
    """索引行 → {date: 有效值}（同日多行取最后一行，与 iv_history._read_index 同口径，但不做区间过滤）。"""
    out = {}
    for r in rows:
        out[r["date"]] = float(r["iv"])
    return out


def classify(rows, yahoo_obs, min_days):
    """纯函数。rows = 索引原行（按文件顺序）；yahoo_obs = {date: 快照里 Yahoo 链的 iv_raw_observed}。

    返回 dict：drop_dates（要删的日期，升序）、mismatch（[(date, 索引值, 快照值)]，不删）、
    days_before / days_after（不同日期数）、ready（删完仍 ≥ min_days）、need（还差几个新日期才 ready）。
    """
    eff = effective(rows)
    drop, mismatch = [], []
    for d in sorted(yahoo_obs):
        if d not in eff:
            continue
        if abs(eff[d] - round(float(yahoo_obs[d]), 4)) <= MATCH_TOL:
            drop.append(d)
        else:
            mismatch.append((d, eff[d], yahoo_obs[d]))
    before = len(eff)
    after = before - len(drop)
    return {"drop_dates": drop, "mismatch": mismatch, "days_before": before, "days_after": after,
            "ready": after >= min_days, "need": max(0, min_days - after)}


def yahoo_observations(cache: Path, snap_re):
    """{ticker: {date: iv_raw_observed}}，只收 chain_source == yfinance 的快照。读不了的快照报告出来、不当没有。"""
    out, unreadable = {}, []
    for f in sorted(cache.glob("options_snapshot_*_*.json")):
        m = snap_re.search(f.name)
        if not m:
            continue
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            unreadable.append((f.name, repr(e)[:80]))
            continue
        if s.get("chain_source") == "yfinance" and s.get("iv_raw_observed") is not None:
            out.setdefault(m.group(1), {})[m.group(2)] = s["iv_raw_observed"]
    return out, unreadable


def scan_running() -> bool:
    r = subprocess.run(["pgrep", "-f", "alpha_hive_daily_report"], capture_output=True, text=True)
    return r.returncode == 0


def main(argv=None):
    import iv_history as H
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache-dir", default=None, help="缺省 PATHS.cache_dir")
    ap.add_argument("--backup-dir", default=None)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)

    from hive_logger import PATHS
    cache = Path(a.cache_dir) if a.cache_dir else Path(PATHS.cache_dir)
    obs, unreadable = yahoo_observations(cache, H._SNAP_RE)
    if unreadable:
        print(f"⚠️ {len(unreadable)} 份快照读不了（不当成没有 Yahoo 行，涉及的票本轮不动）：{unreadable[:5]}")
    bad_tickers = {H._SNAP_RE.search(n).group(1) for n, _ in unreadable if H._SNAP_RE.search(n)}

    plan = {}
    for t in sorted(obs):
        idx = cache / f"iv_history_{t}.jsonl"
        if not idx.exists():
            continue
        rows = [json.loads(ln) for ln in idx.read_text(encoding="utf-8").splitlines() if ln.strip()]
        c = classify(rows, obs[t], H.IV_RANK_MIN_DAYS)
        if not c["drop_dates"] and not c["mismatch"]:
            continue
        c["file"], c["rows"] = idx, rows
        c["marker"] = (cache / f".iv_index_migrated_{t}").exists()
        c["blocked"] = t in bad_tickers
        plan[t] = c

    do = {t: c for t, c in plan.items() if c["drop_dates"] and c["ready"] and c["marker"] and not c["blocked"]}
    held = {t: c for t, c in plan.items() if c["drop_dates"] and t not in do}
    print(f"含 Yahoo 行的票 {len(plan)} 只；本次可删 {len(do)} 只 {sum(len(c['drop_dates']) for c in do.values())} 天；"
          f"待删 {len(held)} 只 {sum(len(c['drop_dates']) for c in held.values())} 天")
    for t, c in plan.items():
        tag = "删" if t in do else ("待删" if t in held else "—")
        why = "" if t in do else (" 缺迁移标记" if not c["marker"] else " 快照读不了" if c["blocked"]
                                   else f" 删完 {c['days_after']} 天 < {H.IV_RANK_MIN_DAYS}，还差 {c['need']} 个扫描日")
        mm = f"；值对不上不删 {len(c['mismatch'])} 天" if c["mismatch"] else ""
        print(f"  {t:6} {tag:3} {len(c['drop_dates']):2} 天  {c['days_before']} → {c['days_after']}{why}{mm}")
    if not a.apply:
        print("dry-run：未写任何文件（加 --apply --backup-dir <新目录> 执行）")
        return 0
    if not do:
        print("没有可删的票，未写任何文件")
        return 0
    if not a.backup_dir:
        raise SystemExit("--apply 必须给 --backup-dir")
    if scan_running():
        raise SystemExit("有扫描进程在跑（它会往索引追加当天的 IV）——等它跑完再执行")

    import ledger_io
    bk = Path(a.backup_dir)
    bk.mkdir(parents=True, exist_ok=False)
    for c in do.values():
        shutil.copy2(c["file"], bk / c["file"].name)
    manifest = {"removed": {t: [r for r in c["rows"] if r["date"] in set(c["drop_dates"])] for t, c in do.items()},
                "held": {t: {"dates": c["drop_dates"], "days_after": c["days_after"], "need": c["need"]}
                         for t, c in held.items()},
                "mismatch_kept": {t: c["mismatch"] for t, c in plan.items() if c["mismatch"]},
                "rule": {"min_days": H.IV_RANK_MIN_DAYS, "match_tol": MATCH_TOL}}
    (bk / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    for c in do.values():
        gone = set(c["drop_dates"])
        ledger_io.write_jsonl(c["file"], [r for r in c["rows"] if r["date"] not in gone])
    print(f"已执行；原文件与清单在 {bk}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
