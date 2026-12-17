"""接货型卖 put 纸面账本（v0.45.720，用户 2026-11-04 定；规则冻结在 experiments/sell_put_wheel_prereg.md）。

做什么（每个循环一个状态机；v3.1 / v0.45.747 起一只标的可同时有多个循环——额度内允许加仓，每天每只最多新开一笔）：

    无仓 ──卖 put──▶ put ──到期价外──▶ 无仓（权利金落袋）
                      ├─盘中买回价 ≤ 权利金 × 10% ──▶ 自动买回、无仓（v5 / v0.45.850，用户 2026-12-02 定；被行权的不止损，规则里仍没有止损）
                      └─到期价内（收盘 < 行权价）──▶ 接货：持股 ──卖 covered call──▶ 持股 + call
                                                        ▲                              ├─到期未被叫走 ─┘（再卖下一张）
                                                        └──────────────────────────────┴─到期被叫走 ──▶ 无仓（一圈结束）

参考的是「只卖自己愿意持有的公司、行权价 = 愿意买入价、现金担保、被行权就接货」那一类做法——**我对该做法的理解只是公开说法的
大意，规则里每个数都是主观设定**（见预注册）。它与卖权选择器（`sell_strike_*`，按 delta 档 / GEX 选行权价、50% 止盈 / 2× 止损）
是**两套不同的东西**：这里被行权是目的、不止损；不并入那边的预注册检验，也不碰跨式账本。

⚠️ 这是**测量账本，不是检验**：几只标的、几个月，样本小到证明不了任何优势；它的用处是让每一笔真实结果摆在眼前，
并与两条基准（同价位限价买入 / 一直持有）并排。美式提前行权、保证金、分红、手续费都不建模。

成交约定（保守）：卖 put / 卖 call 一律按 **bid** 成交；到期结算按**到期那一场**的官方收盘（`options_paper_leg._default_close`，
自报场次，场次不符 ⇒ 延期，**绝不拿前一天的价顶替**）。未到期的腿按 mid 盯市；取不到合格报价就沿用上次的 mark 并记 stale。

唯一真相：参数在 `CONFIG`；路径只经 `PATHS.sell_put_state`（调用时求值，不存模块级常量）；落盘一律走 `ledger_io`。
"""
from __future__ import annotations

import logging
import math
import threading
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import ledger_io
import wheel_spreads as SP
from hive_logger import PATHS

_log = logging.getLogger(__name__)

# ── 全部参数（主观设定，没有一个经过检验；改任何一个 = 改账本测什么，要在预注册里记修订）──
CONFIG: Dict[str, Any] = {
    # **新开仓**名单。v3.2（用户 2026-11-06「除了 NVDA 另外两个的权利金太少了，只开 NVDA 的」）：XOM / WMT 退出名单——
    # 已开的那笔照常持有到结算，被行权就照规则卖 covered call 走完那一圈；持仓的结算 / 卖 call / 盯市不看本名单，只看持仓本身
    "universe": ["NVDA"],
    # 每只的「接货价」（愿意买的最高价）。None = **占位**：开仓那天取现价 ×(1 − placeholder_otm_pct%)，记录里标 accept_price_source="placeholder"。
    # 用户 2026-11-04 没给具体接货价、明确选「按缺省走」，所以现在三只都是占位——别把占位当成估值判断。
    "accept_price": {"XOM": None, "WMT": None, "NVDA": None},
    "placeholder_otm_pct": 10.0,
    "starting_capital": 100_000.0,
    # v3（用户 2026-11-06 定「总 60%，按筛选条件选出最优标的开仓」）：没有单只上限、张数不固定——
    # 按综合分从高到低，每只开到「put 担保 + 持股市值 ≤ NAV × total_cap_pct」与现金担保都还容得下的最多张数
    "total_cap_pct": 60.0,
    "sizing": "fill_total_cap_by_score",
    # put 到期窗口（日历日）。v2（用户 2026-11-06 定）：30–50 天；窗口内**每个**到期日都参与综合分比较（不再取离目标最近的那一个）
    "put_dte_range": (30, 50),
    # v3 covered call（用户 2026-11-06 定）：接货后最近一个已收盘场次的收盘 ≥ 接货价 × (1 + call_min_rise_pct%) 才卖；
    # 选合约与 put 同一套：窗口内所有到期日 × 行权价 ≥ max(成本底线, 现价) 的合格档、IV/RV ≥ 门槛，取「年化 × IV/RV」最高
    # （年化按现价算：权利金 ÷ 现价 × 365 ÷ 天数）。「行权价 ≥ 现价」是我加的：价内 call 的权利金含内在价值，按年化排会专挑深度价内
    "call_dte_range": (30, 50),
    "call_min_rise_pct": 5.0,
    "max_spread_pct": 0.15,          # (ask − bid) / mid 超过它不开（点差吃权利金，同跨式账本的口径）
    "min_oi": 100,
    # v2：期权要比实际波动「贵」才卖——合约 IV ÷ 标的 RV 低于它不开（主观门槛，未经检验）
    "rv_window": 30,                 # RV = 最近 30 个日收益（31 个分红复权收盘，yfinance）的年化标准差，同 `vrp_signal.realized_vol_from_closes`
    "min_iv_rv": 1.0,                # v7 起只管 covered call
    # v7（用户 2026-12-16 定）：卖 put 去掉 IV ÷ RV 门槛（0 = 不设）；综合分公式不变，年化下限照旧。反转了 v6「大跌后观望」的效果
    "put_min_iv_rv": 0.0,
    # v6（用户 2026-12-07 定「按 A 方案改，加年化下限」、选 15%、put 与 covered call 都加）：年化权利金低于它的合约不开
    # （put 按行权价、call 按现价算年化，同 `score_put`）。缘由：大跌后 30 日 RV 被一两天跳空顶高，IV ÷ RV 门槛只放
    # 最深虚值的翼过线（12-04 NVDA 60P 年化 1.7%、2 张占担保 $12,000 只收 $24）。门槛本身保留；15% 是主观设定，未经检验
    "min_annual_yield_pct": 15.0,
    # v2：综合分 = 年化权利金 × (IV ÷ RV)。同一只里用它在「窗口内到期日 × 不高于接货价的合格行权价」中选那一张；
    # 担保额度不够都开时，也按它从高到低先开（用户 2026-11-06「年化也要考虑进去，要综合评价」；乘法不另设权重，公式本身是主观设定）
    "rank_by": "annual_yield_x_iv_rv",
    # v5（用户 2026-12-02 定「没有价值的自动平仓」「赚到权利金 90%」）：盘中那一轮、开新仓之前，未到期 put 的买回价（ask）
    # ≤ 开仓权利金 × (1 − put_close_profit_pct%) ⇒ 按 ask 买回，那一圈结束。只管 put，不管 covered call；没有止损
    "put_close_profit_pct": 90.0,
    # v7（用户 2026-12-16 定）：除了卖 put / covered call 还自动开哪几种（`wheel_spreads.KINDS`；空 = 都不开，已开的照常结算）。
    # 每种的比例 / 期限 / 预算在 `wheel_spreads.CONFIG`
    "spread_kinds": ("hedge", "bull_put", "bull_call"),
}

def public_rules() -> dict:
    """页面 / 帮助页用的规则常量（取 CONFIG 当下的值，前端不另抄）。元组转列表以便 JSON。"""
    keys = ("universe", "accept_price", "placeholder_otm_pct", "starting_capital", "total_cap_pct", "sizing",
            "put_dte_range", "call_dte_range", "call_min_rise_pct", "max_spread_pct", "min_oi", "rv_window", "min_iv_rv", "put_min_iv_rv",
            "min_annual_yield_pct", "rank_by", "put_close_profit_pct", "spread_kinds")
    return {**{k: (list(CONFIG[k]) if isinstance(CONFIG[k], tuple) else (dict(CONFIG[k]) if isinstance(CONFIG[k], dict)
                                                                         else CONFIG[k])) for k in keys},
            "spreads": SP.public_rules()}


#: 口径世代（手写常量，只在账本口径变时改）
_VERSION = "0.45.877"          # v7：卖 put 去掉 IV÷RV 门槛、持股自动对冲、牛市价差；0.45.860 = v6：put / covered call 加年化下限（低于 min_annual_yield_pct 不开）；0.45.850 = v5：put 赚到权利金 90% 自动买回；0.45.810 = v4：开仓挪到盘中美东 15:30、按那一刻的报价成交；v3.2：新开仓只剩 NVDA；0.45.747 = v3.1：允许加仓（一只多个循环）；0.45.746 = v3：总额度按综合分装满、covered call 涨 5% 才卖且按综合分选；0.45.742 = v2；0.45.720 = v1
CONTRACT = 100


# ═══════════════════════════ 数值小工具 ═══════════════════════════

def _num(v) -> Optional[float]:
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _pos(v) -> Optional[float]:
    f = _num(v)
    return f if (f is not None and f > 0) else None


def _iso_day(v) -> Optional[str]:
    try:
        return date.fromisoformat(str(v)[:10]).isoformat()
    except (TypeError, ValueError):
        return None


def _dte(as_of: str, expiry: str) -> Optional[int]:
    a, e = _iso_day(as_of), _iso_day(expiry)
    if a is None or e is None:
        return None
    return (date.fromisoformat(e) - date.fromisoformat(a)).days


def annual_yield(premium: float, strike: float, dte: int) -> float:
    """现金担保口径年化：权利金 ÷ 行权价 × 365 ÷ 天数（%）。"""
    return premium / strike * 365.0 / dte * 100.0


def _spread_pct(c: dict) -> Optional[float]:
    bid, ask = _num(c.get("bid")), _num(c.get("ask"))
    if bid is None or ask is None or bid < 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid if mid > 0 else None


def _liquid(c: dict) -> Tuple[bool, Optional[str]]:
    """这条合约能不能卖：bid > 0、ask ≥ bid、点差 ≤ 上限、OI ≥ 下限。返回 (能, 不能的原因码)。"""
    bid = _num(c.get("bid"))
    if bid is None or bid <= 0:
        return False, "no_bid"
    sp = _spread_pct(c)
    if sp is None:
        return False, "bad_quote"
    if sp > CONFIG["max_spread_pct"]:
        return False, "wide_spread"
    if (_num(c.get("oi")) or 0.0) < CONFIG["min_oi"]:
        return False, "low_oi"
    return True, None


#: 「没开成」的原因码（唯一一张表；`tests/test_sell_put_wheel.py` 双向核对：写出的每个码都登记、表里无死键）
SKIP_REASONS = {
    "no_chain": "取不到今天的期权链",
    "no_price": "取不到标的现价",
    "no_expiry": "没有落在期限窗口内的到期日",
    "no_strike": "没有不高于接货价的行权价",
    "no_rv": "算不出标的实际波动率（日线取不到或不够 31 根）",
    "no_iv": "合格行权价都没有隐含波动率",
    "iv_below_rv": "隐含波动率 ÷ 实际波动率低于门槛（期权不比实际波动贵）",
    "low_yield": "年化权利金低于下限（权利金太薄，不值得占用担保）",
    "no_bid": "该行权价没有买价（bid 为 0）",
    "bad_quote": "报价不合格（ask 缺失 / 倒挂）",
    "wide_spread": "点差超过上限",
    "low_oi": "未平仓量低于下限",
    "no_spread_strike": "凑不齐离目标够近、报价合格的行权价",
    "hedge_over_budget": "每种保护的花费都超过单次预算",
    "hedge_year_cap": "这笔持股近 365 天的对冲花费到上限了",
    "no_trend": "算不出均线（日线不够或没取到），判不了趋势",
    "below_trend": "最近收盘低于均线，不开看涨的价差",
    "thin_credit": "收到的权利金相对价差宽度太薄",
    "pricey_debit": "付出的权利金相对价差宽度太贵",
    "risk_budget": "开一张的最大亏损就超过单笔风险上限",
    "total_cap": "总担保额度剩下的不够一张",
    "no_cash": "现金不够担保",
    "no_call_strike": "没有不低于成本底线、也不低于现价的 call",
    "no_close": "取不到最近一个已收盘场次的收盘价（判不了涨没涨）",
    "not_risen": "收盘较接货价还没涨够，不卖 call",
    "closed_today": "今天刚自动买回过这只的 put，当天不再开新的",
    "contract_missing": "报价文件里没有这张合约",
    "no_ask": "这张合约没有卖价（ask 缺失或为 0），没法按 ask 买回",
    "ask_below_intrinsic": "卖价低于内在价值，报价不可信",
    "settle_deferred": "上一腿到期了、还没拿到结算那一场的收盘",
    "quote_not_intraday": "报价不是今天盘中的（休市 / 提前收盘 / CBOE 文件还停在上一场）——盘中开仓只认此刻的报价",
}


# ═══════════════════════════ 选合约（纯函数） ═══════════════════════════

def _expiries(contracts: List[dict], cp: str, as_of: str, rng: Tuple[int, int]) -> List[Tuple[int, str]]:
    seen: Dict[str, int] = {}
    lo, hi = rng
    for c in contracts:
        if c.get("cp") != cp:
            continue
        d = _dte(as_of, c.get("expiry"))
        if d is not None and lo <= d <= hi:
            seen[str(c["expiry"])] = d
    return sorted((d, e) for e, d in seen.items())


def rv_from_closes(closes: Optional[Dict[str, float]], as_of: str) -> Optional[float]:
    """`{YYYY-MM-DD: 收盘}` 里 ≤ as_of 的最后 `rv_window + 1` 根 → 年化实际波动率（%）。不够根数 / 算不出 ⇒ None（不猜）。
    公式只有一份：`vrp_signal.realized_vol_from_closes`（对数收益、ddof=1、×√252）。"""
    from vrp_signal import realized_vol_from_closes
    if not closes:
        return None
    n = int(CONFIG["rv_window"]) + 1
    days = sorted(d for d in closes if str(d)[:10] <= as_of)[-n:]
    if len(days) < n:
        return None
    return realized_vol_from_closes([closes[d] for d in days])


#: `rv_asof` 判不出 RV 的明细码（进 skipped.detail / 页面；不是 SKIP_REASONS 的原因码——那边统一记 `no_rv`）
RV_DETAILS = {
    "session_unknown": "判不了最近一个已收盘的交易日",
    "closes_lag": "日线最后一根早于应有的那一场（数据源还没给出 / 缓存是那一场收盘前取的）",
    "too_few_closes": "截止那一场之前的收盘不够 31 根",
    "no_closes": "没有日线",
}


def expected_session(cut: str) -> Optional[str]:
    """≤ cut 的最近一个美股交易日（含临时休市表）。纯日历，不联网。"""
    from bars_integrity import AD_HOC_CLOSURES
    from is_trading_day import is_trading_day
    try:
        d = date.fromisoformat(str(cut)[:10])
    except ValueError:
        return None
    for _ in range(15):
        if d not in AD_HOC_CLOSURES and is_trading_day(d)[0]:
            return d.isoformat()
        d = date.fromordinal(d.toordinal() - 1)
    return None


def rv_asof(closes: Optional[Dict[str, float]], as_of: str, completed: Optional[str]) -> Tuple[Optional[float], dict]:
    """**账本与筛选页唯一的 RV 入口**（v0.45.744）：哪几根收盘算数、窗口末根对不对，只在这里判。

    `completed` = **取这份日线那一刻**最近一个已收盘的交易日（调用方在取数前记下）。截止场次 = ≤ min(as_of, completed)
    的最近交易日；窗口 = 截止场次及之前的最后 `rv_window + 1` 根。
    ⚠️ 末根日期必须**恰好等于**截止场次：早了（数据源缺最近一场 / 缓存是那一场收盘前取的）⇒ `closes_lag`，不把窗口
    悄悄往前挪一天算一个「看起来正常」的数（v0.45.742 两边各截各的，正是这样对不上的）。
    返回 (RV % | None, {"end", "expected", "n", "close", "why"})；why 为 None = 算出来了。`close` = 截止场次那一根收盘
    （v0.45.746：covered call「涨没涨」只看它——与 RV 同一份日线、同一个场次，末根不对就没有）。"""
    meta: dict = {"end": None, "expected": None, "n": 0, "close": None, "sma": None, "why": None}
    if not completed:
        return None, {**meta, "why": "session_unknown"}
    exp = expected_session(min(str(as_of)[:10], str(completed)[:10]))
    meta["expected"] = exp
    if exp is None:
        return None, {**meta, "why": "session_unknown"}
    days = sorted(d for d in (closes or {}) if str(d)[:10] <= exp)
    meta["n"] = len(days)
    if not days:
        return None, {**meta, "why": "no_closes"}
    meta["end"] = str(days[-1])[:10]
    if meta["end"] != exp:
        return None, {**meta, "why": "closes_lag"}
    meta["close"] = _pos(closes[days[-1]])
    tail = [_pos(closes[d]) for d in days[-int(SP.CONFIG["trend_window"]):]]          # v7：牛市价差的趋势条件，同一份日线、同一个截止场次
    if len(tail) == int(SP.CONFIG["trend_window"]) and all(v is not None for v in tail):
        meta["sma"] = round(sum(tail) / len(tail), 4)
    rv = rv_from_closes(closes, exp)
    if rv is None:
        return None, {**meta, "why": "too_few_closes"}
    return rv, meta


def score_put(c: dict, dte: int, rv_pct: float, base: Optional[float] = None) -> Optional[Tuple[float, float, float]]:
    """一张期权的 (综合分, 年化 %, IV/RV)。综合分 = 年化权利金 × (IV ÷ RV)。没有 IV ⇒ None。
    年化的分母 `base`：put 缺省 = 行权价（现金担保）；covered call 传现价（持股市值）。"""
    iv = _pos(c.get("iv"))
    if iv is None:
        return None
    ay = annual_yield(c["bid"], base if base is not None else c["strike"], dte)
    ratio = iv * 100.0 / rv_pct
    return ay * ratio, ay, ratio


def _best_by_score(cands: List[dict], window: Dict[str, int], rv: float,
                   base: Optional[float], min_iv_rv: float) -> Tuple[Optional[Tuple[dict, Tuple[float, float, float]]], Optional[str]]:
    """候选里取综合分最高的一张（put / call 共用）：要合格、有 IV、IV/RV ≥ 门槛、年化 ≥ 下限（v6）；同分取更晚到期、再取更高行权价。
    都不合格 ⇒ (None, 候选顺序里第一张的原因)。"""
    best, best_key, first_reason = None, None, None
    for c in cands:
        ok, why = _liquid(c)
        if not ok:
            first_reason = first_reason or why
            continue
        s = score_put(c, window[c["expiry"]], rv, base)
        if s is None:
            first_reason = first_reason or "no_iv"
            continue
        if s[2] < min_iv_rv - 1e-12:
            first_reason = first_reason or "iv_below_rv"
            continue
        if s[1] < CONFIG["min_annual_yield_pct"] - 1e-12:              # v6：年化下限（恰好等于下限算过）
            first_reason = first_reason or "low_yield"
            continue
        key = (round(s[0], 9), window[c["expiry"]], c["strike"])     # 圆整到 1e-9：纸面同分不让浮点尾数决定，交给同分规则
        if best_key is None or key > best_key:
            best, best_key = (c, s), key
    return best, (None if best else first_reason)


def pick_put(contracts: List[dict], spot: float, accept: Optional[float], as_of: str,
             rv_pct: Optional[float] = None) -> Tuple[Optional[dict], Optional[str], dict]:
    """卖哪一张 put（v2，用户 2026-11-06 定）：候选 = 期限窗口内**所有**到期日 × **不高于接货价**的行权价，
    要合格（bid / 点差 / OI）、有 IV、年化 ≥ 下限（v6，`low_yield`）；v7 起不设 IV ÷ RV 门槛（`put_min_iv_rv` = 0）；在候选里取**综合分（年化 × IV/RV）最高**的那一张
    （同分取更晚到期、再取更高行权价，结果与输入顺序无关）。

    返回 (选中的合约 | None, 没选中的原因码 | None, 附加信息)。附加信息带 accept_price / source / rv_pct，选中时另带
    iv_pct / iv_rv / annual_yield_pct / score；选不中也带前几项（页面要解释）。
    接货价缺省（None）⇒ 现价 ×(1 − 占位 %)，来源记 placeholder。都不合格时报「最高行权价、最晚到期」那张的原因。"""
    placeholder = accept is None
    ap = _pos(accept) if not placeholder else spot * (1.0 - CONFIG["placeholder_otm_pct"] / 100.0)
    rv = _pos(rv_pct)
    info = {"accept_price": round(ap, 4) if ap else None, "accept_price_source": "placeholder" if placeholder else "user",
            "rv_pct": round(rv, 2) if rv is not None else None}
    if ap is None:
        return None, "no_strike", info
    window = dict((e, d) for d, e in _expiries(contracts, "P", as_of, CONFIG["put_dte_range"]))
    if not window:
        return None, "no_expiry", info
    cands = sorted((c for c in contracts if c.get("cp") == "P" and c.get("expiry") in window
                    and _pos(c.get("strike")) is not None and _pos(c["strike"]) <= ap + 1e-9),
                   key=lambda c: (-c["strike"], -window[c["expiry"]]))
    if not cands:
        return None, "no_strike", info
    if rv is None:
        return None, "no_rv", info
    best, why = _best_by_score(cands, window, rv, None, CONFIG["put_min_iv_rv"])
    if best is None:
        return None, why, info
    c, (score, ay, ratio) = best
    return c, None, {**info, "iv_pct": round(_pos(c["iv"]) * 100.0, 2), "iv_rv": round(ratio, 4),
                     "annual_yield_pct": round(ay, 2), "score": round(score, 4)}


def call_rise_ok(assigned_price: float, close: Optional[float]) -> Tuple[Optional[bool], Optional[float]]:
    """v3：covered call 只在「最近一个已收盘场次的收盘 ≥ 接货价 × (1 + call_min_rise_pct%)」时卖。
    返回 (够不够 | None = 没有收盘、判不了, 门槛价)。"""
    trigger = round(assigned_price * (1.0 + CONFIG["call_min_rise_pct"] / 100.0), 4)
    px = _pos(close)
    if px is None:
        return None, trigger
    return px >= trigger - 1e-9, trigger


def pick_call(contracts: List[dict], basis_floor: float, spot: Optional[float], as_of: str,
              rv_pct: Optional[float] = None) -> Tuple[Optional[dict], Optional[str], dict]:
    """卖哪一张 covered call（v3，用户 2026-11-06 定「和卖 put 一样看综合条件」）：候选 = 期限窗口内**所有**到期日 ×
    行权价 ≥ max(成本底线, 现价) 的 call，要合格、有 IV、IV/RV ≥ 门槛、年化（按现价）≥ 下限（v6）；取综合分（年化 × IV/RV，年化按现价）最高的那一张，
    同分规则与 put 相同。返回 (合约 | None, 原因码 | None, 附加信息)。涨没涨的闸在调用方（`call_rise_ok`）。"""
    rv = _pos(rv_pct)
    px = _pos(spot)
    info: dict = {"basis_floor": basis_floor, "rv_pct": round(rv, 2) if rv is not None else None}
    if px is None:
        return None, "no_price", info
    window = dict((e, d) for d, e in _expiries(contracts, "C", as_of, CONFIG["call_dte_range"]))
    if not window:
        return None, "no_expiry", info
    floor = max(basis_floor, px)
    cands = sorted((c for c in contracts if c.get("cp") == "C" and c.get("expiry") in window
                    and _pos(c.get("strike")) is not None and c["strike"] >= floor - 1e-9),
                   key=lambda c: (c["strike"], -window[c["expiry"]]))
    if not cands:
        return None, "no_call_strike", info
    if rv is None:
        return None, "no_rv", info
    best, why = _best_by_score(cands, window, rv, px, CONFIG["min_iv_rv"])
    if best is None:
        return None, why, info
    c, (score, ay, ratio) = best
    return c, None, {**info, "iv_pct": round(_pos(c["iv"]) * 100.0, 2), "iv_rv": round(ratio, 4),
                     "annual_yield_pct": round(ay, 2), "score": round(score, 4)}


def mark_of(c: Optional[dict]) -> Optional[float]:
    """盯市价：合格双边报价的 mid；否则 None（调用方沿用上次 mark 并记 stale）。"""
    if not isinstance(c, dict):
        return None
    bid, ask = _num(c.get("bid")), _num(c.get("ask"))
    if bid is None or ask is None or bid <= 0 or ask < bid:
        return None
    return (bid + ask) / 2.0


def close_limit(premium: float) -> float:
    """自动买回的门槛价（v5）：买回价不高于它 = 赚到了开仓权利金的 put_close_profit_pct%。"""
    return round(premium * (100.0 - CONFIG["put_close_profit_pct"]) / 100.0, 6)


def put_buyback_ask(c: Optional[dict], strike: float, spot: Optional[float]) -> Tuple[Optional[float], Optional[str]]:
    """能拿来买回的 ask，或 (None, 原因码)。**不复用 `_liquid` / `mark_of`**：快归零的 put 的典型报价是 bid 0 / ask 0.03，
    那两个判据要求 bid > 0、点差 ≤ 15%，会让规则恰好在该触发时永远不触发。只防三种坏报价：缺 ask、倒挂、低于内在价值。"""
    if not isinstance(c, dict):
        return None, "contract_missing"
    ask, bid = _pos(c.get("ask")), _num(c.get("bid"))
    if ask is None:
        return None, "no_ask"
    if bid is not None and ask < bid:
        return None, "bad_quote"
    if spot is None:
        return None, "no_price"
    if ask < strike - spot - 1e-6:         # 容差：160 − 159.7 = 0.30000000000001137，恰好等于内在价值的卖价不算坏报价
        return None, "ask_below_intrinsic"
    return ask, None


def fill_quote(c: dict, n: int) -> Dict:
    """开仓时的报价快照（v0.45.809，用户 11-23 定「成交价记 bid、同时记 mid」）：成交仍按 bid，
    另记 ask / mid 与「若按 mid 成交会多收」的金额——只测量、不进任何决定（选合约 / 额度 / 结算都不读它）。"""
    bid, ask = _num(c.get("bid")), _num(c.get("ask"))
    mid = mark_of(c)
    return {"bid": bid, "ask": ask, "mid": round(mid, 4) if mid is not None else None,
            "mid_gap_usd": round((mid - bid) * CONTRACT * n, 2) if (mid is not None and bid is not None) else None}


# ═══════════════════════════ 结算（纯函数） ═══════════════════════════

def settle_put(strike: float, close: float) -> str:
    """put 到期：收盘 < 行权价 ⇒ 被行权（接货）；否则作废。"""
    return "assigned" if close < strike else "expired"


def settle_call(strike: float, close: float) -> str:
    """call 到期：收盘 > 行权价 ⇒ 被叫走；否则作废。"""
    return "called_away" if close > strike else "expired"


# ═══════════════════════════ 状态读写 ═══════════════════════════

def _state_dir() -> Path:
    return Path(PATHS.sell_put_state)


def _paths() -> Dict[str, Path]:
    d = _state_dir()
    return {"dir": d, "lots": d / "lots.jsonl", "events": d / "events.jsonl", "equity": d / "equity_curve.jsonl",
            "spreads": d / "spreads.jsonl",
            "meta": d / "meta.json"}


def _scrub(obj, _path: str = ""):
    """非有限数进不了账本（NaN 的比较全是 False，会悄悄穿过守卫）：落盘前扫一遍，发现就抛。"""
    if isinstance(obj, dict):
        return {k: _scrub(v, f"{_path}.{k}") for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_scrub(v, f"{_path}[]") for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"非有限数不得入账本：{_path} = {obj!r}")
    return obj


def _load_meta() -> Dict:
    m = ledger_io.load_json(_paths()["meta"], default=None)    # 坏了抛 LedgerCorrupt：meta 里存的是现金，不当新账本
    if m is not None:
        return m
    return {"version": _VERSION, "starting_capital": CONFIG["starting_capital"], "starting_date": None,
            "cash": CONFIG["starting_capital"], "last_run_date": None, "config_snapshot": None,
            "last_run": None}


def _config_snapshot() -> Dict:
    return {"spreads": SP.public_rules()} | {k: (list(v) if isinstance(v, tuple) else (dict(v) if isinstance(v, dict) else v)) for k, v in CONFIG.items()}


# ═══════════════════════════ 失败登记（源头计数，扫描摘要 / 告警读它） ═══════════════════════════
# 钩子（`alpha_hive_daily_report`）把整轮异常吞成一条 WARNING，账本照样「看起来」只是少了一天——所以失败在这里登记：
# 本轮是否抛了、取不到期权链的标的数、结算延期了几天。`scan_timing.counters()["sell_put"]` 读它 →
# `alert_manager._check_sell_put`（整轮抛 / 全部标的取不到链 / 结算延期 ≥ DEFERRED_ALERT_DAYS 天 ⇒ P2）。
DEFERRED_ALERT_DAYS = 3
_ITEMS_MAX = 10
_LOCK = threading.Lock()
_ZERO = {"runs": 0, "run_errors": 0, "chain_total": 0, "chain_missing": 0, "max_deferred_days": 0,
         "rv_total": 0, "rv_missing": 0,
         "mark_fallback_used": 0, "mark_fallback_failed": 0,   # v0.45.854：CBOE 链陈旧时改用纳斯达克盯市的标的数（用上 / 没用上）
         "open_missing": 0, "open_chains_missing": 0}     # v0.45.810：盘中开仓那一轮没跑 / 那一轮链全没取到（mark 阶段转进来）
_STATS: Dict[str, Any] = {**_ZERO, "items": []}


def _note(**inc) -> None:
    with _LOCK:
        for k, v in inc.items():
            if k == "max_deferred_days":
                _STATS[k] = max(_STATS[k], v)
            else:
                _STATS[k] += v


def _note_item(kind: str, detail: Optional[str]) -> None:
    with _LOCK:
        if len(_STATS["items"]) < _ITEMS_MAX:
            _STATS["items"].append({"kind": kind, "detail": detail})


def stats() -> dict:
    """进程内计数。`all_chains_missing`：一整轮取过链的标的（新开仓名单 + 名单外仍有持仓的，v0.45.749 起）一只链都没取到（接线 / 数据源整批断了）。
    `all_rv_missing`（v0.45.742；v0.45.746 起含要卖 call 的持股标的）：要取 RV 的标的一只都没算出来——put 与 call 的选合约都离不开 RV，整批取不到 = 这天一张都开不出。"""
    with _LOCK:
        out = {k: _STATS[k] for k in _ZERO}
        out["items"] = list(_STATS["items"])
    out["all_chains_missing"] = out["chain_total"] > 0 and out["chain_missing"] == out["chain_total"]
    out["deferred_alert"] = out["max_deferred_days"] >= DEFERRED_ALERT_DAYS
    out["all_rv_missing"] = out["rv_total"] > 0 and out["rv_missing"] == out["rv_total"]
    return out


def reset_stats() -> None:
    with _LOCK:
        _STATS.clear()
        _STATS.update({**_ZERO, "items": []})


# ═══════════════════════════ 主流程 ═══════════════════════════

def _default_contracts(ticker: str, as_of: str) -> Tuple[Optional[dict], Optional[str]]:
    from cboe_options import fetch_cboe_raw_contracts
    return fetch_cboe_raw_contracts(ticker, as_of=as_of)


#: 备用报价源（纳斯达克）。CBOE 整条链因为这几个原因取不到时，才问备用源要**持仓那几张合约**的报价，用在两处：
#:   · 收盘盯市（v0.45.854，用户 2026-12-03 定「把纳斯达克也接到账本盯市上」）；
#:   · 盘中那一轮的 put 自动买回（v0.45.855，用户同日定「把自动买回也接上纳斯达克」）：与 CBOE 同一判据——当天、盘中（`session_live`）、
#:     有标的现价，否则照旧记进 `close_unjudged`。
#: 开仓与到期结算仍只认 CBOE（预注册 §2.2 / §2.3）：备用报价**不进 `chains`**（开仓读的就是它）。
#: Alpha Bot「此刻浮动」的兜底条件（`AlphaBotService.WHEEL_NASDAQ_FALLBACK_REASONS`）必须与这一份相等（测试对账）。
FALLBACK_REASONS = frozenset({"stale_vintage", "payload_unavailable", "vintage_unverifiable"})
FALLBACK_SOURCE = "nasdaq"
FALLBACK_SOURCE_ZH = "纳斯达克"           # 写进 close_unjudged 明细（页面原样显示）
#: 备用源没用上时本模块自己写的原因码 → 人话（备用源自己报的 `reason`、`exception:<类型>` 原样落盘，不在这张表里）
FALLBACK_FAIL_TEXT = {
    "vintage_not_as_of": "备用源给的不是这一场的报价",
    "no_two_sided_quote": "备用源里这张合约没有合格的双边报价",
    "bad_result": "备用源返回的不是预期的格式",
    "fallback_not_intraday": "备用源给的不是今天盘中的报价（自动买回只认此刻这一场）",
}


def _default_fallback_quote(ticker: str, symbols: List[str]) -> dict:
    """备用源的缺省实现：纳斯达克网站期权链（`alphabot.nasdaq_options.quote_held`，`cboe_options.quote_held` 同形）。
    非公开接口、合约报价不带各自的时刻——短处写在那个模块的 docstring 里。"""
    from alphabot import nasdaq_options  # noqa: PLC0415 - 只有真要兜底时才载入
    return nasdaq_options.quote_held(ticker, symbols)


def _default_close(ticker: str, settle_date: str, *, as_of: Optional[str] = None) -> Dict:
    import options_paper_leg as opl
    return opl._default_close(ticker, settle_date, as_of=as_of)


def _default_rv(ticker: str, as_of: str) -> Tuple[Optional[float], dict]:
    """标的的实际波动率（%）与 `rv_asof` 的明细。日线经全仓唯一入口 `yf_daily`（分红复权；限流闸 `yf_gate`）；
    **取数之前**记下已收盘场次交给 `rv_asof`——判哪几根算数只在那里。"""
    import yf_daily
    import yfinance as yf
    try:
        from yf_gate import ensure
        ensure()
    except ImportError:
        pass
    done = yf_daily.latest_completed_session()
    hist, latest_missing = yf_daily.history(yf.Ticker(ticker), source="sell_put_rv", period="3mo", auto_adjust=True)
    closes: Dict[str, float] = {}
    if hist is not None and hasattr(hist, "index") and "Close" in getattr(hist, "columns", ()):
        for ts, c in zip(hist.index, hist["Close"]):
            v = _num(c)
            if v is not None:
                closes[str(ts)[:10]] = v
    rv, meta = rv_asof(closes, as_of, done.isoformat() if done else None)
    if latest_missing and rv is not None:           # yf_daily 说最近一场是公司行动空行（没有价）⇒ 同样不算
        return None, {**meta, "why": "closes_lag"}
    return rv, meta


def _settle_session(day: str) -> str:
    import options_paper_leg as opl
    return opl._settle_session(day)


def _resolve_close(raw, session: str) -> Dict:
    import options_paper_leg as opl
    return opl._resolve_close(raw, session)


# ═══════════════════════════ 盘中开仓（v0.45.810，用户 2026-11-23 定） ═══════════════════════════
# 规则 v4：开仓（卖 put / 卖 covered call）挪到盘中美东 OPEN_AT_ET，按那一刻 CBOE 报价（延迟约 15 分钟）的 bid 成交——
# 决定与成交用同一份报价；此前是收盘后扫描按收盘报价「成交」，那个价收盘后已经成交不了。
# 到期结算与每日盯市仍在收盘后的扫描里（phase="mark"），净值曲线仍是收盘口径。
#   phase="open"：结算 + 自动买回（v5）+ 开仓，不写净值行；把这一轮的结局记进 meta.last_open_run（另一个进程，计数带不进扫描）
#   phase="mark"：结算 + 盯市 + 净值行；不开仓；核对当天盘中那一轮跑了没有（没跑 ⇒ 计数 open_missing ⇒ P2）
#   phase="full"：老流程（结算 + 开仓 + 盯市一次做完），只留给测试与补跑历史日
PHASES = ("full", "open", "mark")
#: 盘中那一轮的目标时刻（美东）。自动触发（`sell_put_open.py --tick`，v0.45.853 起每分钟核对一次）到了这一刻才跑——
#: 窗口虽从 15:15 起，自动触发不提前开；窗口下沿只对手动 `--now` 有意义
OPEN_AT_ET = (15, 30)
#: 盘中那一轮只在这个美东时间窗里才开仓：launchd 在机器睡眠时错过的任务会在唤醒后补跑，收盘后补跑就不是「盘中」了
OPEN_WINDOW_ET = ((15, 15), (15, 59))
#: 从这一天起收盘后的扫描才核对「盘中那一轮跑了没有」（v0.45.810 上线的下一个交易日；之前没有盘中任务）
OPEN_PHASE_FROM = "2026-11-24"
OPEN_OUTCOMES = ("ran", "outside_window", "error")
#: 当天已有这两种结局 ⇒ 自动触发不再跑（v0.45.853）：跑成了不重复开；抛了 / 开始了没跑完的不自动重跑——账本可能写了一半，
#: 重跑会在半截账上再记一笔 ran、把当晚的 P2 盖掉。要不要补跑由人定（手动 `--now`）
OPEN_SETTLED = ("ran", "error")


def intraday_ok(ch: Optional[dict], as_of: str) -> bool:
    """这份链是不是今天盘中的：`session_live` 为真且文件日期就是今天。休市 / 提前收盘 / 文件卡在上一场都不是。"""
    return bool(ch) and ch.get("session_live") is True and str(ch.get("vintage_date") or "")[:10] == as_of


def open_window_ok(now_et) -> bool:
    (h0, m0), (h1, m1) = OPEN_WINDOW_ET
    t = now_et.hour * 60 + now_et.minute
    return h0 * 60 + m0 <= t <= h1 * 60 + m1


def run_for_date(as_of: str,
                 contracts_fn: Optional[Callable[[str, str], Tuple[Optional[dict], Optional[str]]]] = None,
                 closes_fn: Optional[Callable[..., Any]] = None,
                 rv_fn: Optional[Callable[[str, str], Tuple[Optional[float], Optional[str]]]] = None,
                 phase: str = "full",
                 fallback_quote_fn: Optional[Callable[[str, List[str]], dict]] = None) -> Dict:
    """(a) 到期结算 → (a') 赚到权利金 90% 的 put 自动买回 → (b) 卖 call / 卖 put → (c) 盯市与净值。同日重跑幂等。`phase` 见上面 PHASES 的说明。

    整轮持账本目录锁：读 meta / 持仓 → 改 → 写回是一次读-改-写，手动补跑与定时扫描撞上时后写者会用旧快照覆盖先写者。
    `contracts_fn(ticker, as_of)` → (`fetch_cboe_raw_contracts` 形状 | None, 原因)；`closes_fn(ticker, settle_date, as_of=...)`
    → 自报场次的 dict（缺省 `options_paper_leg._default_close`）或裸数字（测试注入，视为「就是那一场的收盘」）；
    `fallback_quote_fn(ticker, [合约符号])` → `quote_held` 同形（盯市备用源，见 `FALLBACK_REASONS`）。缺省接线：没注入取链函数
    （生产）⇒ 纳斯达克；注入了取链函数而没给它 ⇒ 不兜底（测试不出网）；
    `rv_fn(ticker, as_of)` → (实际波动率 % | None, 原因)（缺省 `_default_rv`，yfinance 复权日线）。"""
    if phase not in PHASES:
        raise ValueError(f"phase 须为 {PHASES} 之一：{phase!r}")
    d = _paths()["dir"]
    d.mkdir(parents=True, exist_ok=True)
    _note(runs=1)
    try:
        with ledger_io.locked(d):
            if fallback_quote_fn is None and contracts_fn is None:
                fallback_quote_fn = _default_fallback_quote
            return _run_for_date(as_of, contracts_fn or _default_contracts, closes_fn or _default_close,
                                 rv_fn or _default_rv, phase, fallback_quote_fn)
    except Exception as exc:  # noqa: BLE001 - 登记后原样抛：调用方（日报钩子）会吞成 WARNING，计数才是红的那个
        _note(run_errors=1)
        _note_item("run_error", f"{type(exc).__name__}: {exc}")
        raise


def _run_for_date(as_of: str, contracts_fn, closes_fn, rv_fn, phase: str = "full", fallback_quote_fn=None) -> Dict:
    p = _paths()
    meta = _load_meta()
    cash = _num(meta.get("cash"))
    if cash is None:
        _log.error("[SellPutWheel] meta.cash 非有限（%r）——本日不动账", meta.get("cash"))
        return {"as_of": as_of, "error": "cash not finite"}
    if not meta.get("starting_date"):
        meta["starting_date"] = as_of
    # v3.1（v0.45.747，用户 11-06「允许加仓」）：一只可同时有多个循环 ⇒ 持仓按**循环**（`cycle` = 标的-开仓日）索引，不再按标的
    lots: Dict[str, Dict] = {_lot_key(r): r for r in ledger_io.load_jsonl(p["lots"])}
    spreads: List[Dict] = ledger_io.load_jsonl(p["spreads"])      # v7：对冲 / 牛市价差，几条腿一起开、一起结算
    events: List[Dict] = []
    skipped: List[Dict] = []
    deferred: List[Dict] = []
    chains: Dict[str, Optional[dict]] = {}
    why_no_chain: Dict[str, Optional[str]] = {}

    def chain(tk: str) -> Optional[dict]:
        if tk not in chains:
            try:
                res, why = contracts_fn(tk, as_of)
            except Exception as exc:  # noqa: BLE001
                res, why = None, f"{type(exc).__name__}: {exc}"
            chains[tk], why_no_chain[tk] = res, why
        return chains[tk]

    rv_cache: Dict[str, Tuple[Optional[float], dict, Optional[str]]] = {}

    def fetch_rv(tk: str) -> Tuple[Optional[float], dict, Optional[str]]:
        """(RV | None, rv_asof 明细, 取不到时给人看的原因)。卖 put / 卖 call 共用；一轮里每只只取一次、记一次计数（整批取不到 ⇒ P2）。"""
        if tk not in rv_cache:
            rv_cache[tk] = _fetch_rv_once(tk)
        return rv_cache[tk]

    def _fetch_rv_once(tk: str) -> Tuple[Optional[float], dict, Optional[str]]:
        try:
            rv, rv_meta = rv_fn(tk, as_of)
        except Exception as exc:  # noqa: BLE001 - 单只取不到不连坐其余；计数 + 原因进 skipped，整批取不到 ⇒ P2
            rv, rv_meta = None, {"why": f"{type(exc).__name__}: {exc}"}
        if not isinstance(rv_meta, dict):           # 测试桩可只给 (rv, None | 原因字符串)
            rv_meta = {"why": rv_meta}
        why_rv = rv_meta.get("why") or ("rv_not_positive" if _pos(rv) is None else None)
        if why_rv in RV_DETAILS:
            why_rv = f"{why_rv}（{RV_DETAILS[why_rv]}；末根 {rv_meta.get('end')}，应为 {rv_meta.get('expected')}，{rv_meta.get('n')} 根）"
        _note(rv_total=1, rv_missing=0 if _pos(rv) is not None else 1)
        if _pos(rv) is None:
            _note_item("rv_missing", f"{tk}: {why_rv}")
        return (_pos(rv), rv_meta, why_rv)

    # ── (a) 到期结算 ──
    for key, lot in list(lots.items()):
        tk = lot["ticker"]
        for leg_key in ("put", "call"):
            leg = lot.get(leg_key)
            left = _dte(as_of, leg["expiry"]) if leg else None
            if left is None or left >= 0:
                continue          # 没有这条腿 / 到期日当天及之前不结：结算要到期那一场的定稿收盘，当晚恒取不到（`_drop_forming_bar`），次日起才结
            sess = _settle_session(leg["expiry"])
            try:
                raw = closes_fn(tk, leg["expiry"], as_of=as_of)
            except TypeError:
                raw = closes_fn(tk, leg["expiry"])
            except Exception as exc:  # noqa: BLE001
                _log.warning("[SellPutWheel] %s 结算取收盘失败: %s", tk, exc)
                raw = None
            close = _resolve_close(raw, sess)
            if close["price"] is None:
                leg["settle_deferred_since"] = leg.get("settle_deferred_since") or as_of
                leg["settle_deferred_reason"] = close.get("reason")
                deferred.append({"ticker": tk, "leg": leg_key, "expiry": leg["expiry"], "reason": close.get("reason")})
                continue
            leg.pop("settle_deferred_since", None)
            leg.pop("settle_deferred_reason", None)
            n = int(lot["contracts"])
            if leg_key == "put":
                outcome = settle_put(leg["strike"], close["price"])
                if outcome == "assigned":
                    cash -= leg["strike"] * CONTRACT * n
                    lot["state"] = "shares"
                    lot["shares"] = {"n": CONTRACT * n, "assigned_price": leg["strike"], "assigned_on": as_of,
                                     "basis": round(leg["strike"] - leg["premium"], 4)}
                else:
                    lot["state"] = "closed"
                lot["put"] = None
                events.append({"date": as_of, "ticker": tk, "event": f"put_{outcome}", "strike": leg["strike"],
                               "expiry": leg["expiry"], "close": close["price"], "premium": leg["premium"],
                               "settle_session": sess, "contracts": n, "cycle": lot["cycle"]})
            else:
                outcome = settle_call(leg["strike"], close["price"])
                if outcome == "called_away":
                    cash += leg["strike"] * CONTRACT * n
                    sh = lot["shares"]
                    pnl = ((leg["strike"] - sh["assigned_price"]) * CONTRACT * n
                           + lot["premiums"] * CONTRACT * n)
                    lot["state"] = "closed"
                    lot["shares"] = None
                    events.append({"date": as_of, "ticker": tk, "event": "call_called_away", "strike": leg["strike"],
                                   "expiry": leg["expiry"], "close": close["price"], "premium": leg["premium"],
                                   "settle_session": sess, "contracts": n, "cycle": lot["cycle"],
                                   "cycle_pnl_usd": round(pnl, 2)})
                else:
                    events.append({"date": as_of, "ticker": tk, "event": "call_expired", "strike": leg["strike"],
                                   "expiry": leg["expiry"], "close": close["price"], "premium": leg["premium"],
                                   "settle_session": sess, "contracts": n, "cycle": lot["cycle"]})
                lot["call"] = None
        if lot.get("state") == "closed":
            lots.pop(key, None)

    for pos in list(spreads):
        if (_dte(as_of, pos["expiry"]) or 0) >= 0:      # 与上面同一口径：到期日当天不结
            continue
        tk, sess = pos["ticker"], _settle_session(pos["expiry"])
        try:
            raw = closes_fn(tk, pos["expiry"], as_of=as_of)
        except TypeError:
            raw = closes_fn(tk, pos["expiry"])
        except Exception as exc:  # noqa: BLE001
            _log.warning("[SellPutWheel] %s 价差结算取收盘失败: %s", tk, exc)
            raw = None
        close = _resolve_close(raw, sess)
        if close["price"] is None:
            pos["settle_deferred_since"] = pos.get("settle_deferred_since") or as_of
            pos["settle_deferred_reason"] = close.get("reason")
            deferred.append({"ticker": tk, "leg": pos["kind"], "expiry": pos["expiry"], "reason": close.get("reason")})
            continue
        n = int(pos["contracts"])
        value = round(SP.value_at(pos["legs"], close["price"]) * CONTRACT * n, 2)
        cash += value
        spreads.remove(pos)
        events.append({"date": as_of, "ticker": tk, "event": "spread_settled", "kind": pos["kind"], "structure": pos["structure"],
                       "cycle": pos["cycle"], "for_cycle": pos.get("for_cycle"), "expiry": pos["expiry"], "contracts": n,
                       "legs": [{k: l[k] for k in ("symbol", "cp", "strike", "qty", "price")} for l in pos["legs"]],
                       "close": close["price"], "settle_session": sess, "net_cost_usd": pos["net_cost_usd"],
                       "settle_value_usd": value, "realized_usd": round(value - pos["net_cost_usd"], 2),
                       "rule_version": pos.get("rule_version")})

    # ── (a') 自动买回（v5，v0.45.850）：在开新仓之前，释放的担保额度当天其他标的可用 ──
    # 判不了的（链没取到 / 不是盘中报价 / 报价坏）进 close_unjudged——不沿用旧 mark；「没到门槛」是常态，不记。
    # v0.45.855：CBOE 整条链因 FALLBACK_REASONS 取不到 ⇒ 问备用源（同一判据：当天、盘中、有现价），备用报价不进 chains
    close_unjudged: List[Dict] = []
    close_tks = set()
    buy_fb: Dict[str, Tuple[Optional[Dict], Dict]] = {}
    for key, lot in (list(lots.items()) if phase != "mark" else ()):
        tk, leg = lot["ticker"], lot.get("put")
        if not leg or (_dte(as_of, leg["expiry"]) or 0) < 0:      # 已过到期日的等结算，不买回
            continue
        close_tks.add(tk)
        ch = chain(tk)
        ask = spot = c = None
        src, qtime = "cboe", (ch or {}).get("payload_last_trade_time")
        if not ch and fallback_quote_fn is not None and why_no_chain.get(tk) in FALLBACK_REASONS:
            if tk not in buy_fb:
                buy_fb[tk] = _fallback_buyback(tk, lots, as_of, fallback_quote_fn, why_no_chain.get(tk))
            q, rec = buy_fb[tk]
            cboe = f"CBOE：{why_no_chain.get(tk)}"
            if q is None:
                row = {"reason": "quote_not_intraday" if rec["reason"] == "fallback_not_intraday" else "no_chain",
                       "detail": f"{cboe}；{FALLBACK_SOURCE_ZH}：{FALLBACK_FAIL_TEXT.get(rec['reason'], rec['reason'])}"}
            else:
                src, qtime = FALLBACK_SOURCE, q.get("payload_last_trade_time")
                spot = _pos(q.get("underlying_price"))
                c = (q.get("quotes") or {}).get(leg["symbol"])
                ask, why = put_buyback_ask(c, leg["strike"], spot)
                row = {"reason": why, "detail": f"按{FALLBACK_SOURCE_ZH}报价判（{cboe}）"}
        elif not ch:
            row = {"reason": "no_chain", "detail": why_no_chain.get(tk)}
        elif phase == "open" and not intraday_ok(ch, as_of):
            row = {"reason": "quote_not_intraday",
                   "detail": f"session_live={ch.get('session_live')} vintage={ch.get('vintage_date')}"}
        else:
            spot = _pos(ch.get("underlying_price"))
            c = next((x for x in ch["contracts"] if x.get("symbol") == leg["symbol"]), None)
            ask, why = put_buyback_ask(c, leg["strike"], spot)
            row = {"reason": why}
        if ask is None:
            close_unjudged.append({"ticker": tk, "cycle": lot["cycle"], "strike": leg["strike"], "expiry": leg["expiry"], **row})
            continue
        limit = close_limit(leg["premium"])
        if ask > limit + 1e-9:
            continue
        n = int(lot["contracts"])
        cash -= ask * CONTRACT * n
        lots.pop(key)
        events.append({"date": as_of, "ticker": tk, "event": "put_closed_auto", "strike": leg["strike"],
                       "expiry": leg["expiry"], "symbol": leg["symbol"], "premium": leg["premium"], "close_price": ask,
                       "close_bid": _num(c.get("bid")), "close_limit": limit, "spot": spot, "contracts": n,
                       "cycle": lot["cycle"], "realized_usd": round((leg["premium"] - ask) * CONTRACT * n, 2),
                       "dte": _dte(as_of, leg["expiry"]), "quote_time": qtime, "phase": phase,
                       # 两个版本分开记：触发平仓的规则 / 当初开这张的规则（缺 = v1）
                       "rule_version": _VERSION, "open_rule_version": leg.get("rule_version"),
                       # v0.45.855：按备用源报价买回的另记来源（缺 = CBOE，存量事件都没有这个键）
                       **({"quote_source": src} if src != "cboe" else {})})
    # 当天买回过的标的不再开：从**落盘的事件**判（平掉的那笔已不在持仓里，同日重跑只看持仓会漏掉）
    closed_today = {e["ticker"] for e in (events + ledger_io.load_jsonl(p["events"]) if phase != "mark" else ())
                    if e["event"] == "put_closed_auto" and e["date"] == as_of}

    # ── (b) 卖 call（有股票、没有未到期 call）──（v0.45.810：收盘后的 mark 阶段不开仓）
    for key, lot in (lots.items() if phase != "mark" else ()):
        tk = lot["ticker"]
        if lot.get("state") != "shares" or lot.get("call"):
            continue
        if any(x["ticker"] == tk for x in deferred):
            skipped.append({"ticker": tk, "leg": "call", "reason": "settle_deferred"})
            continue
        ch = chain(tk)
        if not ch:
            skipped.append({"ticker": tk, "leg": "call", "reason": "no_chain", "detail": why_no_chain.get(tk)})
            continue
        if phase == "open" and not intraday_ok(ch, as_of):
            skipped.append({"ticker": tk, "leg": "call", "reason": "quote_not_intraday",
                            "detail": f"session_live={ch.get('session_live')} vintage={ch.get('vintage_date')}"})
            continue
        rv, rv_meta, why_rv = fetch_rv(tk)
        if rv is None:
            skipped.append({"ticker": tk, "leg": "call", "reason": "no_rv", "detail": why_rv})
            continue
        close = _pos(rv_meta.get("close"))
        rose, trigger = call_rise_ok(lot["shares"]["assigned_price"], close)
        if rose is None:
            skipped.append({"ticker": tk, "leg": "call", "reason": "no_close", "trigger": trigger,
                            "detail": f"场次 {rv_meta.get('end')}"})
            continue
        if not rose:
            skipped.append({"ticker": tk, "leg": "call", "reason": "not_risen", "close": close,
                            "close_session": rv_meta.get("end"), "trigger": trigger,
                            "detail": f"收盘 {close}（{rv_meta.get('end')}）< 接货价 {lot['shares']['assigned_price']} × "
                                      f"(1 + {CONFIG['call_min_rise_pct']}%) = {trigger}"})
            continue
        c, why, info = pick_call(ch["contracts"], lot["shares"]["basis"], _pos(ch.get("underlying_price")), as_of,
                                 rv_pct=rv)
        if c is None:
            skipped.append({"ticker": tk, "leg": "call", "reason": why, **info})
            continue
        n = int(lot["contracts"])
        cash += c["bid"] * CONTRACT * n
        lot["premiums"] = round(lot["premiums"] + c["bid"], 4)
        extra = {"spot_at_open": _pos(ch.get("underlying_price")), "dte_at_open": _dte(as_of, c["expiry"]),
                 "close": close, "close_session": rv_meta.get("end"), "trigger": trigger,
                 "annual_yield_pct": info["annual_yield_pct"], "iv_pct": info["iv_pct"], "rv_pct": info["rv_pct"],
                 "iv_rv": info["iv_rv"], "score": info["score"], "rv_end": rv_meta.get("end"), "rule_version": _VERSION,
                 "fill": fill_quote(c, n), "quote_time": ch.get("payload_last_trade_time"), "phase": phase}
        lot["call"] = {"symbol": c["symbol"], "strike": c["strike"], "expiry": c["expiry"], "premium": c["bid"],
                       "sold_on": as_of, "delta": c.get("delta"), "last_mark": mark_of(c) or c["bid"],
                       "last_mark_date": as_of, "stale_days": 0, **extra}
        events.append({"date": as_of, "ticker": tk, "event": "call_sold", "strike": c["strike"], "expiry": c["expiry"],
                       "premium": c["bid"], "contracts": n, "cycle": lot["cycle"], "delta": c.get("delta"),
                       "basis_floor": lot["shares"]["basis"], "spread_pct": round(_spread_pct(c) * 100, 2), **extra})

    # ── (b″) 对冲没有保护的持股（v7）：先于卖 put，现金先留给保护 ──
    def open_chain(tk: str, leg: str) -> Optional[dict]:
        """能拿来开仓的链（当天、盘中、有现价）；不能 ⇒ 记一条 skipped、返回 None。结算延期的标的也不开。"""
        row = {"ticker": tk, "leg": leg}
        if any(x["ticker"] == tk for x in deferred):
            skipped.append({**row, "reason": "settle_deferred"})
            return None
        ch = chain(tk)
        if not ch:
            skipped.append({**row, "reason": "no_chain", "detail": why_no_chain.get(tk)})
            return None
        if phase == "open" and not intraday_ok(ch, as_of):
            skipped.append({**row, "reason": "quote_not_intraday",
                            "detail": f"session_live={ch.get('session_live')} vintage={ch.get('vintage_date')}"})
            return None
        if _pos(ch.get("underlying_price")) is None:
            skipped.append({**row, "reason": "no_price"})
            return None
        return ch

    def open_spread(tk: str, kind: str, pick: dict, n: int, ch: dict, cycle: str, **extra) -> None:
        nonlocal cash
        cost = round(SP.net_cost(pick["legs"]) * CONTRACT * n, 2)
        cash -= cost
        base = {"ticker": tk, "kind": kind, "structure": pick["structure"], "cycle": cycle, "contracts": n,
                "expiry": pick["expiry"], "net_cost_usd": cost,
                "max_loss_usd": round(SP.max_loss(pick["legs"]) * CONTRACT * n, 2), "spot_at_open": _pos(ch.get("underlying_price")),
                "dte_at_open": pick["dte"], "quote_time": ch.get("payload_last_trade_time"), "phase": phase,
                "rule_version": _VERSION, **extra}
        spreads.append({**base, "opened_on": as_of,
                        "legs": [{**l, "last_mark": (l["bid"] + l["ask"]) / 2.0, "last_mark_date": as_of, "stale_days": 0}
                                 for l in pick["legs"]]})
        events.append({"date": as_of, "event": "spread_opened", **base, "legs": pick["legs"]})

    def reserved_cash() -> float:
        return _reserved_puts(lots) + sum(SP.collateral_usd(x) for x in spreads)

    for lot in (list(lots.values()) if phase != "mark" and "hedge" in CONFIG["spread_kinds"] else ()):
        tk, key = lot["ticker"], _lot_key(lot)
        if not lot.get("shares") or any(x["kind"] == "hedge" and x.get("for_cycle") == key for x in spreads):
            continue
        ch = open_chain(tk, "hedge")
        if ch is None:
            continue
        n_sh, spot = int(lot["shares"]["n"]), _pos(ch["underlying_price"])
        n = n_sh // CONTRACT
        cap = lot["shares"]["assigned_price"] * n_sh * float(SP.CONFIG["hedge_year_cap_pct"]) / 100.0
        spent = SP.hedge_spent(ledger_io.load_jsonl(p["events"]) + events, key, as_of)
        pick, why, info = SP.pick_hedge(ch["contracts"], spot, as_of, _liquid, year_room=(cap - spent) / n_sh)
        if pick is None:
            skipped.append({"ticker": tk, "leg": "hedge", "cycle": key, "reason": why, **info})
            continue
        if cash - reserved_cash() < SP.net_cost(pick["legs"]) * n_sh - 1e-9:
            skipped.append({"ticker": tk, "leg": "hedge", "cycle": key, "reason": "no_cash", **info})
            continue
        open_spread(tk, "hedge", pick, n, ch, f"{key}/hedge-{as_of}", for_cycle=key, considered=info["considered"],
                    year_spent_before_usd=round(spent, 2), year_cap_usd=round(cap, 2))

    # ── (b') 卖 put（无仓的标的）：按综合分（年化 × IV/RV）从高到低排，逐只判额度 ──
    cands: List[Tuple[float, str, dict, dict]] = []
    for tk in (CONFIG["universe"] if phase != "mark" else ()):
        # v3.1：已有未到期 put / 持股不再挡（允许加仓）；但同一只**一天最多新开一笔**（同日重跑幂等、循环号 = 标的-日期不撞），
        # 结算延期的标的当天也不加（那一只的收盘还没拿到）
        if any(l["ticker"] == tk and l.get("opened_on") == as_of for l in lots.values()):
            continue
        if tk in closed_today:
            skipped.append({"ticker": tk, "leg": "put", "reason": "closed_today"})
            continue
        if any(x["ticker"] == tk for x in deferred):
            skipped.append({"ticker": tk, "leg": "put", "reason": "settle_deferred"})
            continue
        ch = chain(tk)
        if not ch:
            skipped.append({"ticker": tk, "leg": "put", "reason": "no_chain", "detail": why_no_chain.get(tk)})
            continue
        if phase == "open" and not intraday_ok(ch, as_of):
            skipped.append({"ticker": tk, "leg": "put", "reason": "quote_not_intraday",
                            "detail": f"session_live={ch.get('session_live')} vintage={ch.get('vintage_date')}"})
            continue
        spot = _pos(ch.get("underlying_price"))
        if spot is None:
            skipped.append({"ticker": tk, "leg": "put", "reason": "no_price"})
            continue
        rv, rv_meta, why_rv = fetch_rv(tk)
        c, why, info = pick_put(ch["contracts"], spot, CONFIG["accept_price"].get(tk), as_of, rv_pct=rv)
        if c is None:
            skipped.append({"ticker": tk, "leg": "put", "reason": why, **info,
                            **({"detail": why_rv} if why == "no_rv" else {})})
            continue
        dte = _dte(as_of, c["expiry"])
        cands.append((info["score"], tk, c, {**info, "spot": spot, "dte": dte, "rv_end": rv_meta.get("end")}))
    cands.sort(key=lambda x: -x[0])
    # 额度按**当天**的价估：要在候选取完链之后算（v0.45.752：原先在取链前算，持股 + 未到期 call 的那只卖 call 那步不取链 ⇒
    # 持股按接货价、call 负债按旧 mark 计，股价大涨后少算持股市值、多开一笔）。取链只取一次；没取过链的持仓仍用已记的价 / mark
    meta_nav = _nav_estimate(cash, lots, chains, chain, spreads=spreads) if cands else None
    for _score, tk, c, info in cands:
        n_cap, n_cash = put_size(c["strike"], c["bid"], meta_nav["nav"],
                                 _reserved_and_shares(lots, meta_nav) + sum(SP.risk_usd(x) for x in spreads),
                                 cash, reserved_cash())
        if n_cap < 1:
            skipped.append({"ticker": tk, "leg": "put", "reason": "total_cap", "strike": c["strike"]})
            continue
        if n_cash < 1:
            skipped.append({"ticker": tk, "leg": "put", "reason": "no_cash", "strike": c["strike"]})
            continue
        n = min(n_cap, n_cash)
        cash += c["bid"] * CONTRACT * n
        cycle = f"{tk}-{as_of}"
        lots[cycle] = {"ticker": tk, "state": "put", "cycle": cycle, "contracts": n, "opened_on": as_of,
                    "premiums": c["bid"], "shares": None, "call": None,
                    "put": {"symbol": c["symbol"], "strike": c["strike"], "expiry": c["expiry"], "premium": c["bid"],
                            "sold_on": as_of, "delta": c.get("delta"), "last_mark": mark_of(c) or c["bid"],
                            "last_mark_date": as_of, "stale_days": 0, "spot_at_open": info["spot"],
                            "accept_price": info["accept_price"], "accept_price_source": info["accept_price_source"],
                            "annual_yield_pct": info["annual_yield_pct"], "dte_at_open": info["dte"],
                            "iv_pct": info["iv_pct"], "rv_pct": info["rv_pct"], "iv_rv": info["iv_rv"],
                            "score": info["score"], "rv_end": info["rv_end"], "rule_version": _VERSION,
                            "fill": fill_quote(c, n)}}
        events.append({"date": as_of, "ticker": tk, "event": "put_sold", "strike": c["strike"], "expiry": c["expiry"],
                       "premium": c["bid"], "contracts": n, "cycle": cycle, "delta": c.get("delta"),
                       "spot": info["spot"], "accept_price": info["accept_price"],
                       "accept_price_source": info["accept_price_source"], "annual_yield_pct": info["annual_yield_pct"],
                       "dte": info["dte"], "spread_pct": round(_spread_pct(c) * 100, 2),
                       "iv_pct": info["iv_pct"], "rv_pct": info["rv_pct"], "iv_rv": info["iv_rv"], "score": info["score"],
                       "rv_end": info["rv_end"], "rule_version": _VERSION, "fill": fill_quote(c, n),
                       "quote_time": chains[tk].get("payload_last_trade_time") if chains.get(tk) else None,
                       "phase": phase})

    # ── (b‴) 牛市价差（v7）：排在卖 put 之后，用剩下的额度；每只每种同时只持一笔 ──
    for tk in (CONFIG["universe"] if phase != "mark" else ()):
        for kind in (k for k in SP.BULL_KINDS if k in CONFIG["spread_kinds"]):
            cycle = f"{tk}-{kind}-{as_of}"
            if any(x["ticker"] == tk and x["kind"] == kind for x in spreads):
                continue
            ch = open_chain(tk, kind)
            if ch is None:
                continue
            _rv, rv_meta, why_rv = fetch_rv(tk)
            # 这份日线被判无效（`_default_rv`：最近一场是公司行动空行）时明细里仍带着 close / sma ⇒ 先看 RV，同 covered call
            up = SP.trend_ok(rv_meta.get("close"), rv_meta.get("sma")) if _rv is not None else None
            if not up:
                skipped.append({"ticker": tk, "leg": kind, "reason": "no_trend" if up is None else "below_trend",
                                "close": rv_meta.get("close"), "sma": rv_meta.get("sma"),
                                "detail": why_rv if up is None else f"收盘 {rv_meta['close']:.2f} < {SP.CONFIG['trend_window']} 日均线 {rv_meta['sma']:.2f}"})
                continue
            pick, why = SP.pick_bull(kind, ch["contracts"], _pos(ch["underlying_price"]), as_of, _liquid)
            if pick is None:
                skipped.append({"ticker": tk, "leg": kind, "reason": why})
                continue
            nav_now = _nav_estimate(cash, lots, chains, chain, spreads=spreads)
            room = (nav_now["nav"] * CONFIG["total_cap_pct"] / 100.0 - _reserved_and_shares(lots, nav_now)
                    - sum(SP.risk_usd(x) for x in spreads))
            n, why = SP.bull_size(pick["legs"], nav_now["nav"], room, cash - reserved_cash())
            if n < 1:
                skipped.append({"ticker": tk, "leg": kind, "reason": why})
                continue
            open_spread(tk, kind, pick, n, ch, cycle, close=rv_meta["close"], sma=rv_meta["sma"], close_session=rv_meta.get("end"))

    if phase == "open":
        # 只为判买回而取的链不进「整批取不到」的计数：名单外持仓取得到会掩盖名单那只断了（反过来也会误报）
        close_only = close_tks - set(CONFIG["universe"]) - {l["ticker"] for l in lots.values() if l.get("shares")}
        return _finish_open(as_of, p, meta, cash, lots, events, skipped, deferred, chains, why_no_chain,
                            close_unjudged, close_only, {tk: rec for tk, (_q, rec) in buy_fb.items()}, spreads=spreads)

    # ── (c) 盯市与净值 ──
    if phase == "mark":
        _check_open_ran(as_of, meta)
    mark_fb: Dict[str, Dict] = {}
    nav_info = _nav_estimate(cash, lots, chains, chain, mark=True, as_of=as_of, mark_quote=fallback_quote_fn,
                             why_no_chain=why_no_chain, fallback_log=mark_fb, spreads=spreads)
    # 同日重跑：腿当天已由备用源盯过就不再问（见 `_fallback_quotes`），那次的报价时间只在上一轮的记录里——原样沿用，
    # 否则重跑会把它写成空，meta.json 不再逐字节幂等
    prev_run = meta.get("last_run") or {}
    prev_fb = (prev_run.get("mark_fallback") or {}) if prev_run.get("date") == as_of else {}
    for tk, fb in list(mark_fb.items()):
        if fb.pop("asked", True) is False and tk in prev_fb:
            mark_fb[tk] = prev_fb[tk]
    for tk, fb in mark_fb.items():
        _note(mark_fallback_used=1 if fb["ok"] else 0, mark_fallback_failed=0 if fb["ok"] else 1)
        if not fb["ok"]:
            _note_item("mark_fallback_failed", f"{tk}: {fb.get('reason')}")
    fetched = dict(chains)          # v3.2：名单外仍有持仓的标的（XOM / WMT）也要取链盯市，取不到同样算数
    n_missing = sum(1 for v in fetched.values() if v is None)
    max_def = max([(_dte(l[k]["settle_deferred_since"], as_of) or 0) for l in lots.values() for k in ("put", "call")
                   if l.get(k) and l[k].get("settle_deferred_since")]
                  + [(_dte(x["settle_deferred_since"], as_of) or 0) for x in spreads if x.get("settle_deferred_since")] or [0])
    _note(chain_total=len(fetched), chain_missing=n_missing, max_deferred_days=max_def)
    for tk, why in why_no_chain.items():
        if chains.get(tk) is None:
            _note_item("chain_missing", f"{tk}: {why}")
    # 事件先落盘（按 (日期, 标的, 事件, 圈) 去重——同日重跑不重复记），净值行里的事件数按**落盘后**该日的条数算：
    # 数「本次新增」的话，同日重跑那一行会变成 0，账本文件就不再逐字节幂等（测试抓到的）
    _write_events(p, events)
    n_events_today = sum(1 for e in ledger_io.load_jsonl(p["events"]) if e["date"] == as_of)
    row = {"date": as_of, "cash": round(cash, 2), "nav": round(nav_info["nav"], 2),
           "shares_value": round(nav_info["shares_value"], 2), "liability": round(nav_info["liability"], 2),
           "reserved_puts": round(_reserved_puts(lots), 2), "n_lots": len(lots),
           "states": {key: l["state"] for key, l in lots.items()}, "prices": nav_info["prices"],
           "n_events": n_events_today, "skipped": len(skipped), "deferred": len(deferred),
           "spreads_value": round(nav_info["spreads_value"], 2), "n_spreads": len(spreads),
           "reserved_spreads": round(sum(SP.collateral_usd(x) for x in spreads), 2)}
    meta.update(cash=round(cash, 2), last_run_date=as_of, version=_VERSION, config_snapshot=_config_snapshot(),
                last_run={"date": as_of, "skipped": skipped, "deferred": deferred,
                          "chain_errors": {tk: w for tk, w in why_no_chain.items() if chains.get(tk) is None},
                          # chain_errors 照实记 CBOE 的状态；备用源问没问、用没用上另记在这里（没问过就没有这个键）
                          **({"mark_fallback": mark_fb} if mark_fb else {})})
    # 写盘顺序：持仓 → （事件已写）→ 净值（按日期去重）→ meta（最后写，meta 是「这天跑完了」的标记）
    ledger_io.write_jsonl(p["lots"], [_scrub(l) for l in lots.values()])
    _write_spreads(p, spreads)
    eq = [r for r in ledger_io.load_jsonl(p["equity"]) if r.get("date") != as_of]
    eq.append(row)
    ledger_io.write_jsonl(p["equity"], [_scrub(r) for r in sorted(eq, key=lambda r: r["date"])])
    ledger_io.write_json(p["meta"], _scrub(meta))
    return {"as_of": as_of, "nav": row["nav"], "cash": row["cash"], "events": events, "skipped": skipped,
            "deferred": deferred, "n_lots": len(lots)}


def _write_events(p: Dict[str, Path], events: List[Dict]) -> None:
    prior = ledger_io.load_jsonl(p["events"])
    seen = {(e["date"], e["ticker"], e["event"], e.get("cycle")) for e in prior}
    for e in events:
        if (e["date"], e["ticker"], e["event"], e.get("cycle")) not in seen:
            ledger_io.append_jsonl(p["events"], _scrub(e))
            seen.add((e["date"], e["ticker"], e["event"], e.get("cycle")))


def _write_spreads(p: Dict[str, Path], spreads: List[Dict]) -> None:
    """从没开过价差就不建文件；开过之后清空也照写（空表 = 都结算完了）。"""
    if spreads or p["spreads"].exists():
        ledger_io.write_jsonl(p["spreads"], [_scrub(x) for x in spreads])


def _finish_open(as_of, p, meta, cash, lots, events, skipped, deferred, chains, why_no_chain, close_unjudged,
                 close_only, buyback_fallback=None, *, spreads: List[Dict]) -> Dict:
    """盘中那一轮的收尾：事件 → 持仓 → meta（含 last_open_run）。不写净值行（净值曲线是收盘口径，由 mark 阶段写）。
    这一轮在另一个进程里跑，计数进不了当晚扫描的 scan_timing ⇒ 把本进程的计数快照存进 last_open_run，mark 阶段再转进计数。"""
    counted = {tk: v for tk, v in chains.items() if tk not in close_only}
    _note(chain_total=len(counted), chain_missing=sum(1 for v in counted.values() if v is None))
    for tk, why in why_no_chain.items():
        if chains.get(tk) is None:
            _note_item("chain_missing", f"{tk}: {why}")
    _write_events(p, events)
    meta.update(cash=round(cash, 2), version=_VERSION, config_snapshot=_config_snapshot(),
                last_open_run={"date": as_of, "outcome": "ran", "skipped": skipped, "deferred": deferred,
                               "close_unjudged": close_unjudged,
                               "chain_errors": {tk: w for tk, w in why_no_chain.items() if chains.get(tk) is None},
                               "quote_times": {tk: (c or {}).get("payload_last_trade_time") for tk, c in chains.items()},
                               # v0.45.855：自动买回问备用源的结果（没问过就没有这个键）
                               **({"buyback_fallback": buyback_fallback} if buyback_fallback else {}),
                               "stats": stats()})
    ledger_io.write_jsonl(p["lots"], [_scrub(l) for l in lots.values()])
    _write_spreads(p, spreads)
    ledger_io.write_json(p["meta"], _scrub(meta))
    return {"as_of": as_of, "phase": "open", "cash": round(cash, 2), "events": events, "skipped": skipped,
            "deferred": deferred, "close_unjudged": close_unjudged, "n_lots": len(lots)}


def _check_open_ran(as_of: str, meta: Dict) -> None:
    """mark 阶段：当天盘中那一轮跑了没有。没有记录 / 窗口外 / 抛了 ⇒ open_missing（P2）；跑了 ⇒ 把那一轮的计数并进本进程，
    让「整轮抛 / 链全取不到 / RV 全没算出来」照样经 scan_timing → alert_manager 报出来。"""
    if as_of < OPEN_PHASE_FROM:
        return
    rec = meta.get("last_open_run") or {}
    if rec.get("date") != as_of or rec.get("outcome") != "ran":
        why = "没有记录（机器没开 / 睡眠 / 任务没装）" if rec.get("date") != as_of else f"{rec.get('outcome')}：{rec.get('detail')}"
        _note(open_missing=1)
        _note_item("open_missing", f"{as_of} 盘中开仓那一轮：{why}")
        return
    st = rec.get("stats") or {}
    _note(run_errors=int(st.get("run_errors") or 0), rv_total=int(st.get("rv_total") or 0),
          rv_missing=int(st.get("rv_missing") or 0))
    if st.get("all_chains_missing"):
        _note(open_chains_missing=1)
        _note_item("open_chains_missing", f"{as_of} 盘中那一轮取链的 {st.get('chain_total')} 只一只都没取到")
    for it in (st.get("items") or [])[:3]:
        _note_item(f"open:{it.get('kind')}", it.get("detail"))


def record_open_outcome(as_of: str, outcome: str, detail: Optional[str], *, only_if_absent: bool = False) -> bool:
    """盘中入口没跑成 run_for_date 时（窗口外 / 抛了）也落一笔，mark 阶段据此报 P2；跑成了由 `_finish_open` 记。
    `only_if_absent`（v0.45.853，自动触发错过窗口时用）：当天已有任何记录就不写——每分钟一次的核对只记一次，
    也不拿 outside_window 盖掉更具体的 error。→ 这一笔写了没有。"""
    if outcome not in OPEN_OUTCOMES:
        raise ValueError(outcome)
    p = _paths()
    p["dir"].mkdir(parents=True, exist_ok=True)
    with ledger_io.locked(p["dir"]):
        meta = _load_meta()
        prev = meta.get("last_open_run") or {}
        if prev.get("date") == as_of and (prev.get("outcome") == "ran" or only_if_absent):
            return False                            # 同一天已经跑成过（比如手动补跑后又被 launchd 补触发），不覆盖
        meta["last_open_run"] = {"date": as_of, "outcome": outcome, "detail": detail}
        ledger_io.write_json(p["meta"], _scrub(meta))
    return True


def open_outcome_on(as_of: str) -> Optional[Dict]:
    """当天盘中那一轮的记录（`meta.last_open_run` 的日期是 as_of 才算）；没有 ⇒ None。不持锁：meta 是原子替换写的，
    读到的不是旧版就是新版。给每分钟一次的自动触发先看一眼——真要动手前由 `claim_open_run` 持锁再核对一次。"""
    rec = _load_meta().get("last_open_run") or {}
    return rec if rec.get("date") == as_of else None


def claim_open_run(as_of: str, detail: str) -> Optional[Dict]:
    """自动触发的「先占后跑」（v0.45.853）：持锁核对当天的记录——已是 ran / error（`OPEN_SETTLED`）⇒ 原样返回，调用方不跑；
    否则先落一笔 `error`（detail = 已开始、没跑完）再返回 None，调用方接着跑 phase="open"。

    跑成了 `_finish_open` 把它盖成 ran；抛了由调用方 `record_open_outcome` 盖成具体的错；进程半路没了 / 跑完没留下结局
    （`_run_for_date` 提前返回）⇒ 这笔留着：之后每分钟一次的触发不会重跑，当晚 mark 照样报 open_missing ⇒ P2。
    「跑了没有」只认落了盘的记录：先跑后记的话，任何没走到 `_finish_open` 的一轮都会在一分钟后被再跑一遍。
    不加新结局码：mark 阶段与 Alpha Bot 接货页都已认得 error。"""
    p = _paths()
    p["dir"].mkdir(parents=True, exist_ok=True)
    with ledger_io.locked(p["dir"]):
        meta = _load_meta()
        prev = meta.get("last_open_run") or {}
        if prev.get("date") == as_of and prev.get("outcome") in OPEN_SETTLED:
            return prev
        meta["last_open_run"] = {"date": as_of, "outcome": "error", "detail": detail}
        ledger_io.write_json(p["meta"], _scrub(meta))
    return None


# ═══════════════════════════ 用户手动干预（v0.45.807） ═══════════════════════════
# 规则里没有人工开平仓（v5 起有「赚到权利金 90% 自动买回」，那是规则，事件名 `put_closed_auto`，与这里无关）——这两个入口只在**用户明确指示**时用，每一笔都落盘标明是人工的：
# 平仓记 `put_closed_manual`；新开的 put 照记 `put_sold`（页面 / KPI 照常认），但 `rule_version = "manual"`，
# 比较规则表现时按它排除。成交价由调用方给、连同来源与价格所属日期一起记（不在这里取数、不猜）。
# ⚠️ 手动开仓**不判 60% 总额度**（用户指示可越过，越过多少照实记进 `cap_check`），但现金担保仍要够——
# 现金不够担保是账本自洽性的问题，不是规则选择，越不过去。
MANUAL_RULE = "manual"


def _occ_ok(symbol: str, ticker: str, cp: str, strike: float, expiry: str) -> bool:
    """OCC 代码（如 NVDA261224P00110000）与标的 / 方向 / 行权价 / 到期日逐项一致。"""
    try:
        d = date.fromisoformat(expiry)
    except (TypeError, ValueError):
        return False
    want = f"{ticker}{d:%y%m%d}{cp}{int(round(strike * 1000)):08d}"
    return symbol == want


def _manual_common(as_of: str, price, price_source: str, note: str) -> float:
    if _iso_day(as_of) != as_of:
        raise ValueError(f"as_of 须为 YYYY-MM-DD：{as_of!r}")
    px = _pos(price)
    if px is None:
        raise ValueError(f"成交价须为正的有限数：{price!r}")
    if not (isinstance(price_source, str) and price_source.strip()):
        raise ValueError("必须写明成交价来源（price_source）")
    if not (isinstance(note, str) and note.strip()):
        raise ValueError("必须写明是谁、为什么手动操作（note）")
    return px


def manual_close_put(as_of: str, cycle: str, price: float, *, price_source: str, price_date: str, note: str) -> Dict:
    """用户指示：按给定价买回某个循环未到期的 put，那一圈结束。返回写下的事件。"""
    px = _manual_common(as_of, price, price_source, note)
    p = _paths()
    with ledger_io.locked(p["dir"]):
        meta = _load_meta()
        cash = _num(meta.get("cash"))
        if cash is None:
            raise ValueError(f"meta.cash 非有限：{meta.get('cash')!r}")
        lots = {_lot_key(r): r for r in ledger_io.load_jsonl(p["lots"])}
        lot = lots.get(cycle)
        if lot is None or not lot.get("put") or lot.get("state") != "put":
            raise ValueError(f"没有这个持 put 的循环：{cycle!r}（已平 / 已结算 / 已接货的不能再平）")
        leg, n = lot["put"], int(lot["contracts"])
        cash -= px * CONTRACT * n
        ev = {"date": as_of, "ticker": lot["ticker"], "event": "put_closed_manual", "strike": leg["strike"],
              "expiry": leg["expiry"], "symbol": leg["symbol"], "premium": leg["premium"], "close_price": px,
              "contracts": n, "cycle": cycle, "realized_usd": round((leg["premium"] - px) * CONTRACT * n, 2),
              "price_source": price_source, "price_date": price_date, "note": note, "rule_version": MANUAL_RULE}
        lots.pop(cycle)
        ledger_io.append_jsonl(p["events"], _scrub(ev))
        ledger_io.write_jsonl(p["lots"], [_scrub(l) for l in lots.values()])
        meta["cash"] = round(cash, 2)
        ledger_io.write_json(p["meta"], _scrub(meta))
    return ev


def manual_sell_put(as_of: str, ticker: str, symbol: str, strike: float, expiry: str, premium: float,
                    contracts: int = 1, *, price_source: str, price_date: str, note: str,
                    spot: Optional[float] = None) -> Dict:
    """用户指示：按给定价卖出一张 put，开一个新循环（`rule_version = "manual"`）。返回写下的事件。"""
    px = _manual_common(as_of, premium, price_source, note)
    k = _pos(strike)
    if k is None or not _occ_ok(symbol, ticker, "P", k, expiry):
        raise ValueError(f"合约代码与标的 / 行权价 / 到期日对不上：{symbol!r} vs {ticker} {strike} {expiry}")
    dte = _dte(as_of, expiry)
    if dte is None or dte <= 0:
        raise ValueError(f"到期日须晚于 {as_of}：{expiry}")
    n = int(contracts)
    if n < 1:
        raise ValueError("张数至少 1")
    p = _paths()
    p["dir"].mkdir(parents=True, exist_ok=True)
    with ledger_io.locked(p["dir"]):
        meta = _load_meta()
        cash = _num(meta.get("cash"))
        if cash is None:
            raise ValueError(f"meta.cash 非有限：{meta.get('cash')!r}")
        lots = {_lot_key(r): r for r in ledger_io.load_jsonl(p["lots"])}
        cycle = f"{ticker}-{as_of}"
        if cycle in lots:
            raise ValueError(f"循环 {cycle} 已存在（同一只一天最多新开一笔）")
        spreads = ledger_io.load_jsonl(p["spreads"])      # v7：put 价差占着的担保与风险一样要算
        reserved_after = _reserved_puts(lots) + sum(SP.collateral_usd(x) for x in spreads) + k * CONTRACT * n
        cash_after = cash + px * CONTRACT * n
        if cash_after < reserved_after:
            raise ValueError(f"现金不够担保：开仓后现金 {cash_after:.2f} < 全部担保 {reserved_after:.2f}")
        # 总额度只记不挡：按最近一行净值（那一天的盯市）估，标明口径
        eq = ledger_io.load_jsonl(p["equity"])
        last = eq[-1] if eq else {}
        nav = _num(last.get("nav"))
        held = _reserved_and_shares(lots, {"prices": last.get("prices") or {}}) + sum(SP.risk_usd(x) for x in spreads)
        cap = None
        if nav is not None:
            room = nav * CONFIG["total_cap_pct"] / 100.0 - held
            cap = {"nav": round(nav, 2), "nav_date": last.get("date"), "held_before": round(held, 2),
                   "room_before": round(room, 2), "needed": round(k * CONTRACT * n, 2),
                   "within_cap": room >= k * CONTRACT * n}
        ay = round(annual_yield(px, k, dte), 2)
        info = {"spot_at_open": _pos(spot), "dte_at_open": dte, "annual_yield_pct": ay, "rule_version": MANUAL_RULE,
                "price_source": price_source, "price_date": price_date, "note": note, "cap_check": cap}
        lots[cycle] = {"ticker": ticker, "state": "put", "cycle": cycle, "contracts": n, "opened_on": as_of,
                       "premiums": px, "shares": None, "call": None,
                       "put": {"symbol": symbol, "strike": k, "expiry": expiry, "premium": px, "sold_on": as_of,
                               "delta": None, "last_mark": px, "last_mark_date": as_of, "stale_days": 0, **info}}
        ev = {"date": as_of, "ticker": ticker, "event": "put_sold", "strike": k, "expiry": expiry, "symbol": symbol,
              "premium": px, "contracts": n, "cycle": cycle, "spot": _pos(spot), "dte": dte, **info}
        ledger_io.append_jsonl(p["events"], _scrub(ev))
        ledger_io.write_jsonl(p["lots"], [_scrub(l) for l in lots.values()])
        meta["cash"] = round(cash_after, 2)
        ledger_io.write_json(p["meta"], _scrub(meta))
    return ev


def put_size(strike: float, bid: float, nav: float, held: float, cash: float, reserved: float) -> Tuple[int, int]:
    """v3 张数（纯函数）：(总额度容得下的张数, 现金担保容得下的张数)，调用方取两者较小。
    总额度：held + 行权价 × 100 × n ≤ NAV × total_cap_pct%。现金：开仓后现金（含收到的权利金）≥ 全部 put 担保。"""
    per = strike * CONTRACT
    room = nav * CONFIG["total_cap_pct"] / 100.0 - held
    n_cap = int(math.floor(room / per + 1e-9)) if per > 0 else 0
    net = per - bid * CONTRACT                 # 每多一张，担保增加 per、现金增加 bid × 100
    free = cash - reserved
    n_cash = int(math.floor(free / net + 1e-9)) if net > 0 else n_cap
    return max(n_cap, 0), max(n_cash, 0)


def _lot_key(lot: Dict) -> str:
    """持仓的索引键 = 循环号（标的-开仓日）。缺循环号的旧行退回标的名（v3.1 之前一只一条）。"""
    return str(lot.get("cycle") or lot["ticker"])


def _reserved_puts(lots: Dict[str, Dict]) -> float:
    return sum(l["put"]["strike"] * CONTRACT * int(l["contracts"]) for l in lots.values() if l.get("put"))


def _reserved_and_shares(lots: Dict[str, Dict], nav_info: Dict) -> float:
    """put 担保 + 持股市值（总担保上限的分子）。持股市值取当天链上的价；没取到沿用上次盯市价，再没有才按接货价
    （与 `_nav_estimate` 同一条回落链——分子分母各用各的价会让额度忽大忽小）。"""
    tot = _reserved_puts(lots)
    for l in lots.values():
        if l.get("shares"):
            px = (nav_info["prices"].get(l["ticker"]) or l["shares"].get("last_price")
                  or l["shares"]["assigned_price"])
            tot += px * l["shares"]["n"]
    return tot


def _fallback_buyback(tk: str, lots: Dict[str, Dict], as_of: str, quote_fn, cboe_reason: Optional[str]) -> Tuple[Optional[Dict], Dict]:
    """自动买回用：向备用源要这只票所有未到期 put 的报价（一次请求）。→ (可用的那份 | None, 落盘的记录)。永不抛。

    与 CBOE 盘中开仓 / 买回同一判据（`intraday_ok`）：`session_live` 为真且 `vintage_date` 恰是今天，否则整份不用
    （`fallback_not_intraday`）。逐张合约的坏报价、缺现价由调用方用 `put_buyback_ask` 判，与 CBOE 一字不差。"""
    need = sorted({l["put"]["symbol"] for l in lots.values()
                   if l["ticker"] == tk and l.get("put") and (_dte(as_of, l["put"]["expiry"]) or 0) >= 0})
    rec = {"source": FALLBACK_SOURCE, "cboe_reason": cboe_reason, "ok": False, "reason": None, "symbols": need,
           "session_live": None, "vintage_date": None, "quote_time": None}
    try:
        q = quote_fn(tk, need)
    except Exception as exc:  # noqa: BLE001 - 备用源抛了：这只判不了，原因落盘
        return None, {**rec, "reason": f"exception:{type(exc).__name__}"}
    if not isinstance(q, dict):
        return None, {**rec, "reason": "bad_result"}
    rec.update(session_live=q.get("session_live"), vintage_date=q.get("vintage_date"),
               quote_time=q.get("payload_last_trade_time"))
    if not q.get("available"):
        return None, {**rec, "reason": q.get("reason") or "bad_result"}
    if not intraday_ok(q, as_of):
        return None, {**rec, "reason": "fallback_not_intraday"}
    return q, {**rec, "ok": True}


def _fallback_quotes(tk: str, lots: Dict[str, Dict], as_of: str, mark_quote, cboe_reason: Optional[str],
                     spreads: Sequence[Dict] = ()) -> Tuple[Dict, Dict]:
    """CBOE 链取不到的那只票，向备用源要它持仓合约的报价。→ ({合约符号: 报价}, 落盘的记录)。永不抛。

    只收「这份报价就是 as_of 那一场的」（`vintage_date == as_of`）：备用源没有历史，补跑过去的日期必须拿不到。
    当天已经由备用源盯过的腿不再问（备用源的价会变，同日重跑要幂等）。"""
    legs = [l[k] for l in lots.values() if l["ticker"] == tk for k in ("put", "call") if l.get(k)]
    legs += [g for x in spreads if x["ticker"] == tk for g in x["legs"]]
    done = [g["symbol"] for g in legs if g.get("mark_source") == FALLBACK_SOURCE and g.get("last_mark_date") == as_of]
    need = sorted({g["symbol"] for g in legs} - set(done))
    rec = {"source": FALLBACK_SOURCE, "cboe_reason": cboe_reason, "ok": True, "reason": None,
           "marked": sorted(done), "missed": [], "vintage_date": None, "quote_time": None}
    if not need:
        return {}, {**rec, "asked": False}      # `asked` 只给调用方看（沿用上一轮记录），不落盘
    try:
        q = mark_quote(tk, need)
    except Exception as exc:  # noqa: BLE001 - 备用源抛了：沿用旧 mark，原因落盘
        return {}, {**rec, "ok": False, "reason": f"exception:{type(exc).__name__}", "missed": need}
    if not isinstance(q, dict) or not q.get("available"):
        return {}, {**rec, "ok": False, "reason": (q or {}).get("reason") if isinstance(q, dict) else "bad_result",
                    "missed": need, "vintage_date": (q or {}).get("vintage_date") if isinstance(q, dict) else None}
    rec.update(vintage_date=q.get("vintage_date"), quote_time=q.get("payload_last_trade_time"))
    if str(q.get("vintage_date") or "")[:10] != as_of:
        return {}, {**rec, "ok": False, "reason": "vintage_not_as_of", "missed": need}
    quotes = {s: v for s, v in (q.get("quotes") or {}).items() if s in need and mark_of(v) is not None}
    rec["marked"] = sorted(set(done) | set(quotes))
    rec["missed"] = sorted(set(need) - set(quotes))
    if rec["missed"]:
        rec.update(ok=False, reason="no_two_sided_quote")
    return quotes, rec


def _nav_estimate(cash: float, lots: Dict[str, Dict], chains: Dict, chain_fn, *, mark: bool = False,
                  as_of: Optional[str] = None, mark_quote=None, why_no_chain: Optional[Dict] = None,
                  fallback_log: Optional[Dict] = None, spreads: Sequence[Dict] = ()) -> Dict:
    """净值 = 现金 + 持股市值 − 未到期 put / call 的负债 + 对冲 / 牛市价差的市值（买入为正、卖出为负），都按 mid。

    v0.45.854：`mark=True` 那一遍里，CBOE 整条链因 `FALLBACK_REASONS` 取不到的标的，持仓腿改按备用源（`mark_quote`）
    同一场的报价盯市，腿上记 `mark_source`；备用源也拿不到 ⇒ 与以前一样沿用旧 mark、累计 `stale_days`。
    不往 `chains` 里放任何东西（开仓 / 买回 / 结算读的是它），估额度那一遍（`mark=False`）不问备用源。

    `mark=True`（收尾那一遍）才更新各腿的 last_mark / stale_days；开仓前那一遍只是估个额度，用已记的 mark。
    股价取 CBOE 链的 underlying_price（盘后快照 = 收盘价）；取不到的持股沿用上次价（prices 里没有就按接货价）并不更新。"""
    shares_value = liability = spreads_value = 0.0
    prices: Dict[str, float] = {}
    fb_quotes: Dict[str, Dict] = {}
    views: Dict[str, Tuple[Optional[float], Dict]] = {}

    def view(tk: str) -> Tuple[Optional[float], Dict]:
        """这只票的 (现价, {合约符号: 报价})；CBOE 整条链取不到且允许兜底时顺带问一次备用源。"""
        if tk in views:
            return views[tk]
        ch = chains.get(tk) if tk in chains else (chain_fn(tk) if mark else None)
        spot = _pos((ch or {}).get("underlying_price"))
        if spot is not None:
            prices[tk] = spot
        by_symbol = {c["symbol"]: c for c in (ch or {}).get("contracts", [])} if ch else {}
        if (ch is None and mark and as_of and mark_quote is not None and tk not in fb_quotes
                and (why_no_chain or {}).get(tk) in FALLBACK_REASONS):
            fb_quotes[tk], rec = _fallback_quotes(tk, lots, as_of, mark_quote, (why_no_chain or {}).get(tk), spreads)
            if fallback_log is not None and (rec["marked"] or rec["missed"]):
                fallback_log[tk] = rec
        views[tk] = (spot, by_symbol)
        return views[tk]

    def leg_mark(tk: str, leg: Dict, opened_at: float) -> float:
        m = mark_of(view(tk)[1].get(leg["symbol"]))
        if mark and m is not None:
            leg["last_mark"], leg["last_mark_date"], leg["stale_days"] = m, as_of, 0
            leg.pop("mark_source", None)          # CBOE 盯的不带这个键（存量记录都没有它）
        elif mark and mark_of(fb_quotes.get(tk, {}).get(leg["symbol"])) is not None:
            m = mark_of(fb_quotes[tk][leg["symbol"]])
            leg["last_mark"], leg["last_mark_date"], leg["stale_days"] = m, as_of, 0
            leg["mark_source"] = FALLBACK_SOURCE
        elif mark and as_of and leg.get("last_mark_date"):
            leg["stale_days"] = _dte(leg["last_mark_date"], as_of) or 0
        if m is None:            # 估额度那一遍有当天报价也用（只是不写回 mark）；都没有才用已记的 mark / 开仓价
            m = leg.get("last_mark") if leg.get("last_mark") is not None else opened_at
        return m

    for l in lots.values():
        tk, n = l["ticker"], int(l["contracts"])
        spot = view(tk)[0]
        for key in ("put", "call"):
            if l.get(key):
                liability += leg_mark(tk, l[key], l[key]["premium"]) * CONTRACT * n
        if l.get("shares"):
            px = spot if spot is not None else l["shares"].get("last_price") or l["shares"]["assigned_price"]
            if mark and spot is not None:
                l["shares"]["last_price"] = spot
            shares_value += px * l["shares"]["n"]
    for x in spreads:
        spreads_value += sum(g["qty"] * leg_mark(x["ticker"], g, g["price"]) for g in x["legs"]) * CONTRACT * int(x["contracts"])
    return {"nav": cash + shares_value - liability + spreads_value, "shares_value": shares_value, "liability": liability,
            "spreads_value": spreads_value,
            "prices": prices}


# ═══════════════════════════ 读者侧（只读） ═══════════════════════════

def load_state() -> Dict:
    """只读：meta / 持仓 / 事件 / 净值。目录不存在 ⇒ available False（不说成「账本为空」）。"""
    p = _paths()
    if not p["dir"].is_dir():
        return {"available": False, "state_reason": "no_state_dir"}
    return {"available": True, "meta": ledger_io.load_json(p["meta"], default=None) or {},
            "lots": ledger_io.load_jsonl(p["lots"]), "spreads": ledger_io.load_jsonl(p["spreads"]),
            "events": ledger_io.load_jsonl(p["events"]),
            "equity": ledger_io.load_jsonl(p["equity"])}


def kpis(state: Optional[Dict] = None) -> Dict:
    st = state if state is not None else load_state()
    if not st.get("available"):
        return {"available": False, "state_reason": st.get("state_reason")}
    ev = st["events"]
    by = lambda name: [e for e in ev if e["event"] == name]  # noqa: E731 - 局部取数小函数
    prem = sum(e["premium"] * CONTRACT * e["contracts"] for e in ev if e["event"] in ("put_sold", "call_sold"))
    eq = st["equity"]
    nav = eq[-1]["nav"] if eq else None
    start = (st.get("meta") or {}).get("starting_capital")
    return {"available": True, "n_put_sold": len(by("put_sold")), "n_put_expired": len(by("put_expired")),
            "n_assigned": len(by("put_assigned")), "n_call_sold": len(by("call_sold")),
            "n_called_away": len(by("call_called_away")), "premium_collected_usd": round(prem, 2),
            # 买回 put 花掉的钱：累计权利金是毛收入，不减它就会把已经付出去的那部分也当成赚到的
            "buyback_cost_usd": round(sum((_num(e.get("close_price")) or 0.0) * CONTRACT * int(e.get("contracts") or 1)
                                          for e in by("put_closed_manual") + by("put_closed_auto")), 2),
            "n_put_closed_manual": len(by("put_closed_manual")), "n_put_closed_auto": len(by("put_closed_auto")),
            # v0.45.809：按 bid 成交比按 mid 少收的合计（只数记了 fill 的开仓；之前的与手动开仓没有这项）
            "mid_gap_usd": round(sum((e.get("fill") or {}).get("mid_gap_usd") or 0.0 for e in ev
                                     if e["event"] in ("put_sold", "call_sold")), 2),
            "n_with_mid": sum(1 for e in ev if e["event"] in ("put_sold", "call_sold")
                              and (e.get("fill") or {}).get("mid_gap_usd") is not None),
            "n_put_sold_manual": sum(1 for e in by("put_sold") if e.get("rule_version") == MANUAL_RULE),
            "cycles_closed": len(by("call_called_away")) + len(by("put_expired")) + len(by("put_closed_manual"))
                             + len(by("put_closed_auto")),
            # v7：对冲 / 牛市价差。累计净付 = 开仓付出 − 收到（不含到期收回）；已实现只算结算完的
            "spreads": {kind: {"opened": len(o), "settled": len(d), "net_cost_usd": round(sum(e["net_cost_usd"] for e in o), 2),
                               "realized_usd": round(sum(e["realized_usd"] for e in d), 2)}
                        for kind in SP.KINDS
                        for o, d in [([e for e in by("spread_opened") if e["kind"] == kind],
                                      [e for e in by("spread_settled") if e["kind"] == kind])]},
            "nav": nav, "starting_capital": start,
            "return_pct": round((nav / start - 1) * 100, 3) if (nav is not None and start) else None,
            "last_run_date": (st.get("meta") or {}).get("last_run_date")}


def render_markdown(state: Optional[Dict] = None) -> str:
    st = state if state is not None else load_state()
    if not st.get("available"):
        return f"接货型卖 put 账本：不可得（{st.get('state_reason')}）"
    k = kpis(st)
    L = [f"## 接货型卖 put 账本（只记录，非检验；规则见 experiments/sell_put_wheel_prereg.md）", "",
         f"- 最近运行：{k['last_run_date']} · NAV {k['nav']} · 起始 {k['starting_capital']} · 收益 {k['return_pct']}%",
         f"- 卖 put {k['n_put_sold']} 次 · 作废 {k['n_put_expired']} · 自动买回 {k['n_put_closed_auto']} · 被行权接货 {k['n_assigned']} · 卖 call {k['n_call_sold']} · "
         f"被叫走 {k['n_called_away']} · 累计权利金 ${k['premium_collected_usd']}（买回花掉 ${k['buyback_cost_usd']}）", ""]
    for l in st["lots"]:
        leg = l.get("put") or l.get("call") or {}
        L.append(f"- {l['ticker']}：{l['state']} · {leg.get('symbol', '—')} · 到期 {leg.get('expiry', '—')} · "
                 f"权利金 {leg.get('premium', '—')}")
    for x in st.get("spreads") or []:
        L.append(f"- {x['ticker']}：{SP.STRUCTURE_ZH[x['structure']]} ×{x['contracts']} · 到期 {x['expiry']} · 净付 ${x['net_cost_usd']}")
    run = (st.get("meta") or {}).get("last_run") or {}
    for s in run.get("skipped") or []:
        L.append(f"- 没开 {s['ticker']} {s['leg']}：{SKIP_REASONS.get(s['reason'], s['reason'])}")
    return "\n".join(L)


if __name__ == "__main__":  # pragma: no cover - 命令行：看进度（只读）或手动补跑某天
    import argparse
    ap = argparse.ArgumentParser(description="接货型卖 put 纸面账本")
    ap.add_argument("--run", metavar="YYYY-MM-DD", help="手动跑某一天（写账本）")
    ap.add_argument("--phase", choices=PHASES, default="mark",
                    help="缺省 mark（只结算 + 盯市，与收盘后扫描相同）；盘中开仓由 launchd 每分钟调 sell_put_open.py --tick；手动补跑用 --now")
    args = ap.parse_args()
    if args.run:
        print(run_for_date(args.run, phase=args.phase))
    print(render_markdown())
