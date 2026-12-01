"""标的「价格」页 · 价格档成交分布（volume profile，v0.45.835 第一期）——统计一段时间里每个价位成交了多少股，
标出成交最集中的价位（POC）、覆盖 70% 成交量的价值区（VAH / VAL）、成交密集区（HVN）与稀疏区（LVN）。

数据
----
· Yahoo 1 分钟线，经全仓唯一入口 `yf_daily`（来源 `alphabot_volume_profile`）、限流闸 `yf_gate`；只取常规交易时段，
  不做分红复权（与价格页同一套价）。**不走 Twelve Data**（免费档每分钟 8 次、与每日扫描共用）。
· 2026-11-30 实测（NVDA / BILI）：1 分钟线只能取到约 30 个日历日以内（往回 29 天可、31 天不可），一次请求跨度太长会被拒
  ⇒ 往回最多 `LOOKBACK_CAL_DAYS` 天、按 `CHUNK_CAL_DAYS` 天一段分开取。

坏 K 线（关键，同日实测）
------------------------
Yahoo 的分钟线里个别 K 线的成交量是**当天截至那一刻的累计成交量**，不是这一根的量（NVDA 1 分钟线每天 6–16 根；
11-13 的 15:46 那根 3.24 亿股，当天日线才 3.66 亿）。一根这样的 K 线就能造出假 POC / 假 HVN ⇒ 必须剔除：
· 判据 `flag_cumulative`：这一根的量 ≥ 此前已接受 K 线累计量的 `CUM_RATIO` 倍（且此前至少 `CUM_MIN_PRIOR` 根）⇒ 记缺失。
  真实的一分钟要在开盘几分钟后还顶得上「当天到此刻的全部成交」，几乎不可能；累计值则恰好约等于它（实测比值 1.0–1.05）。
  第二道：开盘后已接受 ≥ `CUM_MIN_PRIOR_EX` 根时，再拿**不含开盘那根**的累计量比一次。11-11 NVDA 实测：开盘那根记了
  6700 万（比 Yahoo 自己后来的累计值里算进去的多出约一半），第一根累计值（10:17，8600 万）对「含开盘」只到 0.72 倍、漏过，
  之后的累计量被它抬高，后面五根全漏；对「不含开盘」它是 1.6 倍。
· **不用**价格页盘中图的「当天中位数 × 20」：它误删 09:30 开盘那根（NVDA 约 3500 万股，中位数 × 20 才约 1200 万），
  对粗粒度又漏判（见 auto-memory `alpha-hive-yf-intraday-volume.md`）。
· **09:30 开盘那根不进分布**（单独报它的量与占比）：它可能是开盘集合竞价，也可能混进了盘前累计——Yahoo 盘前 1 分钟线
  成交量全是 0，没法对账（**待验证**）。它计入第一道判据的「此前累计量」（多数日子实测累计值包含它）、不计入第二道。
· 成交量为 0 / 缺 ⇒ 记缺失、计数（不当 0 量）；它们本来也不往分布里加东西，计数只为让人知道缺了多少。

逐日对账
--------
剔除后的一天合计（含开盘那根）÷ 当天日线成交量（价格页的日线，来源 Twelve Data）落在 [`RECON_LO`, `RECON_HI`] 外 ⇒ 这一天
**不进分布**、写明原因：偏高 = 还藏着没剔掉的坏数据，偏低 = 分钟线缺了一大段。日线里没有这一天（今天还没收盘 / 日线不可得）
⇒ 照用、标「未对账」。两个源口径不同（日线含部分盘外成交），所以区间不是 1 附近的窄带。

分布怎么算
----------
· 价位分档：窗口内的最低 ~ 最高价切成约 `TARGET_BINS` 档，档宽取整到好读的数（`nice_step`）。
· 每根 K 线的量在它的 [最低, 最高] 里**均匀分摊**到覆盖的各档（按重叠长度）；最高 = 最低 ⇒ 全记在那一档。
  这是估算：真正的分布要逐笔成交，Yahoo 不给。1 分钟线的价幅很窄，误差小。
· POC = 量最大的一档（并列取离最新收盘近的）；价值区 = 从 POC 起每次把上下相邻两档里量大的那档并进来，直到 ≥ `VALUE_AREA`。
· HVN / LVN 在 3 档平滑后的曲线上找：HVN = 局部峰且 ≥ 非零档中位数 × `HVN_X`；LVN = **两个相邻 HVN 之间**的最低点且
  ≤ 中位数 × `LVN_X`。区间两端天然稀疏，不算 LVN。三个常数都是主观的，**未经检验**。

**只展示**：不进评分、不写账本、不进任何交易决定；HVN / LVN 有没有预测力（价格到了会不会停）没有检验过。
纯函数（清洗 / 对账 / 分布）与取数（`fetch_range`）分开；取数永不抛、失败带原因码（唯一表 `REASONS`）。
本模块不 import 卖权模块（只有 `alphabot/service.py` 可以）。
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from alphabot import beta_long as BL
from alphabot import price_intraday as PI

SOURCE = "yfinance"
INTERVAL = "1m"
#: 页面可选的窗口（交易日数）
WINDOWS = {"5d": 5, "20d": 20}
DEFAULT_WINDOW = "5d"
#: 1 分钟线往回最多取多少个日历日（实测 29 可、31 不可，留一天余量）
LOOKBACK_CAL_DAYS = 29
#: 一次请求最多跨几个日历日（实测跨 5 天可、跨 8 天被拒）
CHUNK_CAL_DAYS = 6
#: 累计值判据：这一根 ≥ 此前已接受量之和 × 它 ⇒ 判为累计值
CUM_RATIO = 0.85
#: 此前至少接受了这么多根才用累计值判据。⚠️ 别往大调：2026-11-30 实测调到 15，NVDA 20 天里 6 天的第一根累计值出现在
#: 开盘 15 根以内、漏过，被接受后把「此前累计量」翻倍，之后整天连锁漏判（对账比值 5–11 倍，整天作废）。代价是开盘头几分钟
#: 真放量恰好顶得上累计量时会被误删一根（BILI 11-20 09:37：24 万股 vs 此前 23.6 万）——只少一分钟的量，页面照数列出
CUM_MIN_PRIOR = 3
#: 第二道判据（不含开盘那根的累计量）至少要开盘后已接受这么多根才用：30 根后真实的一分钟要顶得上此前半小时的
#: 合计的 85%（约 25 倍平均），几乎不可能
CUM_MIN_PRIOR_EX = 30
#: 开盘那一根（单独报、不进分布）
OPEN_BAR = "09:30"
#: 逐日对账：分钟线合计 ÷ 日线成交量的可接受区间
RECON_LO = 0.6
RECON_HI = 1.15
#: 分档
TARGET_BINS = 60
#: 价值区覆盖的成交量占比
VALUE_AREA = 0.70
#: HVN / LVN 阈值（相对非零档平滑量的中位数）。主观常数，未经检验
HVN_X = 1.5
LVN_X = 0.5
#: 分布至少要这么多根有量的 K 线
MIN_BARS = 100
#: 相邻两天收盘中位数之比超出 [1/它, 它] ⇒ 怀疑拆股或数据错，整个窗口不画（拆股前后的价位不可比）
PRICE_JUMP = 1.4

#: 原因码唯一表（整个分布算不出的原因；页面只翻译它，测试双向核对）
REASONS = {
    "rate_limited": "Yahoo 限流",
    "exception": "取数出错",
    "index_not_supported": "指数票暂不取分钟线",
    "no_bars": "这段时间 Yahoo 没有返回分钟线",
    "too_few_bars": "剔除坏数据后有量的 K 线太少",
    "price_jump": "相邻两天价位跳了一大截（疑似拆股或数据错），拆开前后的价位不可比",
    "not_wired": "没有接取数源",
}
#: 单日不进分布的原因（页面只翻译它）
DAY_REASONS = {
    "recon_high": "分钟线合计比日线多出太多（还藏着没剔掉的坏数据）",
    "recon_low": "分钟线合计比日线少太多（缺了一大段）",
    "no_volume": "这一天没有有量的 K 线",
    "fetch_failed": "这一天没取到",
}
RULES = {"cum_ratio": CUM_RATIO, "cum_min_prior": CUM_MIN_PRIOR, "cum_min_prior_ex": CUM_MIN_PRIOR_EX, "open_bar": OPEN_BAR, "recon_lo": RECON_LO,
         "recon_hi": RECON_HI, "target_bins": TARGET_BINS, "value_area": VALUE_AREA, "hvn_x": HVN_X, "lvn_x": LVN_X,
         "min_bars": MIN_BARS, "price_jump": PRICE_JUMP, "lookback_cal_days": LOOKBACK_CAL_DAYS, "interval": INTERVAL}


def _vol(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


# ───────────────────────────── 清洗
def flag_cumulative(rows: Sequence[Mapping]) -> Tuple[List[dict], dict]:
    """一天的 1 分钟线（按时刻升序）→ `(新行, 计数)`。纯函数，不改传入的行。
    判为累计值的那根 `volume` 记 None、原值留在 `volume_raw`、`flag="cumulative"`；量为 0 / 缺的记 `flag="no_volume"`。
    计数：`{bars, cumulative, no_volume, open_volume}`（`open_volume` = 09:30 那根的量，没有 / 被判坏 ⇒ None）。"""
    out, cum, prior, n_cum, n_none, open_vol = [], 0.0, 0, 0, 0, None
    cum_ex, prior_ex = 0.0, 0                     # 不含开盘那根
    for r in rows:
        row = dict(r)
        v = _vol(row.get("volume"))
        is_open = row.get("t") == OPEN_BAR
        if v is None or v == 0:
            row["volume"], row["flag"] = None, "no_volume"
            n_none += 1
        elif ((prior >= CUM_MIN_PRIOR and v >= CUM_RATIO * cum)
              or (not is_open and prior_ex >= CUM_MIN_PRIOR_EX and v >= CUM_RATIO * cum_ex)):
            row["volume_raw"], row["volume"], row["flag"] = v, None, "cumulative"
            n_cum += 1
        else:
            row["volume"] = v
            cum += v
            prior += 1
            if is_open:
                open_vol = v
            else:
                cum_ex += v
                prior_ex += 1
        out.append(row)
    return out, {"bars": len(out), "cumulative": n_cum, "no_volume": n_none, "open_volume": open_vol}


def day_total(rows: Iterable[Mapping]) -> float:
    """已清洗的一天的成交量合计（含开盘那根）。"""
    return sum(r["volume"] for r in rows if isinstance(r.get("volume"), (int, float)))


def reconcile(total: float, daily_volume) -> Tuple[Optional[float], Optional[str]]:
    """`(比值, 不进分布的原因)`。日线没有这一天 / 日线量缺 ⇒ `(None, None)`（未对账，照用）。"""
    dv = _vol(daily_volume)
    if not dv:
        return None, None
    ratio = total / dv
    if ratio > RECON_HI:
        return ratio, "recon_high"
    if ratio < RECON_LO:
        return ratio, "recon_low"
    return ratio, None


# ───────────────────────────── 分布
def nice_step(span: float, target: int = TARGET_BINS) -> float:
    """把 `span / target` 向上取到 {1, 2, 2.5, 5} × 10^k（最小 0.01）。"""
    raw = span / max(1, target)
    if not (raw > 0 and math.isfinite(raw)):
        return 0.01
    p = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if m * p >= raw * (1 - 1e-9):
            return max(0.01, round(m * p, 10))
    return max(0.01, 10 * p)


def allocate(bars: Iterable[Mapping], step: float) -> Tuple[float, List[float]]:
    """`(第一档下沿, 各档成交量)`。每根的量在 [low, high] 里按重叠长度均匀分摊；high == low ⇒ 全记在那一档。纯函数。"""
    bars = [b for b in bars if isinstance(b.get("volume"), (int, float)) and b["volume"] > 0]
    if not bars:
        return 0.0, []
    lo = min(b["low"] for b in bars)
    hi = max(b["high"] for b in bars)
    base = math.floor(lo / step + 1e-9) * step
    n = max(1, int(math.floor((hi - base) / step + 1e-9)) + 1)
    vols = [0.0] * n

    def idx(p: float) -> int:
        return min(n - 1, max(0, int(math.floor((p - base) / step + 1e-9))))
    for b in bars:
        v, l, h = float(b["volume"]), float(b["low"]), float(b["high"])
        if h <= l:
            vols[idx(l)] += v
            continue
        for i in range(idx(l), idx(h) + 1):
            a, z = base + i * step, base + (i + 1) * step
            ov = min(h, z) - max(l, a)
            if ov > 0:
                vols[i] += v * ov / (h - l)
    return base, vols


def value_area(vols: Sequence[float], poc: int, share: float = VALUE_AREA) -> Tuple[int, int]:
    """`(下沿档, 上沿档)`：从 POC 起每次并入上下相邻两档里量大的那档（并列先并上面），直到覆盖 ≥ `share`。"""
    total = sum(vols)
    lo = hi = poc
    acc = vols[poc]
    while total > 0 and acc / total < share and (lo > 0 or hi < len(vols) - 1):
        up = vols[hi + 1] if hi < len(vols) - 1 else -1.0
        dn = vols[lo - 1] if lo > 0 else -1.0
        if up >= dn:
            hi += 1
            acc += vols[hi]
        else:
            lo -= 1
            acc += vols[lo]
    return lo, hi


def smooth(vols: Sequence[float]) -> List[float]:
    """3 档居中平均（两端只平均有的那几档）。"""
    n = len(vols)
    return [sum(vols[max(0, i - 1):min(n, i + 2)]) / (min(n, i + 2) - max(0, i - 1)) for i in range(n)]


def _median(xs: Sequence[float]) -> float:
    s = sorted(xs)
    if not s:
        return 0.0
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def nodes(vols: Sequence[float], poc: int) -> Tuple[List[int], List[int], float]:
    """`(HVN 档号, LVN 档号, 平滑后非零档中位数)`。HVN = 平滑曲线的局部峰（左严格高、右不低）且 ≥ 中位数 × HVN_X；
    POC 与紧挨它的两档不另算 HVN（同一个峰，平滑后峰顶可能偏一档）。LVN = 相邻两个峰（HVN 或 POC）之间（不含两端）
    平滑量最低的那档，且 ≤ 中位数 × LVN_X、低于两侧的峰。"""
    s = smooth(vols)
    med = _median([x for x in s if x > 0])
    n = len(s)
    if n < 3 or med <= 0:
        return [], [], med
    hv = [i for i in range(n)
          if (i == 0 or s[i] > s[i - 1]) and (i == n - 1 or s[i] >= s[i + 1]) and s[i] >= HVN_X * med
          and abs(i - poc) > 1]
    peaks = sorted(set(hv) | {poc})
    lv = []
    for a, b in zip(peaks, peaks[1:]):
        if b - a < 2:
            continue
        j = min(range(a + 1, b), key=lambda k: s[k])
        if s[j] <= LVN_X * med and s[j] < s[a] and s[j] < s[b]:
            lv.append(j)
    return hv, lv, med


def _near(levels: Sequence[float], price: Optional[float]) -> dict:
    if price is None:
        return {"above": None, "below": None}
    up = [x for x in levels if x > price]
    dn = [x for x in levels if x <= price]
    return {"above": min(up) if up else None, "below": max(dn) if dn else None}


def build(days: Sequence[Mapping], *, last_price: Optional[float] = None) -> dict:
    """`days` = `[{date, rows}]`（rows 已清洗、只含进分布的那几天）→ 分布。纯函数。
    算不出 ⇒ `{available: False, reason}`（`REASONS` 里的码）。"""
    bars = [r for d in days for r in d.get("rows") or []
            if r.get("t") != OPEN_BAR and isinstance(r.get("volume"), (int, float)) and r["volume"] > 0
            and isinstance(r.get("low"), (int, float)) and isinstance(r.get("high"), (int, float))]
    if not bars:
        return {"available": False, "reason": "no_bars"}
    if len(bars) < MIN_BARS:
        return {"available": False, "reason": "too_few_bars", "n_bars": len(bars)}
    lo = min(b["low"] for b in bars)
    hi = max(b["high"] for b in bars)
    step = nice_step(hi - lo)
    base, vols = allocate(bars, step)
    total = sum(vols)
    ref = last_price if isinstance(last_price, (int, float)) else None
    mid = [round(base + (i + 0.5) * step, 6) for i in range(len(vols))]
    top = max(vols)
    poc = min((i for i, v in enumerate(vols) if v == top), key=lambda i: abs(mid[i] - ref) if ref is not None else 0)
    va_lo, va_hi = value_area(vols, poc)
    hv, lv, med = nodes(vols, poc)
    kind = {i: "hvn" for i in hv}
    kind.update({i: "lvn" for i in lv})
    kind[poc] = "poc"
    out_bins = [{"lo": round(base + i * step, 6), "hi": round(base + (i + 1) * step, 6), "mid": mid[i],
                 "volume": round(v), "share": round(v / total, 5) if total else 0.0,
                 "in_va": va_lo <= i <= va_hi, "kind": kind.get(i)} for i, v in enumerate(vols)]
    hvn_px, lvn_px = [mid[i] for i in hv], [mid[i] for i in lv]
    vah, val = round(base + (va_hi + 1) * step, 6), round(base + va_lo * step, 6)
    where = None
    if ref is not None:
        where = "above_va" if ref > vah else "below_va" if ref < val else "in_va"
    return {"available": True, "step": step, "bins": out_bins, "total_volume": round(total), "n_bars": len(bars),
            "poc": mid[poc], "vah": vah, "val": val, "hvn": hvn_px, "lvn": lvn_px, "smooth_median": round(med),
            "last_price": ref, "where": where, "nearest_hvn": _near(hvn_px, ref), "nearest_lvn": _near(lvn_px, ref)}


def price_jump(days: Sequence[Mapping]) -> Optional[Tuple[str, str]]:
    """相邻两天（按日期）收盘中位数之比超出 [1/PRICE_JUMP, PRICE_JUMP] ⇒ `(前一天, 后一天)`，否则 None。"""
    meds = []
    for d in sorted(days, key=lambda x: x["date"]):
        cl = [r["close"] for r in d.get("rows") or [] if isinstance(r.get("close"), (int, float)) and r["close"] > 0]
        if cl:
            meds.append((d["date"], _median(cl)))
    for (d0, m0), (d1, m1) in zip(meds, meds[1:]):
        if not (1 / PRICE_JUMP <= m1 / m0 <= PRICE_JUMP):
            return d0, d1
    return None


def assemble(raw_days: Mapping[str, Sequence[Mapping]], wanted: Sequence[str], daily_volume: Mapping[str, float],
             *, failed: Iterable[str] = ()) -> dict:
    """把取到的各天（`日期 → 原始分钟线`）清洗、对账、算分布。纯函数。
    `wanted` = 窗口里该有的交易日（升序）；`failed` = 没取到的那几天；`daily_volume` = 日线 `日期 → 成交量`。
    返回分布（见 `build`）外加逐日明细 `days: [{date, used, reason, ratio, bars, cumulative, no_volume, open_volume, total}]`。"""
    failed = set(failed)
    per_day, used = [], []
    for d in wanted:
        if d in failed or d not in raw_days:
            per_day.append({"date": d, "used": False, "reason": "fetch_failed"})
            continue
        rows, cnt = flag_cumulative(raw_days[d])
        total = day_total(rows)
        if total <= 0:
            per_day.append({"date": d, "used": False, "reason": "no_volume", **cnt, "total": 0})
            continue
        ratio, why = reconcile(total, daily_volume.get(d))
        info = {"date": d, **cnt, "total": round(total), "ratio": None if ratio is None else round(ratio, 3)}
        if why:
            per_day.append({**info, "used": False, "reason": why})
            continue
        per_day.append({**info, "used": True, "reason": None, "reconciled": ratio is not None})
        used.append({"date": d, "rows": rows})
    jump = price_jump(used)
    last = None
    if used:
        tail = [r for r in used[-1]["rows"] if isinstance(r.get("close"), (int, float))]
        last = tail[-1]["close"] if tail else None
    if jump:
        prof = {"available": False, "reason": "price_jump", "jump": list(jump)}
    else:
        prof = build(used, last_price=last)
    opens = [x.get("open_volume") for x in per_day if x.get("used") and x.get("open_volume")]
    totals = [x["total"] for x in per_day if x.get("used")]
    return {**prof, "days": per_day, "n_days_used": len(used), "n_days_wanted": len(wanted),
            "open_volume_excluded": round(sum(opens)) if opens else 0,
            "open_share": round(sum(opens) / sum(totals), 4) if opens and sum(totals) else None}


# ───────────────────────────── 窗口与取数
def window_days(trading_days_desc: Iterable[str], n: int, today: str) -> Tuple[List[str], bool]:
    """从往回排的交易日里取最近 `n` 个、且不早于 `today − LOOKBACK_CAL_DAYS` 的 → `(升序日期, 是否因回溯上限被截短)`。"""
    floor = (date.fromisoformat(today) - timedelta(days=LOOKBACK_CAL_DAYS)).isoformat()
    out, cut = [], False
    for d in trading_days_desc:
        if len(out) >= n:
            break
        if d < floor:
            cut = True
            break
        out.append(d)
    # 候选日本身只往回列到回溯上限（`service._vprofile_trading_days`），所以「不够 n 个」也是被回溯上限截的
    # （2026-11-30 开盘前：往回 29 天只有 19 个交易日，20 日窗口实为 19 天，页面要说出来）
    return sorted(out), cut or len(out) < n


def chunks(days: Sequence[str], span: int = CHUNK_CAL_DAYS) -> List[Tuple[str, str]]:
    """把要取的日子（升序）合成若干 `[start, end)` 段，每段跨度 ≤ `span` 个日历日。"""
    out: List[Tuple[str, str]] = []
    start = prev = None
    for d in days:
        if start is None:
            start = prev = d
            continue
        if (date.fromisoformat(d) - date.fromisoformat(start)).days >= span:
            out.append((start, (date.fromisoformat(prev) + timedelta(days=1)).isoformat()))
            start = d
        prev = d
    if start is not None:
        out.append((start, (date.fromisoformat(prev) + timedelta(days=1)).isoformat()))
    return out


def _fetch(yf_module, ticker: str, start: str, end: str, ensure: Callable[[], None]):
    import yf_daily
    ensure()
    # source 必须是字面量（守卫按字面量核对注册表）；非日线不做「最近一场缺没缺」的判断
    hist, _ = yf_daily.history(yf_module.Ticker(ticker), source="alphabot_volume_profile", interval="1m",
                               auto_adjust=False, prepost=False, start=start, end=end)
    return hist


def fetch_range(ticker: str, start: str, end: str, *, yf_module=None) -> Tuple[Dict[str, List[dict]], dict]:
    """`[start, end)` 的 1 分钟线 → `({日期: 分钟线}, {reason, retry_after_sec?})`。`reason` 为 None = 请求成功
    （某天没有数据 ⇒ 那天不在字典里）。永不抛。`yf_module` 只给测试注入（注入时不装限流闸）。"""
    t = str(ticker or "")
    if t.startswith("_"):
        return {}, {"reason": "index_not_supported"}
    ensure: Callable[[], None] = lambda: None  # noqa: E731
    try:
        if yf_module is None:
            import yfinance as yf_module  # noqa: PLC0415
            try:
                from yf_gate import ensure  # noqa: PLC0415
            except Exception:  # noqa: BLE001 - 闸门不可得不阻断（与 price_intraday 同）
                pass
        hist = _fetch(yf_module, t, start, end, ensure)
    except Exception as exc:  # noqa: BLE001 - 取不到只是这张图没有，页面照实写
        if BL._rate_limited(exc):
            return {}, {"reason": "rate_limited", "retry_after_sec": BL._retry_after()}
        # yfinance 对「这一段没有数据」（如全是休市日）也抛 YFPricesMissingError ⇒ 当成这段没有，不算出错
        if type(exc).__name__ == "YFPricesMissingError":
            return {}, {"reason": None, "empty": True}
        return {}, {"reason": "exception", "detail": type(exc).__name__}
    out: Dict[str, List[dict]] = {}
    idx = getattr(hist, "index", None)
    days = sorted({str(ts)[:10] for ts in idx}) if idx is not None else []
    for d in days:
        rows = PI.rows_from_history(hist, d)
        if rows:
            out[d] = rows
    return out, {"reason": None}
