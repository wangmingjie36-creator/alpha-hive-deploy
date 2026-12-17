"""接货账本的多腿仓位（v0.45.877，规则 v7）：持股自动对冲 + 牛市价差。纯函数，不读写文件、不联网；由 `sell_put_wheel` 调用。

用户 2026-12-16 定的：用接货账本的剩余现金自动开仓；对冲「只买保护、不卖 call」「预算内亏得最少」；「还有其他的策略都加进自动开仓」。
其余每个数（比例、期限、预算、趋势条件）都是落口径时定的**主观常数，没有一个经过检验**，见 `experiments/sell_put_wheel_prereg.md` §2.8 / §6 v7。

三种仓位（`kind`）
----
  · `hedge`     接来的持股没有保护时：在「买 put」与「熊市 put 价差」里选（`pick_hedge`）；
  · `bull_put`  卖高买低的 put 价差（收权利金，最多亏 = 宽度 − 收到的）；
  · `bull_call` 买低卖高的 call 价差（付权利金，最多亏 = 付出的）。

口径
----
  · 买按 ask、卖按 bid；每条腿都要过账本的流动性判据（调用方传 `liquid`）。
  · 一笔的几条腿同一天开、同一天到期、**整笔按到期内在价值现金结算**：不交割股票、不建模提前行权。买入的 put 到期价内时
    收内在价值的现金，持股不动（与「按行权价卖出股票再买回」等价，差一次点差）。
  · 没有提前平仓、没有止盈止损；持股先被叫走时，对冲腿照样留到到期（净付型，没有额外担保）。

⚠️ 不放进 lot 的 `put` / `call` 字段：那两个字段会触发 90% 自动买回、到期接货、担保占用与「已卖 call」判断。
"""
from __future__ import annotations

import math
from datetime import date
from typing import Callable, Dict, List, Optional, Sequence, Tuple

CONTRACT = 100

CONFIG: Dict[str, object] = {
    # ── 对冲（只管接来的持股；每 100 股 1 张）──
    "hedge_dte_range": (45, 90), "hedge_target_dte": 60,
    "hedge_long_pct": 92.0,            # 买入的 put：现价的 92%
    "hedge_short_pct": 75.0,           # 价差里卖出的 put：现价的 75%
    "hedge_max_cost_pct": 5.0,         # 单次净花费 ≤ 持股市值的 5%，超过的结构不参选
    "hedge_shocks_pct": (-10, -20, -30, -40),   # 「亏得最少」= 到期跌这几档时的平均盈亏（含股票、含花费）最高
    "hedge_year_cap_pct": 10.0,        # 每笔持股任意 365 天内净花费 ≤ 接货金额的 10%
    # ── 牛市价差（只在新开仓名单里；每种同时只持一笔）──
    "bull_put_dte_range": (30, 50), "bull_put_target_dte": 40,
    "bull_put_short_pct": 92.0, "bull_put_long_pct": 82.0,
    "bull_put_min_credit_pct": 15.0,   # 收到的 ÷ 宽度，低于它不开
    "bull_call_dte_range": (45, 90), "bull_call_target_dte": 60,
    "bull_call_long_pct": 100.0, "bull_call_short_pct": 117.0,
    "bull_call_max_debit_pct": 45.0,   # 付出的 ÷ 宽度，高于它不开
    "bull_max_loss_nav_pct": 2.0,      # 一笔的最大亏损 ≤ 净值的 2%，张数按它装满
    "trend_window": 20,                # 最近一个已收盘场次的收盘 ≥ 这么多个收盘的均值才开
    # ── 共用 ──
    "strike_tol_pct": 4.0,             # 最近一档离目标超过现价的这个比例 ⇒ 没有合适的行权价
}

KINDS = ("hedge", "bull_put", "bull_call")
BULL_KINDS = ("bull_put", "bull_call")
STRUCTURE_ZH = {"put": "保护性 put", "put_spread": "熊市 put 价差", "bull_put": "牛市 put 价差", "bull_call": "牛市 call 价差"}

Liquid = Callable[[dict], Tuple[bool, Optional[str]]]


def public_rules() -> dict:
    return {k: (list(v) if isinstance(v, tuple) else v) for k, v in CONFIG.items()}


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _dte(as_of: str, expiry: str) -> Optional[int]:
    try:
        return (date.fromisoformat(str(expiry)[:10]) - date.fromisoformat(str(as_of)[:10])).days
    except (TypeError, ValueError):
        return None


def intrinsic(cp: str, strike: float, s: float) -> float:
    return max(s - strike, 0.0) if cp == "C" else max(strike - s, 0.0)


def value_at(legs: Sequence[dict], s: float) -> float:
    """到期时标的在 s，每股的合计内在价值（买入为正、卖出为负）。"""
    return sum(l["qty"] * intrinsic(l["cp"], l["strike"], s) for l in legs)


def net_cost(legs: Sequence[dict]) -> float:
    """每股净付（正 = 付出，负 = 收到）。"""
    return sum(l["qty"] * l["price"] for l in legs)


def max_loss(legs: Sequence[dict]) -> float:
    """每股到期最多亏多少。到期值是分段线性，卖出的 call 都有更低的买入 call 盖住 ⇒ 最低点必在 0 或某个行权价上。"""
    cost = net_cost(legs)
    return max(0.0, cost - min(value_at(legs, s) for s in [0.0, *(l["strike"] for l in legs)]))


def collateral_usd(pos: dict) -> float:
    """要留住的现金：净收型价差到期最多要付出的钱（宽度）。净付型付过就没有后续义务 ⇒ 0。"""
    legs = pos["legs"]
    worst = min(value_at(legs, s) for s in [0.0, *(l["strike"] for l in legs)])
    return max(0.0, -worst) * CONTRACT * int(pos["contracts"])


def risk_usd(pos: dict) -> float:
    """占 60% 总额度的那部分：牛市价差算最大亏损；对冲是减风险的，不占额度。"""
    return 0.0 if pos["kind"] == "hedge" else max_loss(pos["legs"]) * CONTRACT * int(pos["contracts"])


def _leg(c: dict, qty: int) -> dict:
    bid, ask = float(c["bid"]), float(c["ask"])
    return {"symbol": c["symbol"], "cp": c["cp"], "strike": float(c["strike"]), "qty": qty, "bid": bid, "ask": ask,
            "price": ask if qty > 0 else bid, "iv_pct": round(_num(c.get("iv")) * 100, 2) if _num(c.get("iv")) else None,
            "delta": _num(c.get("delta"))}


def _books(contracts: Sequence[dict], cp: str, as_of: str, rng, target: int, liquid: Liquid) -> List[Tuple[str, int, List[dict]]]:
    """窗口内每个到期日的合格合约，离目标天数近的在前（同距取更晚）。"""
    by: Dict[str, List[dict]] = {}
    for c in contracts:
        d = _dte(as_of, c.get("expiry")) if c.get("cp") == cp else None
        if d is not None and rng[0] <= d <= rng[1]:
            rows = by.setdefault(str(c["expiry"])[:10], [])
            if _num(c.get("strike")) is not None and liquid(c)[0]:
                rows.append(c)
    return sorted(((e, _dte(as_of, e), rows) for e, rows in by.items()), key=lambda x: (abs(x[1] - target), -x[1]))


def _nearest(book: Sequence[dict], target: float, tol: float) -> Optional[dict]:
    near = [c for c in book if abs(c["strike"] - target) <= tol + 1e-9]
    return min(near, key=lambda c: (abs(c["strike"] - target), c["strike"])) if near else None


# ── 对冲 ────────────────────────────────────────────────────────────────────────────

def pick_hedge(contracts: Sequence[dict], spot: float, as_of: str, liquid: Liquid,
               year_room: Optional[float] = None) -> Tuple[Optional[dict], Optional[str], dict]:
    """给持股选保护。→ (选中的 {structure, expiry, dte, legs} | None, 原因码 | None, {"considered": [...]})。

    到期日：离目标天数最近、两种结构都凑得齐的；没有就取最近的、凑得出一种的。然后在那个到期日里：净花费 ≤ 持股市值 5%
    的结构，取「到期跌 10 / 20 / 30 / 40% 的平均盈亏」最高的（同分取花费低的）。`year_room` = 这笔持股本年度还能花多少（每股）。"""
    tol = spot * float(CONFIG["strike_tol_pct"]) / 100
    books = _books(contracts, "P", as_of, CONFIG["hedge_dte_range"], int(CONFIG["hedge_target_dte"]), liquid)
    if not books:
        return None, "no_expiry", {"considered": []}
    best = None
    for expiry, dte, book in books:
        lo = _nearest(book, spot * float(CONFIG["hedge_long_pct"]) / 100, tol)
        sh = _nearest(book, spot * float(CONFIG["hedge_short_pct"]) / 100, tol)
        found = []
        if lo is not None:
            found.append(("put", [_leg(lo, 1)]))
            if sh is not None and sh["strike"] < lo["strike"]:
                found.append(("put_spread", [_leg(lo, 1), _leg(sh, -1)]))
        if found and (best is None or len(found) > len(best[2])):
            best = (expiry, dte, found)
        if best is not None and len(best[2]) == 2:
            break
    if best is None:
        return None, "no_spread_strike", {"considered": []}
    expiry, dte, found = best
    shocks = CONFIG["hedge_shocks_pct"]
    considered = []
    for sid, legs in found:
        cost = net_cost(legs)
        if cost <= 0:           # 买高卖低反而收钱 ⇒ 两条腿的报价对不上，不拿它成交
            considered.append({"structure": sid, "cost": round(cost, 4), "cost_pct": round(cost / spot * 100, 2), "avg_down_pnl": None,
                               "excluded": "bad_quote", "_legs": legs})
            continue
        avg = sum(spot * p / 100 + value_at(legs, spot * (1 + p / 100)) - cost for p in shocks) / len(shocks)
        pct = cost / spot * 100
        why = ("hedge_over_budget" if pct > float(CONFIG["hedge_max_cost_pct"]) + 1e-9 else
               "hedge_year_cap" if year_room is not None and cost > year_room + 1e-9 else None)
        considered.append({"structure": sid, "cost": round(cost, 4), "cost_pct": round(pct, 2),
                           "avg_down_pnl": round(avg, 4), "excluded": why, "_legs": legs})
    info = {"considered": [{k: v for k, v in c.items() if k != "_legs"} for c in considered], "expiry": expiry}
    ok = [c for c in considered if c["excluded"] is None]
    if not ok:
        # 有一种只差年度上限 ⇒ 报年度上限（单次预算那关它过了）
        codes = [c["excluded"] for c in considered]
        return None, next(w for w in ("hedge_year_cap", "hedge_over_budget", "bad_quote") if w in codes), info
    c = max(ok, key=lambda x: (x["avg_down_pnl"], -x["cost"]))
    return {"structure": c["structure"], "expiry": expiry, "dte": dte, "legs": c["_legs"]}, None, info


def hedge_spent(events: Sequence[dict], for_cycle: str, as_of: str) -> float:
    """这笔持股最近 365 天内开的对冲的净花费（美元）= 开仓付出 − 到期收回。"""
    opened = {e["cycle"]: _num(e.get("net_cost_usd")) or 0.0 for e in events
              if e.get("event") == "spread_opened" and e.get("kind") == "hedge" and e.get("for_cycle") == for_cycle
              and 0 <= (_dte(e["date"], as_of) if _dte(e["date"], as_of) is not None else -1) < 365}
    # 按循环号去重：上一轮写了事件、没写完持仓就断了 ⇒ 重跑时同一笔结算既在文件里又在内存里
    back = {e["cycle"]: _num(e.get("settle_value_usd")) or 0.0 for e in events
            if e.get("event") == "spread_settled" and e.get("cycle") in opened}
    return sum(opened.values()) - sum(back.values())


# ── 牛市价差 ────────────────────────────────────────────────────────────────────────

def trend_ok(close, sma) -> Optional[bool]:
    """最近一个已收盘场次的收盘 ≥ 均线。缺任何一个 ⇒ None（判不了，不开）。"""
    c, m = _num(close), _num(sma)
    return None if c is None or m is None else c >= m - 1e-9


def pick_bull(kind: str, contracts: Sequence[dict], spot: float, as_of: str, liquid: Liquid) -> Tuple[Optional[dict], Optional[str]]:
    """牛市价差选哪两张：离目标天数最近、两条腿都凑得齐的到期日；再过价格门槛。"""
    cp = "P" if kind == "bull_put" else "C"
    tol = spot * float(CONFIG["strike_tol_pct"]) / 100
    books = _books(contracts, cp, as_of, CONFIG[f"{kind}_dte_range"], int(CONFIG[f"{kind}_target_dte"]), liquid)
    if not books:
        return None, "no_expiry"
    for expiry, dte, book in books:
        lo = _nearest(book, spot * float(CONFIG[f"{kind}_long_pct"]) / 100, tol)
        sh = _nearest(book, spot * float(CONFIG[f"{kind}_short_pct"]) / 100, tol)
        if lo is None or sh is None or (sh["strike"] <= lo["strike"]):      # 两种牛市价差都是「卖出的行权价更高」
            continue
        legs = [_leg(lo, 1), _leg(sh, -1)]
        pct = net_cost(legs) / (sh["strike"] - lo["strike"]) * 100
        if kind == "bull_put" and -pct < float(CONFIG["bull_put_min_credit_pct"]) - 1e-9:
            return None, "thin_credit"
        if kind == "bull_call" and not 0 < pct <= float(CONFIG["bull_call_max_debit_pct"]) + 1e-9:
            return None, "pricey_debit"
        return {"structure": kind, "expiry": expiry, "dte": dte, "legs": legs}, None
    return None, "no_spread_strike"


def bull_size(legs: Sequence[dict], nav: float, room: float, free_cash: float) -> Tuple[int, Optional[str]]:
    """张数：最大亏损 ≤ 净值 2%、≤ 总额度剩下的、也付得起（净收型要留住宽度，收到的可以算进去 ⇒ 同样是最大亏损）。"""
    per = max_loss(legs) * CONTRACT
    if per <= 0:
        return 0, "bad_quote"
    for limit, why in ((nav * float(CONFIG["bull_max_loss_nav_pct"]) / 100, "risk_budget"), (room, "total_cap"), (free_cash, "no_cash")):
        if limit < per - 1e-9:
            return 0, why
    return int(math.floor(min(nav * float(CONFIG["bull_max_loss_nav_pct"]) / 100, room, free_cash) / per + 1e-9)), None
