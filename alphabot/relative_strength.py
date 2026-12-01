"""标的「价格」页的相对 SPY 强弱线（v0.45.839）：（个股 ÷ 起点）÷（SPY ÷ 起点）× 100，窗口第一天 = 100。

用户 2026-11-30 从 TradingView 的功能里挑的第三项（对应 TradingView 里输入「NVDA/SPY」看到的形状）。只展示：
不进评分、不进账本、不给「跑赢 = 该买」之类的解读。

口径：
· **复权日线**（yfinance `auto_adjust=True`：拆股 + 分红），经全仓唯一入口 `yf_daily`（来源 `alphabot_relative_strength`）。
  不用页面 K 线那份 Twelve Data 日线——那份**未复权**，拆股那天比值会凭空跳一截、除息日会小幅错位。
· 两边按**日期交集**对齐；窗口内只有一边有的日子计数写出来，不补、不插值。
· 只用**已收盘的交易日**（`last_completed` 之后的那根——盘中还在走的——丢掉并说明）。
· **不扣 β**：β 高的票在涨市里天然跑赢，这条线说明不了「有超额收益」（页面写明）。

纯函数（`build` / `period_returns` / `align`）不联网、不读写文件、不看时钟（守卫 `TestPurity`）；取数在 `fetch_closes`。
"""
from __future__ import annotations

import math
from typing import Callable, Dict, List, Optional, Tuple

BENCH = "SPY"
RULES = {
    "max_points": 120,       # 与价格页日 K 线同一窗口长度（Twelve Data 共享窗口 120 根）
    "min_points": 21,        # 交集少于这么多根 ⇒ 不画（连 20 日区间都算不出）
    "periods": [20, 60],     # 下面那行数字：近 20 / 60 个交易日 + 整个窗口
    "period": "1y",          # 取多长的复权日线（够切 120 根交易日）
}

NOTES = {
    "beta": "比值线没扣 β：β 高的票在涨市里本来就容易跑赢、跌市里容易跑输，线往上不等于「有超额收益」。",
    "adjusted": "线用拆股 + 分红复权的收盘（yfinance），上面的 K 线是未复权的 Twelve Data 收盘——除息日附近两者会差一点，拆股日 K 线会跳、这条线不跳。",
    "read": "往上 = 这段时间跑赢 SPY，往下 = 跑输；平 = 和大盘同涨同跌。只是展示，不是买卖信号。",
}

REASONS = {
    "is_bench": "这就是基准 SPY 本身，比值恒为 100。",
    "index_not_supported": "指数（SPX / XSP）暂不做：Yahoo 上的写法没验证过，而且和 SPY 比几乎是一条直线。",
    "too_short": f"两边都有的交易日不到 {RULES['min_points']} 天，不画。",
    "stock_unavailable": "这只票的复权日线没取到。",
    "bench_unavailable": "SPY 的复权日线没取到。",
    "rate_limited": "Yahoo 限流，稍后再打开这页。",
}


def align(stock: Dict[str, float], bench: Dict[str, float], last_completed: Optional[str]
          ) -> Tuple[List[Tuple[str, float, float]], dict]:
    """按日期交集对齐，只留 ≤ `last_completed` 的、两个价都是正有限数的。返回 (升序 [(日期, 个股, SPY)], 计数)。"""
    def ok(v) -> bool:
        return isinstance(v, (int, float)) and math.isfinite(v) and v > 0
    s = {d: v for d, v in stock.items() if ok(v)}
    b = {d: v for d, v in bench.items() if ok(v)}
    forming = sorted({d for d in set(s) | set(b) if last_completed and d > last_completed})
    if last_completed:
        s = {d: v for d, v in s.items() if d <= last_completed}
        b = {d: v for d, v in b.items() if d <= last_completed}
    common = sorted(set(s) & set(b))
    rows = [(d, s[d], b[d]) for d in common][-RULES["max_points"]:]
    start = rows[0][0] if rows else None
    counts = {"stock_only": sorted(d for d in s if d not in b and start and d >= start),
              "bench_only": sorted(d for d in b if d not in s and start and d >= start),
              "forming_dropped": forming}
    return rows, counts


def _pct(a: float, b: float) -> float:
    return round((b / a - 1.0) * 100.0, 2)


def period_returns(rows: List[Tuple[str, float, float]]) -> List[dict]:
    """近 N 个交易日（N ∈ RULES["periods"]，再加整个窗口）：个股涨跌 %、SPY 涨跌 %、差（百分点）、比值变化 %。
    N 天 = 从倒数第 N+1 根到最后一根。根数不够的那档不出。"""
    out = []
    spans = [n for n in RULES["periods"] if n < len(rows) - 1] + [len(rows) - 1]
    for n in dict.fromkeys(spans):
        if n <= 0:
            continue
        d0, s0, b0 = rows[-1 - n]
        _, s1, b1 = rows[-1]
        sp, bp = _pct(s0, s1), _pct(b0, b1)
        out.append({"days": n, "start": d0, "whole": n == len(rows) - 1, "stock_pct": sp, "bench_pct": bp,
                    "diff_pp": round(sp - bp, 2), "ratio_pct": _pct(s0 / b0, s1 / b1)})
    return out


def build(stock: Optional[Dict[str, float]], bench: Optional[Dict[str, float]], *, ticker: str,
          last_completed: Optional[str]) -> dict:
    """组装页面要的结果。`stock` / `bench` 为 None ⇒ 对应一边没取到。"""
    base = {"ticker": ticker, "bench": BENCH, "rules": dict(RULES), "notes": dict(NOTES), "reasons": dict(REASONS)}
    if ticker == BENCH:
        return {**base, "available": False, "reason": "is_bench"}
    if ticker.startswith("_"):
        return {**base, "available": False, "reason": "index_not_supported"}
    if not stock:
        return {**base, "available": False, "reason": "stock_unavailable"}
    if not bench:
        return {**base, "available": False, "reason": "bench_unavailable"}
    rows, counts = align(stock, bench, last_completed)
    if len(rows) < RULES["min_points"]:
        return {**base, "available": False, "reason": "too_short", "n": len(rows), "counts": counts}
    _, s0, b0 = rows[0]
    pts = [{"date": d, "rs": round((s / s0) / (b / b0) * 100.0, 3),
            "stock_pct": _pct(s0, s), "bench_pct": _pct(b0, b)} for d, s, b in rows]
    return {**base, "available": True, "start": rows[0][0], "end": rows[-1][0], "n": len(rows),
            "points": pts, "periods": period_returns(rows), "counts": counts, "last_completed": last_completed}


# ── 取数（不纯）──────────────────────────────────────────────────────────────

def _fetch(yf_module, symbol: str, ensure: Callable[[], None]) -> Dict[str, float]:
    import yf_daily  # noqa: PLC0415
    from alphabot import beta_long as BL  # noqa: PLC0415
    ensure()
    # 末根是不是公司行动空行不用管：只按日期取、并截到最近已收盘那场（登记的策略 = ignore）。source 必须是字面量（守卫按字面量核对注册表）
    hist, _ = yf_daily.history(yf_module.Ticker(symbol), source="alphabot_relative_strength", period=RULES["period"],
                               auto_adjust=True)
    return BL._closes_from_history(hist)


def fetch_closes(symbol: str, *, yf_module=None) -> Tuple[Optional[Dict[str, float]], dict]:
    """复权收盘 `({日期: 收盘}, {reason, retry_after_sec?})`。`reason` 为 None = 取到了。永不抛。
    `yf_module` 只给测试注入（注入时不装限流闸）。"""
    from alphabot import beta_long as BL  # noqa: PLC0415
    ensure: Callable[[], None] = lambda: None  # noqa: E731
    try:
        if yf_module is None:
            import yfinance as yf_module  # noqa: PLC0415
            try:
                from yf_gate import ensure  # noqa: PLC0415
            except Exception:  # noqa: BLE001 - 闸门不可得不阻断（与 price_ohlc / sector_map 同）
                pass
        rows = _fetch(yf_module, symbol, ensure)
    except Exception as exc:  # noqa: BLE001 - 取不到只是这块画不出，页面照实写
        if BL._rate_limited(exc):
            return None, {"reason": "rate_limited", "retry_after_sec": BL._retry_after()}
        return None, {"reason": f"exception:{type(exc).__name__}"}
    return (rows or None), {"reason": None if rows else "empty"}
