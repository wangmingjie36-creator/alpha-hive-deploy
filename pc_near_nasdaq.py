"""不过滤近端 P/C 的 Nasdaq 补算（v0.45.823）——只展示，不进评分。

v0.45.819 的不过滤近端 P/C（≤45 天全部到期日、行权价不过滤、OI 直接相加、不含当天到期）只在主链来自 CBOE 时算。
2026-11 起一批票的 CBOE 文件长期停更（11-28 查：源站 `last-modified` 就停在 11-23 / 11-20，绕开缓存也拿不到新的），
这些票的主链走 yfinance、只拉了 4 个到期日，于是 11-25 生产 30 只里 18 只没有这个读数。

为什么是 Nasdaq、不是 Yahoo（用户 11-28 定）
-------------------------------------------
- 11-28 实测 6 只 CBOE 新鲜的票（NVDA / TSLA / NEE / AAPL / AMZN / META）整窗逐合约对照：5 只与 CBOE **逐合约完全相同**；
  NVDA 是 Nasdaq 多列了 274 个 CBOE 文件里没有的合约（12-18 的 490 / 500 等高行权价），P/C 0.751 对 CBOE 0.758，
  两边都有的合约 OI 一个不差。
- Yahoo 在大链上会把一部分合约的 OI 发成 0（NVDA 12-18：CBOE 有 OI 的 485 个里 170 个是 0，两次请求同一批）；
  17 只陈旧票上偏差多在 0.03 以内，但 TMUS 0.631 → 0.757。
- 一只票一个请求拿全部到期日（Yahoo 一个到期日一个请求、还要排 `yf_gate` 的全局桶）。
- ⚠️ 这是 nasdaq.com 网页前端用的接口，不是公开 API：格式可能变、可能被封。

护栏（每一条都写进结果，不无声跳过——「谁会红」）
------------------------------------------------
- **每轮 canary**：Nasdaq 的返回里没有逐合约成交时间，单看它判断不了 OI 是不是这一场的。所以每轮先挑一只本轮
  `chain_source == "cboe"` 的票，Nasdaq 与 CBOE 在 ≤45 天窗口逐合约比 OI：CBOE 有 OI 的合约在 Nasdaq 缺了或数不同的
  超过 `CANARY_MAX_MISMATCH_FRACTION` ⇒ 整步不写（`canary_mismatch`）；挑不出能比的票（CBOE 全陈旧）⇒ 整步不写
  （`no_canary`）；canary 的 Nasdaq 请求失败 ⇒ 整步不写（`canary_failed`）。
  ⚠️ canary 防的是**接口整体坏掉**（格式变了、OI 整体陈旧、解析错位）；**单只票的 OI 陈旧防不住**。
- **数据所属交易日**：返回里的 `AS OF` 是正股最后成交日，有值且 ≠ 应有交易日 ⇒ `stale_vintage`；为空（BRK.B 就是）⇒
  再取一次 `/info` 的 `lastTradeTimestamp`；仍为空 ⇒ 照算、结果里 `as_of` 记 None（计数 `as_of_unknown`）。
- **行数对账**：`totalRecord ≠ 行数` ⇒ `truncated`（limit 截断会无声少算到期日）；有行权价但解析不出合约符号的行 ⇒
  `unparsed_rows`（整只不算，不跳过）。
- **合约符号**：从 `drillDownURL` 末段取（root 用 `-` 补到 6 位：`nvda--`、`cvx---`），拼回标准 OCC 交给
  `cboe_options.pc_near_unfiltered`——汇总只有那一份公式；`_parse_occ` 照旧挡掉 CVX1 这类带数字的调整合约 root。
  root 与标的对不上（去掉 `.` `-` 后）且不是「标的 + 数字」⇒ 不算进来、计 `foreign_root`。年份取符号里的 yymmdd。
- **403 / 429 ⇒ 整步停**（`nasdaq_blocked`），不重试；别的网络错误重试 `FETCH_RETRIES` 次，仍失败只记这一只（`fetch_failed`）。
  返回了但内容不成形（`data` 不是 dict）同样重试 `FETCH_RETRIES` 次，仍不成形记 `bad_payload`（v0.45.838：11-30 生产
  BRK-B 一次空内容就放弃，事后重取正常——只包住抛异常的那条路，漏了「200 但内容空」那条）。
- **两道时间闸**：开跑前扫描已用时间 + 本步预算超过编排器 Step 2 超时的 `ELAPSED_SKIP_FRACTION` ⇒ 整步跳过
  （`skipped_late`）；开跑后墙钟超过 `BUDGET_S` ⇒ 剩下的票记 `budget_exhausted`（过线后不再重试、不再补取 `/info`，
  最多越线一个请求）。
- **补跑旧日期不补**（`past_report_date`）：`--date` 补跑的报告日期早于此刻的交易日 ⇒ 整步不补。
- 取数持 `http_gate.https_gate`（全进程出站串行）。

放在哪：`alpha_hive_daily_report._save_output_files` 里，ML 报告之后、生成 index.html 之前（评分早已算完；
渲染读 `.swarm_results_<日>.json`，所以补完要原子写回那个文件）。只写 OracleBee `details` 的两个展示键。

未验证（待验证）：生产扫描那一刻（扫描日盘后）Nasdaq 的 OI 与 CBOE 是否同步——11-28 的对照是周末做的；canary 每轮会量。
"""
from __future__ import annotations

import gzip
import json
import logging
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

_log = logging.getLogger("alpha_hive.pc_near_nasdaq")
ET = ZoneInfo("America/New_York")

CHAIN_URL = ("https://api.nasdaq.com/api/quote/{sym}/option-chain?assetclass=stocks&limit=10000"
             "&fromdate={start}&todate={end}&excode=oprac&callput=callput&money=all&type=all")
INFO_URL = "https://api.nasdaq.com/api/quote/{sym}/info?assetclass=stocks"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/120 Safari/537.36",
           "Accept": "application/json, text/plain, */*", "Accept-Encoding": "gzip",
           "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"}

#: 本步墙钟上限（秒）。约 20 个请求（canary 1 + 每只 1，`AS OF` 为空的再加 1）；11-29 实测 15 个请求 94 秒（每个约 6 秒），
#: 90 秒只补上 18 只里的 13 只。Step 2 余量：11-25 实测约 2600s / 超时 5400s，跳过线 0.6×5400 = 3240s，放得下。
BUDGET_S = 240.0
#: 开跑前「已用 + 预算」超过 Step 2 超时的这个比例 ⇒ 整步跳过。告警线是 0.75（`alert_manager.STEP2_BUDGET_USED_P1`），
#: `tests/test_alert_step2_budget.py` 要求正常日离告警线 ≥1.25 倍（即 ≤0.6）——补算不许把正常日推过这条。
ELAPSED_SKIP_FRACTION = 0.6
REQUEST_TIMEOUT_S = 30
#: 两次请求之间至少隔这么久（秒）：不给对端限流器加压。
PACE_S = 0.5
#: canary：CBOE 有 OI 的合约里，Nasdaq 缺了或数不同的占比超过它 ⇒ 判不一致。11-28 实测 6 只都是 0。
CANARY_MAX_MISMATCH_FRACTION = 0.01
#: 非 403 / 429 的网络错误（超时、SSL EOF……）重试几次。11-29 实测 20 个请求里 CVX 撞了一次 SSL EOF。
FETCH_RETRIES = 1
#: canary 最多试几只 CBOE 票（前一只的 CBOE 取不到 / 陈旧才试下一只）。
CANARY_CANDIDATES = 2

REASONS = ("ok", "nasdaq_blocked", "budget_exhausted", "skipped_late", "past_report_date", "no_canary", "canary_mismatch",
           "canary_failed", "fetch_failed", "bad_payload", "truncated", "unparsed_rows", "stale_vintage",
           "no_call_oi", "exception")

_DRILL = re.compile(r"/([a-z0-9]+)-*(\d{6})([cp])(\d{8})$")
_AS_OF = re.compile(r"AS OF ([A-Z][a-z]{2}|[A-Z]{3}) (\d{1,2}), (\d{4})", re.I)
_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV",
                                       "DEC"), start=1)}

_stats: Optional[Dict] = None


class NasdaqBlocked(RuntimeError):
    """403 / 429：对端在拒我们。整步停，不重试。"""


def step2_timeout_s(n_tickers: int) -> int:
    """编排器的 Step 2 超时：`STEP2_TIMEOUT=$(( TICKER_COUNT * 180 ))`、下限 1800（`scripts/alpha-hive-orchestrator.sh`）。
    两边各写一份——`tests/test_pc_near_nasdaq.py` 读编排器源码钉住，改一边另一边会红。"""
    return max(1800, int(n_tickers) * 180)


def stats() -> Optional[Dict]:
    """本进程最近一次补算的计数（`scan_timing.counters()["pc_near_nasdaq"]`）；没跑过 ⇒ None（不是 {}）。"""
    if _stats is None:
        return None
    return {**_stats, "reasons": dict(_stats["reasons"]),
            "canary": dict(_stats["canary"]) if _stats.get("canary") else None}


def nasdaq_symbol(ticker: str) -> str:
    """URL 里用的写法：BRK-B → BRK.B。"""
    return ticker.upper().replace("-", ".")


def occ_root(ticker: str) -> str:
    """OCC root：BRK-B → BRKB。"""
    return re.sub(r"[.\-]", "", ticker.upper())


def http_get_json(url: str, timeout: float = REQUEST_TIMEOUT_S) -> dict:
    """GET → JSON。403 / 429 抛 `NasdaqBlocked`，别的错误照原样抛。"""
    # 不用 `urlopen_gated`：它只回 bytes、丢了响应头，而我们要按 Content-Encoding 解 gzip。
    # 同一把闸门（`https_gate`），持锁期间把数据读完。
    from http_gate import https_gate
    req = urllib.request.Request(url, headers=dict(HEADERS))
    try:
        with https_gate():
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").strip().lower()
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise NasdaqBlocked(f"HTTP {e.code}") from e
        raise
    if enc in ("gzip", "x-gzip"):
        raw = gzip.decompress(raw)
    return json.loads(raw)


def _parse_date(s) -> Optional[str]:
    """`AS OF NOV 27, 2026` / `Nov 27, 2026` → `2026-11-27`；认不出 ⇒ None。"""
    if not s:
        return None
    m = _AS_OF.search(str(s)) or re.search(r"([A-Za-z]{3})[a-z]* (\d{1,2}), (\d{4})", str(s))
    if not m:
        return None
    mon = _MONTHS.get(m.group(1)[:3].upper())
    if not mon:
        return None
    try:
        return date(int(m.group(3)), mon, int(m.group(2))).isoformat()
    except ValueError:
        return None


def _clean_oi(v):
    """Nasdaq 的 OI 是字符串（`"2,384"`）；空 / `--` ⇒ 0；其余去千分位原样交给汇总函数（读不成数的由它计 `bad_oi`）。"""
    if v is None:
        return 0
    s = str(v).strip().replace(",", "")
    return 0 if s in ("", "--", "N/A") else s


def parse_chain(payload: dict, ticker: str) -> Tuple[List[dict], Dict]:
    """纯函数：Nasdaq 期权链 JSON → (CBOE 同形的 `[{option, open_interest}]`, 体检信息)。

    体检信息：`total`（totalRecord）、`rows`、`unparsed`（有行权价但解析不出符号）、`foreign_root`、`as_of`。"""
    data = (payload or {}).get("data") or {}
    rows = ((data.get("table") or {}).get("rows")) or []
    want = occ_root(ticker)
    opts: List[dict] = []
    unparsed = foreign = 0
    for r in rows:
        if not isinstance(r, dict) or not r.get("strike"):
            continue                                   # 到期日分组的标题行
        m = _DRILL.search(r.get("drillDownURL") or "")
        if not m:
            unparsed += 1
            continue
        root, ymd, _cp, k8 = m.groups()
        root = root.upper()
        if root != want and not re.fullmatch(re.escape(want) + r"\d+", root):
            foreign += 1
            continue
        for cp, col in (("C", "c_Openinterest"), ("P", "p_Openinterest")):
            opts.append({"option": f"{root}{ymd}{cp}{k8}", "open_interest": _clean_oi(r.get(col))})
    total = data.get("totalRecord")
    try:
        total = int(str(total).replace(",", "")) if total is not None else None
    except ValueError:
        total = None
    return opts, {"total": total, "rows": len(rows), "unparsed": unparsed, "foreign_root": foreign,
                  "as_of": _parse_date(data.get("lastTrade"))}


def window_oi(options: List[dict], base: date, window_days: int) -> Dict[str, int]:
    """纯函数：窗口（DTE 1～window_days）内、OCC 可解析的合约 → {符号: OI}；OI 读不成数的不收。"""
    import cboe_options as CO
    out: Dict[str, int] = {}
    for o in options or []:
        p = CO._parse_occ(o.get("option", ""))
        if not p:
            continue
        try:
            dte = (date.fromisoformat(p[0]) - base).days
            oi = int(o.get("open_interest") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if 1 <= dte <= window_days:
            out[o["option"]] = oi
    return out


def canary_compare(cboe_options: List[dict], nasdaq_options: List[dict], base: date, window_days: int) -> Dict:
    """纯函数：CBOE 有 OI 的合约里，Nasdaq 缺了 / 数不同的有几个。Nasdaq 多出来的合约不算不一致（NVDA 实测会多列）。"""
    cb = {s: v for s, v in window_oi(cboe_options, base, window_days).items() if v > 0}
    na = window_oi(nasdaq_options, base, window_days)
    missing = sum(1 for s in cb if s not in na)
    differ = sum(1 for s, v in cb.items() if s in na and na[s] != v)
    n = len(cb)
    ok = n > 0 and (missing + differ) <= CANARY_MAX_MISMATCH_FRACTION * n
    return {"ok": ok, "n": n, "missing": missing, "differ": differ}


def fetch_one(ticker: str, *, session: str, window_days: int, get_json: Callable[[str], dict],
              out_of_time: Callable[[], bool] = lambda: False) -> Tuple[Optional[dict], str, List[dict]]:
    """单只票：`(结果, "ok", 合约)` 或 `(None, 原因, 合约)`。`NasdaqBlocked` 往上抛（调用方整步停）。
    节流由 `get_json` 负责（`backfill` 传进来的那个每次请求前都按 `PACE_S` 隔开）。
    `out_of_time()` 为真时不再重试、不再补取 `/info`——一只票最多越过预算一个请求（≤ `REQUEST_TIMEOUT_S`）。"""
    import cboe_options as CO
    base = date.fromisoformat(session)
    url = CHAIN_URL.format(sym=nasdaq_symbol(ticker), start=base + timedelta(days=1),
                           end=base + timedelta(days=window_days))
    payload = None
    for attempt in range(1 + FETCH_RETRIES):
        try:
            payload = get_json(url)
        except NasdaqBlocked:
            raise
        except Exception as exc:  # noqa: BLE001
            if attempt < FETCH_RETRIES and not out_of_time():
                _log.info("[%s] Nasdaq 取链失败 %s，重试一次", ticker, type(exc).__name__)
                continue
            _log.warning("[%s] Nasdaq 补算 P/C：取链失败 %s: %s", ticker, type(exc).__name__, exc)
            return None, "fetch_failed", []
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            break
        if attempt < FETCH_RETRIES and not out_of_time():
            _log.info("[%s] Nasdaq 返回内容不成形，重试一次", ticker)
            continue
        _log.warning("[%s] Nasdaq 补算 P/C：返回内容不成形（%s）", ticker, type(payload).__name__)
        return None, "bad_payload", []
    opts, info = parse_chain(payload, ticker)
    if info["total"] is None or info["total"] != info["rows"]:
        _log.warning("[%s] Nasdaq 补算 P/C：totalRecord %s ≠ 行数 %d，不算", ticker, info["total"], info["rows"])
        return None, "truncated", opts
    if info["unparsed"]:
        _log.warning("[%s] Nasdaq 补算 P/C：%d 行解析不出合约符号，整只不算", ticker, info["unparsed"])
        return None, "unparsed_rows", opts
    as_of = info["as_of"]
    if as_of is None and not out_of_time():
        try:
            prim = ((get_json(INFO_URL.format(sym=nasdaq_symbol(ticker))) or {}).get("data") or {}).get(
                "primaryData") or {}
            as_of = _parse_date(prim.get("lastTradeTimestamp"))
        except NasdaqBlocked:
            raise
        except Exception as exc:  # noqa: BLE001
            _log.info("[%s] Nasdaq /info 取不到（%s），as_of 记未知", ticker, type(exc).__name__)
    if as_of is not None and as_of != session:
        _log.warning("[%s] Nasdaq 补算 P/C：AS OF %s ≠ 应有交易日 %s，不算", ticker, as_of, session)
        return None, "stale_vintage", opts
    res = CO.pc_near_unfiltered(opts, base, window_days)
    if res is None:
        return None, "no_call_oi", opts
    return {**res, "source": "nasdaq", "as_of": as_of, "foreign_root": info["foreign_root"]}, "ok", opts


def _details(rec) -> Optional[dict]:
    if not isinstance(rec, dict):
        return None
    det = ((rec.get("agent_details") or {}).get("OracleBeeEcho") or {}).get("details")
    return det if isinstance(det, dict) else None


def backfill(swarm: Dict, *, scan_started_at: Optional[float], now_wall: Optional[float] = None,
             get_json: Optional[Callable[[str], dict]] = None,
             cboe_payload: Optional[Callable[[str], Optional[dict]]] = None,
             clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
             now_et: Optional[datetime] = None, report_date: Optional[str] = None) -> Optional[Dict]:
    """就地补 `swarm[票]["agent_details"]["OracleBeeEcho"]["details"]`：只动 `chain_source != "cboe"` 且值为 None 的票。

    成功 ⇒ `pc_near_unfiltered` = 结果（`source: "nasdaq"`）；没补上 ⇒ 写 `pc_near_unfiltered_reason`（页面据此写原因）。
    `report_date`：这份报告的日期（`--date` 补跑时是那一天）。它早于此刻的交易日 ⇒ 整步不补（`past_report_date`）：
    Nasdaq 只给此刻的数据，拿来补旧日期的报告就是把今天的 OI 记到那天头上。
    返回计数（同 `stats()`）。永不抛。"""
    global _stats
    st = {"targets": 0, "attempted": 0, "ok": 0, "as_of_unknown": 0, "budget_s": BUDGET_S, "elapsed_s": 0.0,
          "requests": 0, "canary": None, "reasons": {}}
    _stats = st

    def _mark(det: dict, reason: str):
        det["pc_near_unfiltered_reason"] = reason
        st["reasons"][reason] = st["reasons"].get(reason, 0) + 1

    targets: List[Tuple[str, dict]] = []
    try:
        canary_pool = []
        for t, r in sorted((swarm or {}).items()):
            det = _details(r)
            if det is None or "pc_near_unfiltered" not in det:
                continue                               # 819 之前的记录 / 没有期权详情：不碰
            if det.get("chain_source") == "cboe":
                if isinstance(det.get("pc_near_unfiltered"), dict):
                    canary_pool.append(t)
                continue
            if det.get("pc_near_unfiltered") is None:
                targets.append((t, det))
        st["targets"] = len(targets)
        if not targets:
            return stats()

        n = sum(1 for r in swarm.values() if isinstance(r, dict))
        now_wall = time.time() if now_wall is None else now_wall
        if scan_started_at is not None:
            elapsed = now_wall - scan_started_at
            if elapsed + BUDGET_S > ELAPSED_SKIP_FRACTION * step2_timeout_s(n):
                _log.warning("Nasdaq 补算 P/C 整步跳过：扫描已用 %.0fs，再加预算 %.0fs 超过 Step 2 超时 %ds 的 %.0f%%"
                             "（%d 只没补）", elapsed, BUDGET_S, step2_timeout_s(n), ELAPSED_SKIP_FRACTION * 100,
                             len(targets))
                for _t, det in targets:
                    _mark(det, "skipped_late")
                return stats()

        import cboe_options as CO
        session = CO.session_date_at(now_et or datetime.now(ET))
        if report_date is not None and report_date < session:
            _log.warning("Nasdaq 补算 P/C 整步跳过：报告日期 %s 早于此刻的交易日 %s（补跑旧日期），%d 只没补",
                         report_date, session, len(targets))
            for _t, det in targets:
                _mark(det, "past_report_date")
            return stats()
        window = CO.PC_NEAR_WINDOW_DAYS
        get_json = get_json or http_get_json
        cboe_payload = cboe_payload or (lambda t: CO._fetch_cboe_payload(t, 15))
        first = {"v": True}

        def _get(url):
            if not first["v"]:
                sleep(PACE_S)
            first["v"] = False
            st["requests"] += 1
            return get_json(url)

        t0 = clock()
        deadline = t0 + BUDGET_S

        def _late():
            return clock() > deadline

        # ── canary ──
        verdict = None
        for ct in canary_pool[:CANARY_CANDIDATES]:
            p = cboe_payload(ct)
            if not p or CO._payload_vintage_date(p) != session:
                continue
            try:
                _res, why, opts = fetch_one(ct, session=session, window_days=window, get_json=_get,
                                            out_of_time=_late)
            except NasdaqBlocked:
                verdict = "nasdaq_blocked"
                st["canary"] = {"ticker": ct, "ok": False, "why": "nasdaq_blocked"}
                break
            if not opts:
                verdict = "canary_failed"
                st["canary"] = {"ticker": ct, "ok": False, "why": why}
                break
            cmp_ = canary_compare(p.get("options") or [], opts, date.fromisoformat(session), window)
            st["canary"] = {"ticker": ct, **cmp_, "why": why}   # why：canary 自己那只算没算出来（不影响判定）
            if not cmp_["ok"]:
                verdict = "canary_mismatch"
                _log.warning("Nasdaq 补算 P/C：canary %s 与 CBOE 不一致（CBOE 有 OI %d 个，Nasdaq 缺 %d、不同 %d），整步不写",
                             ct, cmp_["n"], cmp_["missing"], cmp_["differ"])
            break
        else:
            verdict = "no_canary"            # 一只能比的都没有（候选的 CBOE 取不到 / 不是这一场的）
        if verdict:
            if verdict == "no_canary":
                _log.warning("Nasdaq 补算 P/C：本轮没有能对照的 CBOE 票，整步不写（%d 只没补）", len(targets))
            for _t, det in targets:
                _mark(det, verdict)
            st["elapsed_s"] = round(clock() - t0, 1)
            return stats()

        # ── 逐只补 ──
        stop = None
        for t, det in targets:
            if stop:
                _mark(det, stop)
                continue
            if clock() > deadline:
                stop = "budget_exhausted"
                _mark(det, stop)
                continue
            st["attempted"] += 1
            try:
                res, why, _opts = fetch_one(t, session=session, window_days=window, get_json=_get,
                                            out_of_time=_late)
            except NasdaqBlocked as exc:
                _log.warning("Nasdaq 补算 P/C：%s 被拒（%s），整步停（不重试）", t, exc)
                stop = "nasdaq_blocked"
                _mark(det, stop)
                continue
            except Exception as exc:  # noqa: BLE001
                _log.warning("Nasdaq 补算 P/C：%s 异常 %s: %s", t, type(exc).__name__, exc)
                res, why = None, "exception"
            if res is not None:
                det["pc_near_unfiltered"] = res
                det.pop("pc_near_unfiltered_reason", None)
                st["ok"] += 1
                st["reasons"]["ok"] = st["reasons"].get("ok", 0) + 1
                if res.get("as_of") is None:
                    st["as_of_unknown"] += 1
            else:
                _mark(det, why)
        st["elapsed_s"] = round(clock() - t0, 1)
        lvl = logging.INFO if st["ok"] == st["targets"] else logging.WARNING
        _log.log(lvl, "Nasdaq 补算不过滤 P/C：%d 只待补、补上 %d 只，%d 个请求、用时 %.0fs，canary %s，原因 %s",
                 st["targets"], st["ok"], st["requests"], st["elapsed_s"], st["canary"], st["reasons"])
    except Exception as exc:  # noqa: BLE001 - 展示量的补算绝不能拖垮报告
        _log.warning("Nasdaq 补算 P/C 整步异常 %s: %s", type(exc).__name__, exc)
        for _t, det in targets:
            if det.get("pc_near_unfiltered") is None and "pc_near_unfiltered_reason" not in det:
                _mark(det, "exception")
    return stats()
