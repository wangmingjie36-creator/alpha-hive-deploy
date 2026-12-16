"""Alpha Bot 接货页「期权对冲候选」（v0.45.876）。纯函数：不读写文件、不联网；输入是账本状态与期权链，由 `service` 传进来。

来历：2026-12-14 NVDA 160P 被行权接货后，covered call 的规则（收盘 ≥ 接货价 × 1.05、IV ÷ RV ≥ 1、年化 ≥ 15%）一条都不满足，
而对冲页只管财报跨式（用户 2026-11-03 定），接货账本的敞口在哪一页都看不到。用户 2026-12-16 定「先做只读面板」。两件事：

  1. **敞口**：每只标的折合多少股（持股 + 卖出 put / call 按现在的 Delta 折算）、合多少钱、跌 10% 大约亏多少；
  2. **候选**：对每一笔接来的持股，按**每 100 股**并排几种期权结构的成本与到期盈亏。

v0.45.877 起账本会自动对冲（`wheel_spreads.pick_hedge`，只在保护性 put / put 价差里选）；本面板仍然不成交，只并排更多结构。

**只读、只摆事实：没有推荐 / 胜出 / 综合分字段**，顺序固定（`STRUCTURES`）、不按效果排序；不写账本、不成交。要做纸面成交先写预注册。

口径
----
  · 行权价按现价的比例取最近的一档（`RULES`）；卖出的「成本线 call」= 不低于 max(这笔的每股成本, 现价) 的最低一档——
    成本 = 接货价 − put 权利金，与账本 covered call 的底线同一个数（`lot.shares.basis`）。
  · 成交价：买按 ask、卖按 bid（与账本约定一致）；`cross_spread_usd` 单列比中间价多付多少。
  · 到期盈亏以**现在的股价**为起点：100 × (S_T − S_0) + 各腿到期内在价值 − 净付。「相对成本」另以每股成本为起点。
  · 修复型（买 1 卖 2 call）：一张卖出的 call 由持股担保、另一张由买入的 call 担保，没有裸卖；**它不保护下跌**（`protects_downside`）。
  · 卖 call 要有空着的股票：那一笔已有未到期的 call ⇒ 含卖 call 的结构不可用（`shares_already_covered`）。
    还没接货的 put **不出候选**（没有股票可担保），只进敞口。

⚠️ 比例、期限全是主观常数，没有前向证据；美式提前行权、分红、手续费不建模。算不出来一律 None + 原因码，不是 0。
"""
from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional, Sequence, Tuple

import sell_put_wheel as W
import wheel_spreads as SP

VERSION = "wheel_hedge_v1"
CONTRACT = 100

#: 全是**主观常数、未经检验**。改任何一项 ⇒ 面板上「同一种结构」换了含义，版本条目要写。
RULES: Dict[str, object] = {
    "dte_range": SP.CONFIG["hedge_dte_range"], "target_dte": SP.CONFIG["hedge_target_dte"],
    "long_put_pct": SP.CONFIG["hedge_long_pct"],      # 保护腿；v0.45.877 起与账本自动对冲同一份比例
    "short_put_pct": SP.CONFIG["hedge_short_pct"],    # 价差里卖出的那条
    "repair_long_call_pct": 100.0, "repair_short_call_pct": 117.0,
    "strike_tol_pct": 4.0,        # 最近一档离目标超过现价的这个比例 ⇒ 没有合适的行权价（「最近」≠「够近」）
    "cost_call_max_gap_pct": 10.0,  # 成本线 call 最多比底线高现价的这个比例
    "grid_pct": (-40, -30, -20, -10, 0, 10, 20, 30, 40),
    "shock_pct": -10.0,
}

#: (id, 名字, ((cp, 行权价档, 张数)…), 下跌时有没有保护)。顺序就是页面顺序。
STRUCTURES: Tuple[tuple, ...] = (
    ("none", "不对冲", (), False),
    ("put", "保护性 put", (("P", "long_put", 1),), True),
    ("put_spread", "put 价差", (("P", "long_put", 1), ("P", "short_put", -1)), True),
    ("collar", "领口（call 不低于成本）", (("P", "long_put", 1), ("C", "cost_call", -1)), True),
    ("spread_collar", "价差领口（call 不低于成本）", (("P", "long_put", 1), ("P", "short_put", -1), ("C", "cost_call", -1)), True),
    ("repair", "修复型（买 1 卖 2 call）", (("C", "repair_long_call", 1), ("C", "repair_short_call", -2)), False),
)

REASONS: Dict[str, str] = {
    "no_chain": "期权链没取到", "no_price": "期权链里没有标的现价",
    "no_expiry": "这份链里没有落在期限窗口内的到期日（走 Yahoo 备用链时只有最近几个到期日，常常够不到）", "no_strike": "没有离目标够近、报价有效的行权价",
    "strikes_not_ordered": "两条腿撞在同一档或次序反了", "shares_already_covered": "这笔持股已经卖了 call，再卖就没有股票担保",
    "no_basis": "账本里没有这笔的每股成本", "contract_missing": "期权链里没有这张合约（可能已过到期日、等结算）",
    "no_delta": "期权链没给这张合约的 Delta",
}
FLAGS: Dict[str, str] = {
    "illiquid": "有腿不满足账本的流动性门槛（点差或未平仓量）",
    "exit_below_cost": "涨上去被叫走时，算上这次的花费仍低于每股成本",
    "no_downside": "股价下跌时没有保护",
    "earnings_before_expiry": "到期前有财报", "earnings_unknown": "到期前有没有财报判不了",
}


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _r(v, dp: int = 2) -> Optional[float]:
    return None if v is None else round(v, dp)


def public_rules() -> dict:
    """页面与帮助页用的常量与文案（前端不另抄）。"""
    return {"version": VERSION, **{k: (list(v) if isinstance(v, tuple) else v) for k, v in RULES.items()},
            "reasons": dict(REASONS), "flags": dict(FLAGS), "max_spread_pct": W.CONFIG["max_spread_pct"],
            "min_oi": W.CONFIG["min_oi"]}


# ── 敞口 ────────────────────────────────────────────────────────────────────────────

def exposure(lots: Sequence[dict], chain: Optional[dict], nav: Optional[float], spreads: Sequence[dict] = ()) -> dict:
    """一只标的的全部持仓折合多少股。任一条腿折不出来 ⇒ 合计 None（不拿能算的那部分冒充合计）。"""
    spot = _num((chain or {}).get("underlying_price"))
    by_symbol = {c.get("symbol"): c for c in (chain or {}).get("contracts") or []}
    parts: List[dict] = []
    for l in lots:
        n = int(l.get("contracts") or 1)
        if l.get("shares"):
            parts.append({"kind": "shares", "label": "持股", "share_equiv": _num(l["shares"].get("n")), "reason": None})
        for key in ("put", "call"):
            leg = l.get(key)
            if not leg:
                continue
            c = by_symbol.get(leg.get("symbol"))
            delta = _num((c or {}).get("delta"))
            parts.append({"kind": key, "label": f"卖出 {n} 张 {key}", "strike": _num(leg.get("strike")), "expiry": leg.get("expiry"),
                          "share_equiv": _r(-delta * CONTRACT * n, 1) if delta is not None else None,
                          "reason": None if delta is not None else ("no_chain" if not by_symbol else
                                                                    "contract_missing" if c is None else "no_delta")})
    for x in spreads:
        for leg in x["legs"]:
            n, c = int(leg["qty"]) * int(x["contracts"]), by_symbol.get(leg["symbol"])
            delta = _num((c or {}).get("delta"))
            parts.append({"kind": x["kind"], "label": f"{SP.STRUCTURE_ZH.get(x['structure'], x['structure'])}：{'买入' if n > 0 else '卖出'} {abs(n)} 张 {'put' if leg['cp'] == 'P' else 'call'}",
                          "strike": _num(leg["strike"]), "expiry": x["expiry"],
                          "share_equiv": _r(delta * CONTRACT * n, 1) if delta is not None else None,
                          "reason": None if delta is not None else ("no_chain" if not by_symbol else
                                                                    "contract_missing" if c is None else "no_delta")})
    vals = [p["share_equiv"] for p in parts]
    total = round(sum(vals), 1) if vals and all(v is not None for v in vals) else None
    usd = total * spot if (total is not None and spot) else None
    return {"spot": spot, "parts": parts, "share_equiv": total, "usd": _r(usd),
            "pct_nav": _r(usd / nav * 100.0, 1) if (usd is not None and nav and nav > 0) else None,
            "shock_pct": RULES["shock_pct"], "shock_usd": _r(usd * float(RULES["shock_pct"]) / 100.0) if usd is not None else None}


# ── 选合约 ──────────────────────────────────────────────────────────────────────────

def _quoted(c: dict) -> bool:
    bid, ask = _num(c.get("bid")), _num(c.get("ask"))
    return bid is not None and ask is not None and bid > 0 and ask >= bid and _num(c.get("strike")) is not None


def _nearest(book: Sequence[dict], cp: str, target: float, tol: float) -> Optional[dict]:
    near = [c for c in book if c.get("cp") == cp and abs(c["strike"] - target) <= tol + 1e-9]
    return min(near, key=lambda c: (abs(c["strike"] - target), c["strike"])) if near else None


def pick_contracts(book: Sequence[dict], spot: float, basis: Optional[float]) -> Dict[str, Optional[dict]]:
    """一个到期日里每个行权价档对应的合约（只在报价有效的里面挑；挑不到 = None）。"""
    tol = spot * float(RULES["strike_tol_pct"]) / 100.0
    out = {name: _nearest(book, cp, spot * float(RULES[f"{name}_pct"]) / 100.0, tol)
           for name, cp in (("long_put", "P"), ("short_put", "P"), ("repair_long_call", "C"), ("repair_short_call", "C"))}
    out["cost_call"] = None
    if basis is not None:
        floor = max(basis, spot)
        top = floor + spot * float(RULES["cost_call_max_gap_pct"]) / 100.0
        above = [c for c in book if c.get("cp") == "C" and floor - 1e-9 <= c["strike"] <= top + 1e-9]
        out["cost_call"] = min(above, key=lambda c: c["strike"]) if above else None
    return out


# ── 单个结构 ────────────────────────────────────────────────────────────────────────

def _intrinsic(cp: str, strike: float, s: float) -> float:
    return max(s - strike, 0.0) if cp == "C" else max(strike - s, 0.0)


def structure(sid: str, name: str, spec: Sequence[tuple], protects: bool, picks: Dict[str, Optional[dict]], spot: float,
              basis: Optional[float], covered: bool) -> dict:
    """一种结构（每 100 股）。不可用 ⇒ `available False` + 原因码。"""
    head = {"id": sid, "name": name, "protects_downside": protects}

    def no(code: str) -> dict:
        return {**head, "available": False, "reason": code, "reason_zh": REASONS[code], "legs": [], "flags": []}

    if covered and any(cp == "C" and q < 0 for cp, _k, q in spec):
        return no("shares_already_covered")
    if basis is None and any(k == "cost_call" for _cp, k, _q in spec):
        return no("no_basis")
    legs = []
    for cp, key, qty in spec:
        c = picks.get(key)
        if c is None:
            return no("no_strike")
        bid, ask = float(c["bid"]), float(c["ask"])
        legs.append({"cp": cp, "role": key, "qty": qty, "symbol": c.get("symbol"), "strike": float(c["strike"]), "bid": bid, "ask": ask,
                     "fill": ask if qty > 0 else bid, "mid": (bid + ask) / 2.0, "oi": _num(c.get("oi")),
                     "iv_pct": _r((_num(c.get("iv")) or 0.0) * 100.0, 1) or None, "liquid": bool(W._liquid(c)[0])})
    by = {l["role"]: l["strike"] for l in legs}
    if ("short_put" in by and by["short_put"] >= by["long_put"]) \
            or ("repair_short_call" in by and by["repair_short_call"] <= by["repair_long_call"]):
        return no("strikes_not_ordered")
    cost = sum(l["qty"] * l["fill"] for l in legs)           # 每股净付（正 = 付出）
    mid = sum(l["qty"] * l["mid"] for l in legs)

    def value(s: float) -> float:                             # 到期时每股总值（持股 + 各腿 − 净付）
        return s + sum(l["qty"] * _intrinsic(l["cp"], l["strike"], s) for l in legs) - cost

    short_calls = [l["strike"] for l in legs if l["cp"] == "C" and l["qty"] < 0]
    exit_px = value(max(short_calls)) if short_calls else None      # 最上一档 call 以上收益封顶：等于按这个价卖出持股
    flags = []
    if legs and not protects:
        flags.append("no_downside")
    if any(not l["liquid"] for l in legs):
        flags.append("illiquid")
    if exit_px is not None and basis is not None and exit_px < basis - 1e-9:
        flags.append("exit_below_cost")
    return {**head, "available": True, "reason": None, "reason_zh": None, "flags": flags,
            "legs": [{**l, "mid": _r(l["mid"], 4)} for l in legs],
            "net_cost_usd": _r(cost * CONTRACT), "cross_spread_usd": _r((cost - mid) * CONTRACT),
            "cost_pct_spot": _r(cost / spot * 100.0),
            "grid": [{"spot_pct": p, "price": _r(spot * (1 + p / 100.0)),
                      "pnl_usd": _r((value(spot * (1 + p / 100.0)) - spot) * CONTRACT)} for p in RULES["grid_pct"]],
            "breakeven_vs_cost": _breakeven(value, basis, [l["strike"] for l in legs], spot),
            "exit_price": _r(exit_px), "exit_vs_cost_usd": _r((exit_px - basis) * CONTRACT)
            if (exit_px is not None and basis is not None) else None}


def _breakeven(value, basis: Optional[float], strikes: Sequence[float], spot: float) -> Optional[float]:
    """股价到多少时（到期）这笔总值回到每股成本。分段线性 ⇒ 在结点之间精确插值；涨多少都回不来（封顶太低）⇒ None。
    从现价往上找；现价处已不低于成本 ⇒ 返回现价（没有要回的本）。"""
    if basis is None:
        return None
    if value(spot) >= basis - 1e-9:
        return _r(spot)
    knots = [spot, *sorted(k for k in strikes if k > spot)]
    knots.append(knots[-1] + 10.0 * max(basis, spot))
    for a, b in zip(knots, knots[1:]):
        va, vb = value(a), value(b)
        if vb >= basis - 1e-9:
            return _r(a + (b - a) * (basis - va) / (vb - va))
    return None


# ── 一笔持股的全部候选 ──────────────────────────────────────────────────────────────

def _dte(as_of: Optional[str], expiry) -> Optional[int]:
    try:
        return (date.fromisoformat(str(expiry)[:10]) - date.fromisoformat(str(as_of)[:10])).days
    except (TypeError, ValueError):
        return None


def lot_candidates(lot: dict, chain: Optional[dict], earnings_date: Optional[str] = None) -> dict:
    """一笔接来的持股 × 期权链。到期日：窗口内先看能出几种结构，再看不流动的结构有几个，再取离目标天数最近的。"""
    sh, held = lot.get("shares") or {}, lot.get("call") or None
    basis = _num(sh.get("basis"))
    out = {"ticker": lot.get("ticker"), "cycle": lot.get("cycle"), "shares": _num(sh.get("n")), "basis": basis,
           "assigned_price": _num(sh.get("assigned_price")), "has_call": bool(held),
           # 盈亏表不含这张已卖出的 call（到期日多半不同，合不进「持有到期」那一列）⇒ 页面必须写明，否则上涨那几列偏高
           "held_call": {"strike": _num(held.get("strike")), "expiry": held.get("expiry")} if held else None,
           "available": False, "reason": None, "structures": []}

    def no(code: str) -> dict:
        return {**out, "reason": code, "reason_zh": REASONS[code]}

    if not chain or not chain.get("contracts"):
        return no("no_chain")
    spot = _num(chain.get("underlying_price"))
    if spot is None or spot <= 0:
        return no("no_price")
    as_of, (lo, hi) = chain.get("as_of"), RULES["dte_range"]
    books: Dict[str, List[dict]] = {}
    for c in chain["contracts"]:
        d = _dte(as_of, c.get("expiry"))
        if d is not None and lo <= d <= hi:
            rows = books.setdefault(str(c["expiry"])[:10], [])
            if _quoted(c):
                rows.append(c)
    if not books:
        return no("no_expiry")
    best = None
    for expiry, book in books.items():
        picks = pick_contracts(book, spot, basis)
        rows = [structure(sid, name, spec, prot, picks, spot, basis, out["has_call"]) for sid, name, spec, prot in STRUCTURES]
        dte = _dte(as_of, expiry)
        key = (-sum(r["available"] for r in rows), sum("illiquid" in r["flags"] for r in rows),
               abs(dte - int(RULES["target_dte"])), dte)
        if best is None or key < best[0]:
            best = (key, expiry, dte, rows)
    _key, expiry, dte, rows = best
    # 财报日：过去的日期说明不了下一次（只能说判不了），不当成「到期前没有财报」
    ed = str(earnings_date)[:10] if earnings_date else None
    known = ed if (ed and as_of and ed >= str(as_of)[:10]) else None
    note = "earnings_unknown" if known is None else ("earnings_before_expiry" if known <= expiry else None)
    return {**out, "available": True, "spot": spot, "expiry": expiry, "dte": dte, "structures": rows,
            "earnings_date": known, "earnings_flag": note}


def build(state: dict, chains: Dict[str, Tuple[Optional[dict], Optional[str]]], earnings: Optional[Dict[str, Optional[str]]] = None) -> dict:
    """页面的全部数据。`chains` = {标的: (原始链 | None, 取不到的原因)}。"""
    if not state.get("available"):
        return {"available": False, "state_reason": state.get("state_reason") or state.get("reason")}
    equity = state.get("equity") or []
    nav = _num((equity[-1] if equity else {}).get("nav"))
    lots = state.get("lots") or []
    exposures, candidates, sources = [], [], {}
    for tk in tickers(state):
        chain, why = (chains or {}).get(tk) or (None, "not_fetched")
        mine = [l for l in lots if l.get("ticker") == tk]
        held = [x for x in state.get("spreads") or [] if x.get("ticker") == tk]
        exposures.append({"ticker": tk, **exposure(mine, chain, nav, held)})
        sources[tk] = {"ok": chain is not None, "reason": None if chain is not None else why,
                       **{k: (chain or {}).get(k) for k in ("as_of", "vintage_date", "session_live", "payload_last_trade_time",
                                                             "underlying_price_source")}}
        # 同一只票还没接货的 put：下面的结构只管持股，没盖住的这部分要写在旁边（不然 100 股的保护会被读成整只票的保护）
        puts = [p["share_equiv"] for p in exposures[-1]["parts"] if p["kind"] == "put"]
        other = {"n": len(puts), "share_equiv": round(sum(puts), 1) if all(v is not None for v in puts) else None} if puts else None
        candidates += [{**lot_candidates(l, chain, (earnings or {}).get(tk)), "unassigned_puts": other,
                        "held_hedge": next(({"name": SP.STRUCTURE_ZH.get(x["structure"], x["structure"]), "expiry": x["expiry"]} for x in held
                                            if x["kind"] == "hedge" and x.get("for_cycle") == (l.get("cycle") or l["ticker"])), None)} for l in mine if l.get("shares")]
    return {"available": True, "nav": nav, "nav_date": (equity[-1] if equity else {}).get("date"), "exposures": exposures,
            "candidates": candidates, "sources": sources}


def tickers(state: dict) -> List[str]:
    """有持仓的标的（按账本里第一次出现的顺序）——只为它们取链。"""
    return list(dict.fromkeys(l["ticker"] for l in [*(state.get("lots") or []), *(state.get("spreads") or [])] if l.get("ticker"))) if state.get("available") else []
