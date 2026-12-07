"""
Alpha Hive · PaperPortfolio v0.19.0
$50,000 股票现货模拟组合，用于透明展示蜂群方向信号的真实组合级别表现。

设计原则：
- 口径与 backtester.py 一致：股票现货 (bull→买入, bear→融券卖空)
- 不含期权模拟（避免 IV crush 还原误差）
- Defined Risk：-5% SL / +10% TP / T+10 强平
- 成本复用 trading_costs.py
- 审计日志 append-only：closed_trades.jsonl
- Bootstrap：从 report_snapshots 回放历史信号重建 equity curve
"""
from __future__ import annotations

import contextlib
import copy
import json
import math
import re

import ledger_io
from hive_logger import pdt_today  # v0.28.0: 美股交易日工具

# v0.45.50：本模块此前无 logger —— 所有降级（OHLC 取数失败、SPY 基准缺失）
# 都是静默的，连 debug 都没有。
try:
    from hive_logger import get_logger as _get_logger
    _log = _get_logger("paper_portfolio")
except Exception:  # pragma: no cover - 独立运行时退化到标准库
    import logging as _logging
    _log = _logging.getLogger("alpha_hive.paper_portfolio")
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# 项目内依赖
try:
    from trading_costs import apply_costs, sharpe_ratio
except Exception:
    def apply_costs(gross, direction, ticker, holding_days, override_slippage_bps=None):
        return {"net_return_pct": gross - 0.12, "cost_pct": 0.12,
                "breakdown": {"slippage_pct": 0.06, "commission_pct": 0.02, "borrow_pct": 0.04}}
    def sharpe_ratio(rets, periods_per_year=36):  # 修复 #8：252/7=36
        if not rets:
            return 0.0
        m = sum(rets) / len(rets)
        v = sum((r - m) ** 2 for r in rets) / max(1, len(rets) - 1)
        return (m / math.sqrt(v)) * math.sqrt(periods_per_year) if v > 0 else 0.0

# ══════════════════════════════════════════════════════════════════════════════
# 配置
# ══════════════════════════════════════════════════════════════════════════════

# v0.45.160：`BASE_DIR` 现在是**覆盖钩子**，默认 `None` ⇒ 运行时解析 `PATHS.home`。
# 原本是 `Path(__file__).parent`——**压根不读任何环境变量**。
# ⚠️ 下面的 `SNAPSHOT_DIR` / `STATE_DIR` 仍是模块级常量（求值于 import 期）：
#   `STATE_DIR` 由 `conftest::_isolate_paper_portfolio_state` 在测试侧重绑，
#   本版只把根锚点解冻；把这两个也改懒会牵动全模块几十个使用点，留待后续。
BASE_DIR = None


def _base_dir() -> Path:
    """本模块根锚点。**调用时求值。**"""
    if BASE_DIR is not None:
        return Path(BASE_DIR)
    from hive_logger import PATHS
    return Path(PATHS.home)


def _pheromone_db_path() -> Path:
    """`pheromone.db` 的路径，**调用时求值**（v0.45.150）。

    这里刻意不写成 `BASE_DIR / "pheromone.db"`。`BASE_DIR` 是
    `Path(__file__).parent`，压根不看 `ALPHA_HIVE_DB_PATH` / `ALPHA_HIVE_HOME`，
    所以 `tests/conftest.py::_isolate_env` 对它无效——比「模块级常量冻在 import
    期」更彻底：连懒求值都救不了它。

    实测（v0.45.150）：`_record_barrier_outcome` 因此在跑测试时以读写模式打开
    **生产** `pheromone.db`（37 MB），`CREATE TABLE IF NOT EXISTS
    barrier_outcomes` 并 INSERT。`_isolate_paper_portfolio_state` 接不住它——
    那个 fixture 只重绑了 `STATE_DIR` 与四个状态文件，没管本模块的 DB 路径。
    """
    from hive_logger import PATHS
    return Path(PATHS.db)


SNAPSHOT_DIR = _base_dir() / "report_snapshots"
STATE_DIR = _base_dir() / "paper_portfolio_state"
# v0.45.394：不再在 import 期 `mkdir`。目录在写入时由 `ledger_io`（`_save_meta` / `_append_jsonl` 等）创建。
# 原先这一行在 pytest 收集期（早于任何 env 隔离）就把空目录建进仓库根；阶段 6 之前它被 git 跟踪、
# 本来就存在，所以一直没人看见；解除跟踪后干净检出里它第一次现形（根总闸 teardown 报 added）。

POSITIONS_FILE = STATE_DIR / "positions.jsonl"      # 当前持仓
CLOSED_FILE = STATE_DIR / "closed_trades.jsonl"     # 平仓记录（append-only）
EQUITY_FILE = STATE_DIR / "equity_curve.jsonl"      # 每日净值快照
META_FILE = STATE_DIR / "meta.json"                 # 组合元数据（启动日、现金等）

CONFIG = {
    "starting_capital": 50_000.0,
    "bootstrap_date": "2026-03-09",  # snapshot 最早可用日期（用户请求 01-02 但数据从 03-09 起）
    "max_positions": 15,
    # ── v0.39.0 资金利用率参数（用户拍板上线，2026-07-07）────────────────────
    # 依据 experiments/portfolio_capacity_report.md 36 组合全历史回放：
    # 拐点 = bull≥6.5/仓位×2/在场80%/TP15%（+6.24% vs 同口径基线 +1.99%，
    # MaxDD -1.90%，Calmar 10.75，通过前后半段稳健性检查）。
    # TP 10→15% 是最大红利（止盈太早砍赢单尾部 = "胜率高收益低"直接病因）；
    # ×3 仓位 Calmar 回落、门槛 6.0 风险调整后不划算，均不采用。
    # 样本 3.4 个月偏多头行情——上线后跑 4 周复盘（8 月初，与 bear-hypothesis 复盘同期）。
    "max_deployed_pct": 80.0,   # 30→80：上限用于不卡好信号（回放实测平均在场仅 ~26%）
    "size_pct_by_tier": {       # 基础仓位占 NAV %（×2）—— sizing_mode="tier" 时生效
        "high": 5.0,            # ⭐⭐⭐ 高置信（2.5→5.0）
        "mid": 3.0,             # ⭐⭐ 中置信（1.5→3.0）
        "low": 0.0,             # ⚠️ 低置信跳过
    },
    # ── v0.45.100 波动率目标仓位（替代 v0.39.0 的固定分档）────────────────────
    # 固定分档让 σ=15% 的 KO 和 σ=90% 的 MSTR 拿同样 5% NAV，单仓对组合的
    # 波动贡献差 6 倍——组合风险实际由几只高波动票决定。改为按标的自身
    # 20 日年化波动（pheromone.db signal_archive 的 price.volatility_20d，
    # 年化 %，与 data_pipeline 口径一致）反比定仓：size_pct = target / σ。
    # 用的是波动**水平**（横截面高度持久，IC +0.71），不是波动变化的预测。
    # `sizing_mode: "tier"` 逐字节还原旧算法，供 run_replay 对照历史。
    # 波动率缺失/非有限/≤0 时**显式**回落到分档算法，并把 tier_fallback 写进
    # 仓位记录的 sizing 字段与 rationale——静默换成默认数字是本项目的老病。
    "sizing_mode": "vol_target",          # "vol_target" | "tier"
    "vol_target": {
        "target_position_vol_pct": 1.75,  # 每仓对 NAV 的年化波动贡献目标（%）。校准：σ=35% 的中位标的 → 5% NAV，与旧 high 档持平
        # ⚠️ 这两个钳的是**置信乘数之前**的 target/σ 百分比，不是最终 NAV 占比。
        # 钳位在前、conf_multiplier 在后（顺序由 test_clamp_applies_before_conf_multiplier
        # 钉死，是有意的：先把 σ 极端值拉回可交易区间，再按置信缩放）。
        # 实测最终 NAV 占比：high(×1.0) 落 1.5–8.0%，mid(×0.6) 落 0.90–4.8%
        # （σ=200% 的票 mid 档只有 0.90% NAV）。别把下面两个数当 NAV 边界读。
        "size_pct_min": 1.5,              # 钳位下限（%，乘 conf 之前）：σ 极高的票也不至于小到没意义
        "size_pct_max": 8.0,              # 钳位上限（%，乘 conf 之前）：σ 极低的票不能无限放大
        "conf_multiplier": {"high": 1.0, "mid": 0.6, "low": 0.0},   # 保留置信分层的相对比例（旧 5:3）
        "vol_source_max_age_days": 5,     # 用 as_of 当日或最近 5 天内的 volatility_20d
    },
    # ── v0.45.852 单笔规模的按日期生效缩放（用户 2026-12-03 定）────────────────
    # 开仓日 >= `from` 的新仓，最终仓位再乘 `mult`（多条时取 `from` <= 开仓日里最晚的一条；
    # 没有命中 ⇒ 1.0、sizing 不留痕）。×0.5 与「target / min / max 三个数同时减半」逐分相同
    # （钳位是线性的），但**按日期生效**：回放旧日期仍是当时的规模。
    # 为什么不直接改上面三个数：`experiments/fg_exposure_gate_forward_test.py`（预注册，
    # 前瞻窗口 2026-09-16 起）的自证要求「现行 CONFIG 重放 = 生产当时记下的每笔仓位金额」，
    # 直接改数会让窗口内已发生的每一笔都对不上 ⇒ 检验恒「无法判定」。
    # 依据：9-04~12-02 的沙盒回放里，规模减半时交易集合不变（109 笔、胜率相同），收益 / 成本 /
    # 回撤恰好减半——信号的方向优势尚未检出，这一步只降损耗，**不宣称提升收益**。
    # 不分 sizing_mode（tier 回放的是历史日期，生效日之前不受影响）。恢复 = 把这张表清空，
    # 或再加一条 `{"from": 日期, "mult": 1.0}`（**别删已生效的旧条目**，删了旧日期的重放就变了）。
    # 入口校验 `_validate_size_scale_schedule`：写坏了当天就炸，不等到有候选要开仓。
    "size_scale_schedule": [
        {"from": "2026-12-04", "mult": 0.5},
    ],
    # ⚠️ v0.45.12 (2026-08-25) 中性化 —— 与 TICKER_ACCURACY_FEEDBACK 同一前提被否。
    # 本表假设标的历史胜率可外推，但走查检验（experiments/ticker_winrate_persistence.py）
    # 显示 trailing 胜率对前向胜率无预测力、点估计方向相反。
    # 现实中它也几乎从未生效：closed_trades 仅 38 笔、单标的最多 7 笔，
    # min_samples_for_win_rate=5 使其历史上只有 3 次达标——属于"装着但没响的枪"，
    # 留着会在样本变多后按一个已被证伪的规则开始改仓位，故先中性化。
    # 原值 strong 1.2 / weak 0.5，恢复即回滚。
    "win_rate_multiplier": {    # 按 ticker 历史胜率修正
        "strong": 1.0,          # ≥ 60% + 样本 ≥ 10（原 1.2）
        "normal": 1.0,
        "weak": 1.0,            # < 45%（原 0.5）
    },
    "sl_pct": 7.0,              # 止损 7%（v0.19.1 参数优化：5%→7% 胜率 33%→50% Sharpe 1.27→2.73）
    "tp_pct": 15.0,             # 止盈 15%（v0.39.0：10→15，回放最大红利项）
    "time_stop_days": 10,       # T+10 强平
    "entry_conf_min": "mid",    # 最低置信 mid
    "entry_score_bull": 6.5,
    # v0.45.108：原为 3.5。
    # （v0.45.109 更正归因：这里原写「以设计上的中性点 5 为中心、两侧各留 1.5」，
    #   但 5 并不是独立的设计中性点——它就是当时的两闸中点 (6.5+3.5)/2。
    #   因果方向反了：不是「因为中性点是 5 所以闸门定在 3.5」，而是
    #   「6.5/3.5 这对闸门决定了排序中心是 5」。详见下方 candidate_sort_center。）
    # 但 final_score 的实际分布右移且下尾被压短——生产 predictions 1127 条里
    # 中位 5.52、81.5% 在 5 分以上、下尾最低只到 3.19，于是 `<= 3.5` 六个月
    # 只够到过 1 次（2026-03-13 TSLA，组合成立第 3 天），四月起每月 0 次。
    # 结果：纸面组合 60 笔（45 已平 + 15 在手）全是多头、零空单。
    # 这是「闸门恒假」，与 v0.45.71 记的「守卫恒真」是同一枚硬币的两面：
    # 代码路径没毛病、测试全绿，条件在真实数据上永远取不到。
    #
    # 现按**同向命中率**对齐，而不是在分数上几何对称：几何对称的 4.12
    # 只放行 191 条 bearish 里的 4 条（2.1%），等于没改；4.85 放行 25.1%，
    # 对上 bullish 侧 6.5 的 25.7%。
    # 依据窗口 2026-06-01~09-03（中位稳定在 5.25~5.37 的同一世代；四、五月
    # 中位 6.19/5.79 属另一世代，未混入）。逐月第 25.7 百分位 4.73/4.77/4.92/4.75，
    # 极差 0.19——不是拿单月凑出来的。
    #
    # ⚠️ 改这个值造成口径世代边界：之后的净值不能直接和之前比，
    #    要对比须 run_replay({"entry_score_bear": 3.5}) 重放旧口径。
    # ⚠️ 排序中心必须跟着这个值走——v0.45.109 已改为导出，见下方
    #    candidate_sort_center。改这里之前先读那段注释。
    "entry_score_bear": 4.85,

    # ── F&G 组合层敞口控制门（v0.45.262，实验中，默认关闭）─────────────────────
    # 背景：`BuzzBeeWhisper` 情绪合成里把 F&G 当逐标的信号用（当天全池同一个常数
    # 加进连续分数，再过类别阈值）已实测证据不支持——顺周期（生产现状）明显是
    # "顺周期/去掉/逆周期"三种处理里最差的，但去掉与逆周期几乎没有差距、且全部
    # 差距远未过检验（15 周，本仓功效标准要 ~25 周）；更根本的问题是"当天全池
    # 同一常数加进逐标的连续分数不改变排序，唯一效应是往类别阈值里注入噪音"，
    # 与顺/逆周期无关。CNN 官方把 F&G 设计成大盘/组合择时工具，不是选股信号——
    # 用错了层次。完整推导见 auto-memory alpha-hive-fear-greed-dead-wire.md。
    #
    # 这里改成组合层的仓位敞口控制：极度贪婪日新开多头减仓（别追涨）、极度恐惧日
    # 新开空头减仓（别追跌）——只收紧顺势方向，不给逆势方向加仓（加仓是凭空多引入
    # 一个未经验证的正向假设，未经验证前不做）。
    #
    # ⚠️ `enabled` 在预注册前瞻检验（`experiments/fg_exposure_gate_forward_test.py`）
    # 给出 confirmed 结论、且用户决定采纳之前，必须保持 False。落地当次的验证方式
    # 是全历史 `run_replay({})` 逐字节比对（见 tests/test_paper_portfolio_fg_exposure_gate.py），
    # 不是靠"有 if 挡着"假设零行为差异。
    "fg_exposure_gate": {
        "enabled": False,
        "extreme_fear": 25,    # 同 fear_greed.py 的分类阈值，不另定义第二套数字
        "extreme_greed": 75,
        "long_size_mult": 0.5,   # 极度贪婪日，新开多头仓位打这个折扣
        "short_size_mult": 0.5,  # 极度恐惧日，新开空头仓位打这个折扣
    },

    # ── 候选排序中心（v0.45.109）────────────────────────────────────────────
    # None = 从两闸中点导出 (entry_score_bull + entry_score_bear) / 2。
    # 给数字 = 强制该中心（仅供 run_replay 做 A/B 重放旧口径；生产别写死）。
    #
    # 为什么必须导出而不是写死：排序键是 `abs(score - center)` 降序，两侧候选
    # 集合的边界就是两个闸门，所以「离中心多远」在 center=两闸中点时**恒等于**
    # 「超出自己那侧闸门多少」（已验证：2 万组随机配对零反例）。中心一旦偏离
    # 两闸中点，偏向的那一侧就获得一段与信号强度无关的排序补贴。
    #
    # 历史：此处原本硬编码 5，而 (6.5 + 3.5) / 2 = 5.0 —— 那个 5 从来不是
    # 「名义中性点」，它就是当时的两闸中点。v0.45.108 把 entry_score_bear
    # 3.5→4.85，两闸中点随之移到 5.675，硬编码的 5 却留在原地，成了一个
    # **输入变了却没跟着变的导出常数**（与 v0.45.71「守卫恒真」/ v0.45.108
    # 「闸门恒假」同族：代码没毛病、测试全绿，语义已经悄悄错位）。
    # 后果实测：C=5.0 下 bull 距心域 [1.50, 3.74]、bear 距心域 [0.16, 1.22]
    # **完全不重叠**——不是「多头天然优先」，是每一个多头候选都压过每一个
    # 空头候选（P(多头在前)=100.0%）。旧配置下这不成立也测不出来：
    # entry_score_bear=3.5 在全部 92 个快照日里放行的空头候选是 **0 条**，
    # 两方向从未同场竞争过，所以这个中心从未被真实检验。
    #
    # ⚠️ 不要改成 final_score 的实测中位。中位与两个闸门的位置无关，
    #    修不动这个偏置：06-01 世代中位 5.35 只把 P(多头在前) 从 100.0%
    #    降到 95.9%（等于没改），全期中位 5.60 也才到 77.9%；
    #    两闸中点 5.675 → 61.4%。同 v0.45.108「几何对称的 4.12 只放行 2.1%」
    #    的教训：要对齐的是**你真正在意的那个量**，不是看起来对称的那个数。
    "candidate_sort_center": None,

    "min_samples_for_win_rate": 5,  # 低于 5 样本不用胜率过滤

    # ── 两层模式（v0.19.1）──────────────────────────────────────────────────
    # bootstrap_date ～ live_start_date：回放所有 ticker（建立历史基准 + 胜率统计）
    # live_start_date 之后：只开 ticker_whitelist 里的新仓（跟实际报告对齐）
    # ticker_whitelist 留空 [] = 继续全标的
    "live_start_date": "2026-04-16",   # 今天之后进入实时追踪模式
    # P0-3 (v0.38.0): 原 ["NVDA"] 是深度报告时代的遗留——组合当时挂在
    # generate_deep_v2、只有 NVDA 跑深度报告。现已挂进日报主流程
    # （全 10 标的每日扫描），白名单放开，否则组合永远只有 NVDA 一仓。
    "ticker_whitelist": [],             # 空 = 全标的可入场
}


# ══════════════════════════════════════════════════════════════════════════════
# 数据结构
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class Position:
    ticker: str
    direction: str          # "bullish" / "bearish"
    entry_date: str
    entry_price: float
    sl_price: float
    tp_price: float
    shares: float           # 允许小数股（按 $ 计算的模拟）
    size_usd: float         # 初始建仓市值
    time_stop_date: str     # T+10 强平日
    confidence: str         # high/mid/low
    score: float            # 蜂群评分
    rationale: str          # 入场依据简述
    # v0.45.100：仓位算法留痕（"tier" / "vol_target(σ=35.0%→5.0%)" /
    # "tier_fallback(no_vol)"）。必须带默认值且排最后——旧 positions.jsonl
    # 没有这个字段，Position(**p) 才能继续加载。
    sizing: str = ""
    # v0.45.416：已换到复权口径的拆股（`_apply_split` 写）：[{"ex_date", "ratio", "applied_as_of"}]。
    # 同一除权日只换一次（`_reconcile_split_basis` 按 ex_date 排除已换过的）。空表时 `to_dict` 不写这个键——
    # 没有拆股的仓位落盘逐字节同改动前（旧行没有它，`Position(**p)` 照常加载）。
    split_adjustments: List[Dict] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return _drop_empty_split_adjustments(asdict(self))


@dataclass
class ClosedTrade:
    ticker: str
    direction: str
    entry_date: str
    entry_price: float
    exit_date: str
    exit_price: float
    holding_days: int
    shares: float
    gross_return_pct: float
    net_return_pct: float
    cost_pct: float
    pnl_usd: float
    exit_reason: str        # "TP" / "SL" / "TIME"
    confidence: str
    score: float
    # v0.45.416：持仓期间换过的拆股（照抄 Position.split_adjustments）。非空 ⇒ 本行的 entry_price / shares /
    # exit_price 都是复权后的口径（entry_price × ratio 才是当时成交的价格）。空表不落盘，理由同 Position。
    split_adjustments: List[Dict] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return _drop_empty_split_adjustments(asdict(self))


def _drop_empty_split_adjustments(d: Dict) -> Dict:
    if not d.get("split_adjustments"):
        d.pop("split_adjustments", None)
    return d


# ══════════════════════════════════════════════════════════════════════════════
# JSONL 读写工具
# ══════════════════════════════════════════════════════════════════════════════

# v0.45.448：账本读写一律经 `ledger_io`（加锁 + 原子替换 + 严格序列化 + 写后回读）。此前 `_append_jsonl` 的注释是
# 「单行追加对原子性需求低，保留 append」——写到一半崩溃 / 断电 / 磁盘满就是半行，下一次追加把两条粘成坏行；
# `_write_jsonl` 不拒 NaN（`json.dumps` 缺省写出非法的 `NaN` 字面量）；`_load_jsonl` 照收非对象行。
# 现在写不出坏行；读到坏行 ⇒ `LedgerCorrupt`（外部损坏）⇒ `run_for_date` 记进 run_stats() ⇒ status.json ⇒ P2。

def _load_jsonl(path: Path) -> List[Dict]:
    return ledger_io.load_jsonl(path)


def _write_jsonl(path: Path, records: List[Dict]) -> None:
    """完整重写（positions / equity_curve）——原子、严格（非对象 / NaN ⇒ LedgerWriteError，文件不动）。"""
    ledger_io.write_jsonl(path, records)


def _append_jsonl(path: Path, record: Dict) -> None:
    """追加一条（closed_trades）——持目录锁、原字节 + 新行整文件原子替换（旧行逐字节不变）。"""
    ledger_io.append_jsonl(path, record)


def _load_meta() -> Dict:
    """严格读（v0.45.452）：`"cash": NaN` 这类非法 JSON / 顶层非对象 ⇒ LedgerCorrupt。此前 `json.loads` 照收 NaN——
    v0.45.97 那次 cash=NaN 就是这样被读进来、净值烂了四天的。缺文件仍按新账本起步。"""
    meta = ledger_io.load_json(META_FILE, default=None)
    if meta is not None:
        return meta
    return {
        "version": "0.19.0",
        "starting_capital": CONFIG["starting_capital"],
        "starting_date": CONFIG["bootstrap_date"],
        "cash": CONFIG["starting_capital"],
        "last_run_date": None,
        "config_snapshot": dict(CONFIG),
    }


def _save_meta(meta: Dict) -> None:
    """原子写 + 拒 NaN（v0.45.452）：cash 算成 NaN ⇒ LedgerWriteError、meta.json 一个字节都不动、本轮失败进 P2，
    而不是把 NaN 现金落盘让下一轮接着用。"""
    ledger_io.write_json(META_FILE, meta)


# ══════════════════════════════════════════════════════════════════════════════
# 置信度 tier 推断（复用 generate_deep_v2 的 P0 逻辑）
# ══════════════════════════════════════════════════════════════════════════════

def _infer_confidence(snapshot: Dict) -> str:
    """根据 snapshot 推断置信度 tier (high/mid/low)。

    Snapshot 可能缺字段，尽量兜底：
    - agent_votes 分散度 → dim_std
    - 无 bear_signals 列表时视为 0
    """
    # v0.45.110：此处原有一行 `score = float(snapshot.get("composite_score") or 0)`，
    # 但函数体只用 dim_std 与 bear_sig_count，score 从未被读过——是死读
    # （ruff F841 能抓，本仓 pyproject 全局 ignore 了它，故一直没暴露）。
    # 连带后果：置信度**完全不看分数**，所以缺分快照从这里拿到的是 "high"。
    votes = snapshot.get("agent_votes") or {}
    if votes:
        vals = [float(v) for v in votes.values() if v is not None]
        if len(vals) >= 2:
            m = sum(vals) / len(vals)
            dim_std = math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals))
        else:
            dim_std = 0.0
    else:
        dim_std = 0.0

    bear_sig_count = len(snapshot.get("bear_signals") or [])

    violations = 0
    if dim_std >= 1.5: violations += 1
    if bear_sig_count > 0: violations += 1

    if violations == 0:
        return "high"
    elif violations == 1:
        return "mid"
    return "low"


# ══════════════════════════════════════════════════════════════════════════════
# Ticker 历史胜率（从 closed_trades 自计算，避免依赖外部缓存）
# ══════════════════════════════════════════════════════════════════════════════

def _ticker_win_rate(ticker: str, closed: List[Dict]) -> Tuple[float, int]:
    trades = [t for t in closed if t["ticker"] == ticker]
    if not trades:
        return 0.0, 0
    wins = sum(1 for t in trades if t["pnl_usd"] > 0)
    return wins / len(trades), len(trades)


def _size_multiplier(ticker: str, closed: List[Dict]) -> float:
    wr, n = _ticker_win_rate(ticker, closed)
    if n < CONFIG["min_samples_for_win_rate"]:
        return CONFIG["win_rate_multiplier"]["normal"]
    if wr >= 0.60 and n >= 10:
        return CONFIG["win_rate_multiplier"]["strong"]
    if wr < 0.45:
        return CONFIG["win_rate_multiplier"]["weak"]
    return CONFIG["win_rate_multiplier"]["normal"]


# ══════════════════════════════════════════════════════════════════════════════
# 历史价格获取（yfinance，带缓存）
# ══════════════════════════════════════════════════════════════════════════════

_PRICE_CACHE: Dict[Tuple[str, str, str], Dict] = {}


# v0.38.2: 全区间 OHLC 存储（replay 用）——按 ticker 一次取全程，之后按日期切片，
# 避免 36 组合 × 每仓独立 (start,end) 组合键全部 miss 打爆 yfinance 限流
_OHLC_FULL: Dict[str, Dict[str, Dict]] = {}


def prefetch_ohlc(tickers: List[str], start: str, end: str) -> None:
    """一次性预取多标的全区间 OHLC 进 _OHLC_FULL。回放前调用；生产路径不依赖。"""
    try:
        import yfinance as yf
    except ImportError:
        return
    for tk in tickers:
        if tk in _OHLC_FULL:
            continue
        try:
            import yf_daily
            # v0.45.658：经唯一入口（带日期窗口、按日期用；此前是「dated_window」例外——结构上只核得到 start=，「末行碰不到」核不了）
            hist = yf_daily.history(yf.Ticker(tk), source="paper_prefetch", start=start, end=end, auto_adjust=False)[0]
            out = {}
            for idx, row in hist.iterrows():
                out[idx.strftime("%Y-%m-%d")] = {
                    "Open": float(row["Open"]), "High": float(row["High"]),
                    "Low": float(row["Low"]), "Close": float(row["Close"]),
                }
            _OHLC_FULL[tk] = out
        except Exception:
            _OHLC_FULL[tk] = {}


def _bars_from_history(ticker: str, hist) -> Dict[str, Dict]:
    """把一份 `yf.Ticker(t).history(...)` 的 DataFrame 转成 `{YYYY-MM-DD: {Open, High, Low, Close}}`。

    v0.45.391 从 `_fetch_ohlc` 直连路径原样抽出，**直连路径与回放窗口路径（`replay_ohlc_window`）
    共用这一份**——两条路径各写一遍逐根过滤，迟早会有一条漏掉 v0.45.97 的 NaN 过滤
    （`prefetch_ohlc` 就是现成的反例：它没有这道过滤，所以回放窗口不复用它）。
    异常一律往上抛，由调用方决定语义（直连：不入缓存下次重试；窗口：该标的退回直连）。
    """
    out = {}
    _dropped = 0
    for idx, row in hist.iterrows():
        date_str = idx.strftime("%Y-%m-%d")
        # ── v0.45.97：**含 NaN 的 bar 一律丢掉，不许流向下游。** ──
        # 2026-08-28 全站 HTTPS 断掉那天，TMUS 的 Close 是 NaN，
        # 却照样触发了 TIME 止损：`_check_exit` 返回 ("TIME", NaN, d)
        # → `gross_pct` NaN → `pnl_usd` NaN → `cash += size_usd + pnl`
        # → **cash 从此永久 NaN**，此后每天 NAV、每个新仓的 size_usd
        # 全是 NaN（NaN 会穿过 `size_usd <= 1` 和 `entry_price <= 0`
        # 两道守卫，因为 NaN 的任何比较都返回 False）。8/28→9/2 四个
        # 扫描日的净值就是这么烂掉的。
        # 在这里挡是因为它是唯一的源头：_check_exit / _mark_to_market
        # 都从这份 dict 取数，堵住出口就不必在每个消费者各补一遍。
        # 丢掉 bar 的后果是良性的：该日不触发出场，等到有真实价格的
        # 下一个交易日再触发（TIME 的判据是 `dt >= time_stop`，不会漏）。
        try:
            _o, _h, _l, _c = (float(row["Open"]), float(row["High"]),
                              float(row["Low"]), float(row["Close"]))
        except (TypeError, ValueError):
            _dropped += 1
            continue
        if not all(math.isfinite(v) for v in (_o, _h, _l, _c)):
            _dropped += 1
            continue
        out[date_str] = {"Open": _o, "High": _h, "Low": _l, "Close": _c}
    if _dropped:
        _log.warning("_fetch_ohlc %s：丢弃 %d 根含非有限值的日线（该日不出场，顺延到有真实价格那天）",
                     ticker, _dropped)
    return out


# ── v0.45.391：回放 OHLC 窗口（只在 `with replay_ohlc_window(...)` 里生效）────────────
#
# 为什么需要：F&G 敞口门前瞻检验（`experiments/fg_exposure_gate_forward_test.py`）每次把
# [FORWARD_START, 今天) 整段重放两遍，而 `run_for_date` 每天对**每个在场仓位**按
# (ticker, entry_date, as_of+2) 取一次 OHLC——键里带 as_of，逐日都是新键，`_PRICE_CACHE`
# 挡不住。窗口 8 个快照日时是 124 次 yfinance 调用 × ~0.45s；Step 11 在 09-28/09-29/09-30
# 分别用了 37s / 47s / >60s（被 run_step 超时杀掉，rc=124，就绪度 JSON 与世代边界核对都没了），
# 且窗口只增不减，按 30 周终期约 2,300 次调用/天。
#
# 做法：窗口 [start, end) 覆盖本次回放会请求的全部区间；每个标的**整段只取一次**
# （与直连路径完全相同的 `history(start, end, auto_adjust=False)` 调用、同一个
# `_bars_from_history`），之后每次请求按 `start <= d < end` 切片。
#
# 与 `prefetch_ohlc`/`_OHLC_FULL` 的区别（这正是不复用它们的理由）：
#   ① 逐根 NaN/inf 过滤与直连路径同一份代码（prefetch 没有）；
#   ② **每次请求都核对区间在窗口内**，窗口外一律走原直连路径（`_OHLC_FULL` 不核对，
#      局部预取会静默截断——TIME 止损那天没 bar 就不平仓，看起来只是「今天没出场」）；
#   ③ 整段取数抛异常 / 空结果 ⇒ 该标的本次回放全部退回原直连路径（逐次取、失败不入缓存、
#      空结果入缓存的 v0.45.50 语义原样保留），并记一条 WARNING——空结果**不**当成
#      「每个子区间都是空」的权威答案；
#   ④ 作用域化：退出 `with`（含异常）即恢复进入前的值，不写 `_PRICE_CACHE`/`_OHLC_FULL`，
#      生产 `run_for_date`（不在任何窗口里）逐字节不受影响。
#
# 行为等价的前提（观测到的事实，不是 Yahoo 的契约）：同一标的「窄区间一次取」与「宽区间取了
# 再切片」逐根相同。v0.45.391 在真实数据上核过（CHANGELOG 同版），随时可用
# `experiments/replay_ohlc_window_premise.py` 重核。它不成立的那天（Yahoo 某次响应漏一天——
# v0.45.383/387 记过），直连路径同样会受同一种噪声影响，只是粒度不同：整段那一次响应漏了一天，
# 该标的本次重放的所有切片都缺那一天（直连时只有恰好那一次请求缺）。

# 回放里 `_fetch_ohlc` 只有这两种请求形状（`run_for_date` Step 1 / Step 3 与 Step 2）。
# 窗口的右端由它们导出——改了其中任何一个，窗口跟着变；把某个调用点的前视再放宽而忘了
# 改这里，`tests/test_replay_ohlc_window.py` 的「零窗口外请求」会红，而不是悄悄变慢。
_EXIT_OHLC_LOOKAHEAD_DAYS = 2    # 出场检查 + mark-to-market：[entry_date, as_of + 2)
_ENTRY_OHLC_LOOKAHEAD_DAYS = 3   # 开仓取当日收盘：[as_of, as_of + 3)

_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


class _ReplayOhlcWindow:
    """一次回放的 OHLC 窗口：`[start, end)`，每个标的至多一次整段取数。

    计数器（`wide_fetches` / `served` / `out_of_window` / `fallback_tickers` / `direct_requests` /
    `direct_empty`）经 `stats()` 交给调用方。v0.45.391 复审（S1）起前瞻检验把它放进 `run()` 结果的
    `ohlc_window` 键、进度行与就绪度 attention——此前只在 stderr 的 WARNING / INFO 里：整段取数全部
    退回直连时（如 Yahoo 拒绝宽区间请求），机读输出与健康时逐字节相同，只是 20 → 144 次调用、17s → 56s，
    离 Step 11 的 60s 超时只差 4s，**没有任何机读字段会红**。只有取数计数，不含任何价格、净值或收益。
    """

    def __init__(self, start: str, end: str, store=None):
        for name, v in (("start", start), ("end", end)):
            if not (isinstance(v, str) and _ISO_DATE_RE.match(v)):
                raise ValueError(f"replay_ohlc_window: {name}={v!r} 不是 YYYY-MM-DD")
        if not start < end:
            raise ValueError(f"replay_ohlc_window: 空窗口 [{start}, {end})")
        self.start = start
        self.end = end
        # v0.45.410：回放行情库（`replay_ohlc_store.ReplayOhlcStore`，None = 照旧每次整段下载）。
        # 只有 F&G 前瞻检验的 `run()` 传它；语义见该模块 docstring。
        self.store = store
        self._bars: Dict[str, Dict[str, Dict]] = {}
        self.fallback_tickers: Dict[str, str] = {}   # ticker → 整段取数失败的原因
        self.wide_fetches = 0
        self.served = 0
        self.out_of_window = 0
        # 窗口内落到原直连路径的请求（窗口外 / 该标的整段取数失败；含 `_PRICE_CACHE` 命中）与其中一根 bar
        # 都没拿到的次数（抛异常与空结果都算——直连路径对两者都返回 `{}`）。S3：served=0 且直连全空 ⇒
        # 这次重放一根行情都没拿到，自证失败要归因到数据，不是评分链。
        self.direct_requests = 0
        self.direct_empty = 0
        self._warned_out_of_window: set = set()

    def serve(self, ticker: str, start: str, end: str) -> Optional[Dict[str, Dict]]:
        """在窗口内且该标的整段取数成功 ⇒ 返回切片；否则返回 `None`，由调用方走原直连路径。"""
        if not (isinstance(start, str) and isinstance(end, str)
                and _ISO_DATE_RE.match(start) and _ISO_DATE_RE.match(end)
                and self.start <= start < end <= self.end):
            self.out_of_window += 1
            if ticker not in self._warned_out_of_window:
                self._warned_out_of_window.add(ticker)
                _log.warning("[PaperPortfolio] 回放 OHLC 窗口 [%s, %s) 外的请求 %s [%s, %s)——"
                             "走原直连路径（结果不变，只是多一次网络调用）。回放调用点的前视若被放宽，"
                             "请同步 _EXIT/_ENTRY_OHLC_LOOKAHEAD_DAYS。",
                             self.start, self.end, ticker, start, end)
            return None
        if ticker in self.fallback_tickers:
            return self._settled_on_fallback(ticker, start, end)
        bars = self._bars.get(ticker)
        if bars is None:
            # v0.45.410：请求整个落在行情库已落定段内 ⇒ 库回答、不为它下载。这个标的之后若有请求碰到未落定的
            # 日子再补尾——只在早几周持有过的标的整次检验都不打网络（库里的值本来就是窗口对它的权威回答）。
            if self.store is not None:
                sl = self.store.settled_slice(ticker, start, end, as_of=_REPLAY_AS_OF)
                if sl is not None:
                    return sl
            bars = self._fetch_wide(ticker)
            if bars is None:
                return self._settled_on_fallback(ticker, start, end)
        self.served += 1
        sliced = {d: b for d, b in bars.items() if start <= d < end}
        # v0.45.415：时点数据——按当前重放日取每根日线的版本（拆股 / 修订前后的重放日各用当时的价格）
        return sliced if self.store is None else self.store.pit_slice(ticker, start, end, sliced, _REPLAY_AS_OF)

    def _settled_on_fallback(self, ticker: str, start: str, end: str) -> Optional[Dict[str, Dict]]:
        """v0.45.410：该标的这次下载失败——请求整个落在行情库已落定段内的，照样由库回答（库里的值本来就是
        本次窗口对它的权威回答）；其余返回 None、走原直连路径。降级时的直连次数因此只与最近几天有关。"""
        return None if self.store is None else self.store.settled_slice(ticker, start, end, as_of=_REPLAY_AS_OF,
                                                                         on_fallback=True)

    def overlay_direct(self, ticker: str, start: str, end: str, out: Dict[str, Dict]) -> Dict[str, Dict]:
        """v0.45.415：退回直连拿到的结果里，已落定的日子换成行情库按重放日的值——否则修订与降级同时出现时，同一次运行里
        同一天会有两个值。没有行情库 ⇒ 原样返回（同一个对象）。返回新 dict，不改 `_PRICE_CACHE`。
        二次检查：**只换值、不增日子**——直连失败 / 拿得短时 v0.45.410 返回什么就还是什么（原先库会补进直连没拿到的已落定
        日子：没有修订时也与 410 不同，且计数说「一根都没拿到」而重放其实用了行情）；直连里有、库说那天没有日线的照库删掉。
        日期不是 YYYY-MM-DD（窗口外请求）⇒ 原样返回（410 对它们不抛，这里也不许抛）。"""
        if self.store is None or not (isinstance(start, str) and isinstance(end, str)
                                      and _ISO_DATE_RE.match(start) and _ISO_DATE_RE.match(end)):
            return out
        pit = self.store.pit_slice(ticker, start, end, out, _REPLAY_AS_OF)
        return {d: b for d, b in pit.items() if d in out}

    def _fetch_wide(self, ticker: str) -> Optional[Dict[str, Dict]]:
        store = self.store if self.store is not None and self.store.supports(ticker) else None
        fstart = self.start
        if store is not None:
            fstart = store.fetch_start(ticker, self.start, self.end)
            if fstart is None:   # 已落定段覆盖整个窗口：不打网络
                bars = store.merge(ticker, self.start, self.end, None, None)
                self._bars[ticker] = bars
                return bars
        bars, reason = self._download(ticker, fstart)
        # v0.45.410 二次检查：补尾拿到空结果，而库的已落定段在同一段里本来就没有日线（停牌 / 退市）⇒ 空是权威答案，
        # 不是下载失败——否则这类标的每天降级、直连次数逐日增长、落定段永远不前进。库里那段**有**日线时照旧当失败
        # （Yahoo 抽风返回空的形状），整段下载（fstart == 窗口左端）同样照旧。
        if (bars is None and store is not None and fstart != self.start
                and reason in ("空结果", "整段没有一根有限值日线") and store.settled_quiet_from(ticker, fstart)):
            bars = {}
        # v0.45.415：补尾里已落定的日子被 Yahoo 改了（多半是拆股回溯复权）⇒ 先整段下载、只把整段并进库，窗口里每个日期的
        # 「改了之后」第一次观察记在同一天。二次检查：原先先并补尾、整段失败只计数 ⇒ 重叠段与更早的日子生效日差一天，那个
        # 重放日永久读到一半复权前、一半复权后的序列，且没有任何东西会红。现在整段失败 ⇒ 什么都不并、该标的本次降级（看得见），
        # 下次补尾再看到、再整段。
        if bars is not None and store is not None and fstart != self.start and store.revision_in(ticker, fstart, self.end, bars):
            full, why = self._download(ticker, self.start, count=False)
            store.note_suspect_refetch(full is not None)
            if full is None:
                bars, reason = None, f"补尾发现已落定日线被 Yahoo 改了、整段补下失败（{why}）——本次不并进库，下次再整段"
            else:
                fstart, bars = self.start, full
        if bars is None:
            self.fallback_tickers[ticker] = reason
            _log.warning("[PaperPortfolio] 回放 OHLC 窗口 %s [%s, %s) 整段取数失败（%s）——"
                         "该标的本次回放退回逐次直连 _fetch_ohlc（失败语义与改动前相同，只是慢）",
                         ticker, fstart, self.end, reason)
            return None
        if store is not None:
            bars = store.merge(ticker, self.start, self.end, fstart, bars)
        self._bars[ticker] = bars
        return bars

    def _download(self, ticker: str, fstart: str, *, count: bool = True) -> Tuple[Optional[Dict[str, Dict]], str]:
        """一次 `history(start=fstart, end=窗口右端)`；返回（日线或 None，失败原因）。
        `count=False`：修订嫌疑的整段补下（v0.45.415）不计入 `wide_fetches`——它在进度行里读作「N 个标的」，同一个标的
        补下那一次另由行情库的 `suspect_refetches` 计。"""
        if count:
            self.wide_fetches += 1
        bars: Optional[Dict[str, Dict]] = None
        reason = ""
        try:
            import yfinance as yf
            # 与直连路径逐参数相同：只换 start/end。不许换成 yf.download（默认参数不同、MultiIndex）
            # 或加 repair=True（会改值）。v0.45.410：有行情库时 start 可能是已落定段末尾往前 OVERLAP_DAYS 天。
            import yf_daily
            # v0.45.658：经唯一入口（带日期窗口、按日期用；此前是「dated_window」例外——结构上只核得到 start=，「末行碰不到」核不了）
            hist = yf_daily.history(yf.Ticker(ticker), source="paper_replay", start=fstart, end=self.end, auto_adjust=False)[0]
            if hist is None or len(hist) == 0:
                reason = "空结果"
            else:
                bars = _bars_from_history(ticker, hist)
                if not bars:
                    reason = "整段没有一根有限值日线"
                    bars = None
        except Exception as e:  # noqa: BLE001 —— 由调用方退回直连路径并记 WARNING，不吞
            reason = f"{type(e).__name__}: {e}"
            bars = None
        return bars, reason

    def note_direct(self, bars: Dict[str, Dict]) -> None:
        """`_fetch_ohlc` 在窗口作用域内走了原直连路径之后调用：记一次直连请求与它是否一根 bar 都没有。"""
        self.direct_requests += 1
        if not bars:
            self.direct_empty += 1

    def stats(self) -> Dict:
        """机读计数（JSON 可序列化）。`degraded`：有标的整段取数失败、或有请求落在窗口外 ⇒ 这些请求
        退回逐次直连（结果同改动前，只是慢）。窗口退出后照样可调（只读计数器，不读已释放的日线）。"""
        out = {
            "window": [self.start, self.end],
            "wide_fetches": self.wide_fetches,
            "served": self.served,
            "out_of_window": self.out_of_window,
            "fallback": len(self.fallback_tickers),
            "fallback_tickers": {t: str(r)[:200] for t, r in sorted(self.fallback_tickers.items())},
            "direct_requests": self.direct_requests,
            "direct_empty": self.direct_empty,
            "degraded": bool(self.fallback_tickers) or self.out_of_window > 0,
        }
        if self.store is not None:   # v0.45.410：只有开了行情库才有这个键（其余调用方的形状不变）
            out["store"] = self.store.stats(self.start, self.end)
            # 坏文件 / 写不进去：本次结果不受影响，但下次照样整段下载、慢回去——要有人看见。
            # v0.45.415 二次检查：不知道重放日却碰到了有版本的日线（有回放没经 run_replay ⇒ 用了最新版本，时点数据在那几次
            # 请求上失效）——文档说「应恒为 0」，原先只进 stderr 的汇总行，没有任何东西会红
            out["degraded"] = out["degraded"] or out["store"]["problem"] or out["store"]["as_of_unknown"] > 0
        return out

    def summary(self) -> str:
        return (f"回放 OHLC 窗口 [{self.start}, {self.end})：整段取数 {self.wide_fetches} 次"
                f"（{len(self._bars)} 个标的成功），切片服务 {self.served} 次，"
                f"退回直连 {len(self.fallback_tickers)} 个标的，窗口外请求 {self.out_of_window} 次，"
                f"直连请求 {self.direct_requests} 次（{self.direct_empty} 次一根 bar 都没有）"
                + (f"；{self.store.summary(self.start, self.end)}" if self.store is not None else ""))


_REPLAY_OHLC_WINDOW: Optional[_ReplayOhlcWindow] = None
#: v0.45.415：`run_replay` 当前正在重放的日子（时点数据按它取每根日线的版本）。只有 `run_replay` 写它、只有回放窗口读它；
#: 生产 `run_for_date` 不碰（直接跑 `run_for_date` 时它是 None ⇒ 窗口用最新版本并计数）。
_REPLAY_AS_OF: Optional[str] = None

# ── v0.45.509：日线取不到的记录（生产）与「按生产当时没有日线」重放（自证） ─────────────────────────────
# 10-14（及 09-24/25）生产 `_fetch_ohlc` 全部被限流：当天 0 出场、仓位按入场价估值、新仓按没扣出场的净值定额，
# `run_for_date` 却照常「成功」，只有日志里的 WARNING。F&G 敞口门自证拿有日线的重放去比，金额对不上 4 笔。
#: `_run_for_date` 进入时设成 `{}`、退出时恢复：`{ticker: [取到次数, 失败次数]}`。只数**抛了异常**的失败
#: （直连路径对异常与空结果都返回 `{}`，空结果是权威答案、不是失败）。None = 不在一次运行里，不记。
_OHLC_RUN_OUTCOMES: Optional[Dict[str, List[int]]] = None
#: 只有 `replay_ohlc_mask` 写它：`{重放日: None（全部标的）| frozenset(标的)}`。`_REPLAY_AS_OF` 落在里面
#: ⇒ 该日对这些标的 `_fetch_ohlc` 一律返回 `{}`（与生产那天直连失败时拿到的一样）。生产路径恒为 None。
_REPLAY_OHLC_MASK: Optional[Dict[str, Optional[frozenset]]] = None


def _note_ohlc(ticker: str, ok: bool) -> None:
    out = _OHLC_RUN_OUTCOMES
    if out is not None:
        out.setdefault(ticker, [0, 0])[0 if ok else 1] += 1


@contextlib.contextmanager
def replay_ohlc_mask(mask: Dict[str, Optional[frozenset]]):
    """在 `with` 内，`run_replay` 重放到 `mask` 里的日子时，对其中的标的（`None` = 全部）`_fetch_ohlc` 返回 `{}`。

    用途：F&G 敞口门自证按生产**当时**拿到的输入重放故障日（v0.45.509 事后修订）。yield 出计数
    `{日期: 被挡下的请求数}`。退出时（含异常）恢复进入前的值。不碰 `_PRICE_CACHE` / `_OHLC_FULL`。"""
    global _REPLAY_OHLC_MASK
    for d, m in mask.items():
        if not (isinstance(d, str) and _ISO_DATE_RE.match(d)) or not (m is None or isinstance(m, frozenset)):
            raise ValueError(f"replay_ohlc_mask: {d!r} → {m!r}（要 YYYY-MM-DD → None | frozenset）")
    prev = _REPLAY_OHLC_MASK
    _REPLAY_OHLC_MASK = dict(mask)
    _REPLAY_OHLC_MASK_HITS.clear()
    try:
        yield _REPLAY_OHLC_MASK_HITS
    finally:
        _REPLAY_OHLC_MASK = prev


_REPLAY_OHLC_MASK_HITS: Dict[str, int] = {}


def _masked_replay_day() -> bool:
    """当前重放日是否在 `replay_ohlc_mask` 里（= 在复刻某个历史故障日的生产行为）。"""
    mask, d = _REPLAY_OHLC_MASK, _REPLAY_AS_OF
    return bool(mask) and d is not None and d in mask


def _held_ohlc_outage(held: List[str]) -> bool:
    """本轮到目前为止：有持仓，且**每一只**持仓的日线请求都失败、一次都没取到（v0.45.535）。"""
    out = _OHLC_RUN_OUTCOMES or {}
    return bool(held) and all((out.get(t) or [0, 0])[0] == 0 and (out.get(t) or [0, 0])[1] > 0 for t in held)


def _masked_in_replay(ticker: str) -> bool:
    mask, d = _REPLAY_OHLC_MASK, _REPLAY_AS_OF
    if not mask or d is None or d not in mask:
        return False
    m = mask[d]
    if m is not None and ticker not in m:
        return False
    _REPLAY_OHLC_MASK_HITS[d] = _REPLAY_OHLC_MASK_HITS.get(d, 0) + 1
    return True


def replay_ohlc_bounds(dates: List[str],
                       held_entry_dates: Optional[List[str]] = None) -> Optional[Tuple[str, str]]:
    """一次回放要用的窗口 `[start, end)`：覆盖回放期间 `_fetch_ohlc` 会收到的全部请求。

    `dates`：回放日；`held_entry_dates`：回放起点就已在场的仓位的 entry_date（种子持仓）。
    回放中新开的仓位 entry_date ∈ dates，已被覆盖。`dates` 为空 ⇒ `None`（没有要回放的日子）。
    只收 YYYY-MM-DD 字符串；不认得的值忽略——窗口因此偏窄时，那几次请求走原直连路径并记 WARNING，
    结果不变（所以这里绝不抛，免得在重放开始前改变调用方的异常形状）。
    """
    ds = [d for d in dates if isinstance(d, str) and _ISO_DATE_RE.match(d)]
    if not ds:
        return None
    starts = ds + [d for d in (held_entry_dates or ()) if isinstance(d, str) and _ISO_DATE_RE.match(d)]
    look = max(_EXIT_OHLC_LOOKAHEAD_DAYS, _ENTRY_OHLC_LOOKAHEAD_DAYS)
    end = (datetime.strptime(max(ds), "%Y-%m-%d") + timedelta(days=look)).strftime("%Y-%m-%d")
    return min(starts), end


@contextlib.contextmanager
def replay_ohlc_window(start: str, end: str, store=None):
    """在 `with` 内，`_fetch_ohlc` 对窗口内请求按标的整段取一次、之后切片（见上方区块注释）。

    退出时（含异常）恢复进入前的窗口（可嵌套）、释放已取的日线；`_PRICE_CACHE` / `_OHLC_FULL`
    从不被本路径读写。yield 出窗口对象，调用方可读其计数器（只用于日志 / 测试）。
    `store`（v0.45.410）：回放行情库，已落定的日线从库里读、只补下最近一段（`replay_ohlc_store`）。
    """
    global _REPLAY_OHLC_WINDOW
    win = _ReplayOhlcWindow(start, end, store=store)
    prev = _REPLAY_OHLC_WINDOW
    _REPLAY_OHLC_WINDOW = win
    try:
        yield win
    finally:
        _REPLAY_OHLC_WINDOW = prev
        _log.info("[PaperPortfolio] %s", win.summary())   # 先记再清：summary 要数成功取到的标的
        win._bars.clear()


def _fetch_ohlc(ticker: str, start: str, end: str) -> Dict[str, Dict]:
    """拉 [start, end) 区间的每日 OHLC（end 排他，同 yfinance）。返回 {date_str: {Open, High, Low, Close}}"""
    # v0.38.2: 优先从全区间存储切片（prefetch_ohlc 预热后零网络调用）
    # 注意 end 排他（与 yfinance history(start,end) 语义一致，保证与直连路径行为完全相同）
    # v0.45.509：自证重放生产没有日线的那天（`replay_ohlc_mask`）——生产那天直连失败拿到的就是 `{}`
    if _masked_in_replay(ticker):
        _note_ohlc(ticker, False)   # 记成失败：重放的净值行与生产那天一样带 ohlc_unavailable
        return {}
    full = _OHLC_FULL.get(ticker)
    if full:
        _note_ohlc(ticker, True)
        return {d: bar for d, bar in full.items() if start <= d < end}

    # v0.45.391：回放窗口（只在 `replay_ohlc_window` 作用域内非 None；生产路径恒为 None）。
    # 返回 None ⇒ 窗口外 / 该标的整段取数失败 ⇒ 原样的直连路径，结果记进窗口计数（复审 S1/S3）。
    # ⚠️ 判 `is not None` 而不是真值：窗口内的空切片（该子区间确实没有 bar）是权威答案，不许再去打网络。
    win = _REPLAY_OHLC_WINDOW
    if win is not None:
        sliced = win.serve(ticker, start, end)
        if sliced is not None:
            _note_ohlc(ticker, True)
            return sliced
        out = _fetch_ohlc_direct(ticker, start, end)
        win.note_direct(out)
        return win.overlay_direct(ticker, start, end, out)
    return _fetch_ohlc_direct(ticker, start, end)


def _fetch_ohlc_direct(ticker: str, start: str, end: str) -> Dict[str, Dict]:
    """`_fetch_ohlc` 的原直连路径（`_PRICE_CACHE` + 窄区间 `history()`），v0.45.391 复审时原样抽出、
    逻辑一字未改——为了在回放窗口作用域内能数它的结局，生产路径照旧经 `_fetch_ohlc` 走到这里。"""
    key = (ticker, start, end)
    if key in _PRICE_CACHE:
        _note_ohlc(ticker, True)
        return _PRICE_CACHE[key]

    try:
        import yfinance as yf
        tkr = yf.Ticker(ticker)
        import yf_daily
        # v0.45.658：经唯一入口（带日期窗口、按日期用；此前是「dated_window」例外——结构上只核得到 start=，「末行碰不到」核不了）
        hist = yf_daily.history(tkr, source="paper_direct", start=start, end=end, auto_adjust=False)[0]
        if hist is None or len(hist) == 0:
            _PRICE_CACHE[key] = {}
            _note_ohlc(ticker, True)
            return {}
        out = _bars_from_history(ticker, hist)
        _PRICE_CACHE[key] = out
        _note_ohlc(ticker, True)
        return out
    except Exception as _e_ohlc:
        _note_ohlc(ticker, False)
        # ── v0.45.50：失败结果**不再写进缓存** ──
        # 旧实现把 {} 存进 _PRICE_CACHE，而取用侧用 `if key in _PRICE_CACHE` 判定
        # （空 dict 也命中）—— 于是同一进程内该 (ticker, start, end) **永不重试**，
        # 一次瞬时网络抖动就把整轮估值钉死。
        # 下游 _mark_to_market 拿到空 OHLC 会走 `cur_price = pos.entry_price`，
        # 渲染成「浮动盈亏恰好 0.00%」——与「今天这只票收平」完全同形。
        _log.warning("_fetch_ohlc %s 失败（不写入缓存，下次仍会重试）：%s: %s",
                     ticker, type(_e_ohlc).__name__, _e_ohlc)
        return {}


def _next_trading_date(ticker: str, after: str, max_lookahead_days: int = 5) -> Optional[str]:
    """找 after 之后的下一个交易日（有 OHLC 数据的日期）"""
    dt = datetime.strptime(after, "%Y-%m-%d")
    end_dt = dt + timedelta(days=max_lookahead_days + 5)
    ohlc = _fetch_ohlc(ticker, (dt + timedelta(days=1)).strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d"))
    if not ohlc:
        return None
    sorted_dates = sorted(ohlc.keys())
    return sorted_dates[0] if sorted_dates else None


# ══════════════════════════════════════════════════════════════════════════════
# 核心逻辑：建仓 / 平仓 / mark-to-market
# ══════════════════════════════════════════════════════════════════════════════

def _snapshot_score(snapshot: Dict) -> Optional[float]:
    """取 snapshot 的 composite_score；缺失 / None / 非有限一律返回 None。

    v0.45.110：本函数存在的理由是原来那句 `float(snapshot.get("composite_score") or 0)`
    会把「拿不到分数」伪装成「分数是 0」，而 `_should_open` 的两道闸门都是
    **取反才拒绝**（`score < bull` 拒 / `score > bear` 拒），任何让比较返回 False
    的值都自动放行：

        缺键 / None / 0  → 0.0，`0 > 4.85` 为假 ⇒ **穿透看空侧**
        NaN             → 任何比较都是 False ⇒ **两侧同时穿透**
        +inf / -inf     → 各穿透一侧（+inf 以「满分看多」身份进场）

    而且三者都会带着 `conf=high` 出来——`_infer_confidence` 根本不看分数。
    这是 v0.45.93/97「NaN 穿透守卫」的第三种形态，也是 v0.45.3 记的
    「安全默认值」判据的正例：问「这个默认值会不会让下游误以为掌握了信息」——
    `or 0` 会，所以不给默认值，返回 None 让调用方显式拒绝。
    """
    raw = snapshot.get("composite_score")
    # v0.45.121：类型闸收紧到仓库既有惯例
    # （`dashboard_renderer` 里 `_radar_data` / `_detail` / `_build_dim_dq_html`
    #  等 5 处全是这一句）。v0.45.110 初版写的是 `float(raw)` + try/except，
    # 漏了两类：
    #   · **bool**——`bool` 是 `int` 子类，`float(True)` = 1.0，于是
    #     `composite_score=True` 会以「强看空」身份通过看空闸（`1.0 <= 4.85`）。
    #     讽刺的是同一天 v0.45.114 给 `_build_dim_dq_html` 写的守卫**挡了** bool，
    #     这里没挡——「修一支漏一支」这次漏在我自己两处新代码之间。
    #   · **数字字符串**——`float("7.5")` 成功，一个类型已经错掉的值被当好数收下。
    # 生产 1081 条快照的 `composite_score` 100% 是 `float`，故收紧零影响。
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def _candidate_sort_center() -> float:
    """候选排序键的中心点。默认由两闸中点导出，不允许再出现硬编码副本。

    见 CONFIG["candidate_sort_center"] 上方的长注释：这个值必须跟着
    entry_score_bull / entry_score_bear 走，写死一份就会在改闸门时静默过期。
    """
    override = CONFIG.get("candidate_sort_center")
    if override is not None:
        return float(override)
    return (float(CONFIG["entry_score_bull"]) + float(CONFIG["entry_score_bear"])) / 2.0


def _sort_candidates(snapshots: List[Dict]) -> List[Dict]:
    """按「离排序中心多远」倒序——离得越远＝越超出自己那侧的闸门＝越优先吃资金。

    就地排序并返回同一个 list（调用方 run_for_date 依赖就地语义）。
    独立成函数是为了让回归测试打到**生产用的这一份**排序，而不是测试里
    再抄一遍 lambda（抄一遍就等于两个钟，改了生产那份测试照样全绿）。
    """
    center = _candidate_sort_center()

    def _dist(snapshot: Dict) -> float:
        # 取不到分 → 距离 0 → 排最后，与「没分数就别抢资金」的语义一致。
        #
        # v0.45.110：改走 _snapshot_score。原来写的是
        # `float(s.get("composite_score") or center)`，只挡住了缺键/None，
        # **挡不住 NaN**——NaN 是 truthy，`or` 短路不了，`abs(nan - center)`
        # 仍是 NaN，而 NaN 与任何数比较都返回 False ⇒ 名次未定义
        # （v0.45.93 记的「NaN 进排序函数」原型：2 条坏行让整张 IC 表位移 0.26）。
        # 排序发生在 _should_open **之前**，所以那边新加的守卫救不了这里，
        # 两处必须各自堵。
        score = _snapshot_score(snapshot)
        return 0.0 if score is None else abs(score - center)

    snapshots.sort(key=_dist, reverse=True)
    return snapshots


def _should_open(snapshot: Dict, existing_tickers: set, as_of: str = "") -> Tuple[bool, str]:
    """判断是否符合开仓条件。返回 (是否开, 原因说明)"""
    ticker = snapshot.get("ticker")
    if ticker in existing_tickers:
        return False, "已有持仓"

    # ── 两层模式：live_start_date 之后只开白名单 ticker ──
    whitelist = CONFIG.get("ticker_whitelist") or []
    live_start = CONFIG.get("live_start_date") or ""
    if whitelist and live_start and as_of >= live_start:
        if ticker not in whitelist:
            return False, f"实时模式仅追踪 {whitelist}，跳过 {ticker}"
    # v0.45.110：拿不到分数就拒绝，不再用 0 顶替（见 _snapshot_score 的 docstring）。
    # 顺序上放在 direction 判定之前无所谓——两者都是无条件拒绝，不存在
    # "先判方向能少拒几条"的情况。
    score = _snapshot_score(snapshot)
    if score is None:
        return False, f"composite_score 缺失或非有限值（{snapshot.get('composite_score')!r}）"
    direction = (snapshot.get("direction") or "").lower()
    if "bull" in direction:
        if score < CONFIG["entry_score_bull"]:
            return False, f"bull 但 score {score:.1f} < {CONFIG['entry_score_bull']}"
    elif "bear" in direction:
        if score > CONFIG["entry_score_bear"]:
            return False, f"bear 但 score {score:.1f} > {CONFIG['entry_score_bear']}"
    else:
        return False, "非 bull/bear"

    conf = _infer_confidence(snapshot)
    tier_ranks = {"high": 3, "mid": 2, "low": 1}
    if tier_ranks[conf] < tier_ranks[CONFIG["entry_conf_min"]]:
        return False, f"置信 {conf} < {CONFIG['entry_conf_min']}"
    return True, f"{direction} score={score:.1f} conf={conf}"


# v0.45.100：(ticker, as_of, db_path) → 年化波动 % 或 None。同一次 run_for_date
# 每个候选标的只查一次库；测试的 autouse fixture 负责清空。
_VOL_ANN_CACHE: Dict[Tuple[str, str, str, int], Optional[float]] = {}

_VOL_SIGNAL = "price.volatility_20d"

# 合法的 sizing_mode。run_for_date 入口与 _compute_position_size 共用同一张表——
# 两处各写一遍字面量，迟早会有一处漏更（v0.45.104）。
_SIZING_MODES = ("vol_target", "tier")


def _lookup_vol_ann(ticker: str, as_of: str,
                    db_path: Optional[Path] = None) -> Optional[float]:
    """读 signal_archive 里 as_of 当日或最近 max_age_days 内的 20 日年化波动（%）。

    只取 date <= as_of 的行（禁止前视），窗口外 / 缺表 / 缺库 / 非有限 / <=0
    一律返回 None——由调用方显式降级，本函数不给默认数字。
    """
    import sqlite3

    db = Path(db_path) if db_path is not None else _pheromone_db_path()
    # v0.45.104：max_age 必须进 key。它是**查询条件的一部分**（下面的 since 由它算），
    # 却曾被漏在 key 之外：同进程里先用 max_age=1 查出 None，再改成 max_age=10
    # 重查，拿回的是缓存里那个 None——一次 run_replay 的窗口覆盖会污染下一次。
    # 实测：4 天前的一行，narrow(1)→None 之后 wide(10) 仍然 None（清缓存则 40.0）。
    max_age = int(CONFIG["vol_target"]["vol_source_max_age_days"])
    key = (ticker, as_of, str(db), max_age)
    if key in _VOL_ANN_CACHE:
        return _VOL_ANN_CACHE[key]

    try:
        since = (datetime.strptime(as_of, "%Y-%m-%d")
                 - timedelta(days=max_age)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        _log.warning("_lookup_vol_ann: as_of=%r 不是 YYYY-MM-DD，按缺失处理", as_of)
        return None

    val: Optional[float] = None
    # 同 vol_forecast.load_day 的判法：exists() 而非匹配错误文本——
    # 「文件不存在」与「权限被拒」的 OperationalError 消息一模一样。
    if db.exists():
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT value FROM signal_archive "
                "WHERE ticker = ? AND signal = ? AND date <= ? AND date >= ? "
                "ORDER BY date DESC LIMIT 1",
                (ticker, _VOL_SIGNAL, as_of, since),
            ).fetchone()
        except sqlite3.OperationalError as e:
            # 只吞「表不存在」（全新库 / 未 backfill）。`database is locked`
            # 是瞬时可重试状态，不是"没数据"，必须往上抛。
            if "no such table" not in str(e):
                raise
            row = None
        finally:
            con.close()
        if row is not None and row[0] is not None:
            try:
                v = float(row[0])
            except (TypeError, ValueError):
                v = float("nan")
            # bool(nan) is True，`<= 0` 也放 NaN 过去——先 isfinite
            if math.isfinite(v) and v > 0:
                val = v

    _VOL_ANN_CACHE[key] = val
    return val


# v0.45.262：(as_of, db_path) → F&G 读数或 None。市场级常量，不按 ticker 分——
# 一次扫描内 BuzzBee 各标的读到不一致值的窗口极窄（同一份 1 小时缓存），
# 任取一条即可，不强求跨标的核对一致性（那不是本函数的职责）。
_FG_LOOKUP_CACHE: Dict[Tuple[str, str], Optional[Dict]] = {}

_FG_SIGNAL = "market.fear_greed"
_FG_IS_CNN_SIGNAL = "market.fear_greed_is_cnn"


def _lookup_market_fear_greed(as_of: str, db_path: Optional[Path] = None) -> Optional[Dict]:
    """读 signal_archive 里 as_of **当天**的 F&G 读数（`market.fear_greed`/`market.fear_greed_is_cnn`，
    v0.45.247 起由 signal_archive 归档）。

    只取 `date == as_of` 精确匹配——F&G 是逐日读数，不像波动率那样做"最近 N 天"窗口：
    拿前一天的值顶替会悄悄延续一个已经过时的极端读数，且用户完全看不出来。
    缺表 / 缺该日期的行 / 值非真实观测（`market.fear_greed_is_cnn` 缺失，即 v0.45.247
    归档时 `is_real_data` 为假）—— 一律返回 None，由调用方显式当作"今天没有 F&G 读数"处理，
    不给默认值。

    Returns:
        {"value": float, "is_cnn": bool} 或 None。
    """
    import sqlite3

    db = Path(db_path) if db_path is not None else _pheromone_db_path()
    key = (as_of, str(db))
    if key in _FG_LOOKUP_CACHE:
        return _FG_LOOKUP_CACHE[key]

    val: Optional[Dict] = None
    if db.exists():
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            fg_row = con.execute(
                "SELECT value FROM signal_archive WHERE signal = ? AND date = ? LIMIT 1",
                (_FG_SIGNAL, as_of),
            ).fetchone()
            cnn_row = con.execute(
                "SELECT value FROM signal_archive WHERE signal = ? AND date = ? LIMIT 1",
                (_FG_IS_CNN_SIGNAL, as_of),
            ).fetchone()
        except sqlite3.OperationalError as e:
            # 同 _lookup_vol_ann：只吞"表不存在"，"库被锁"是瞬时可重试状态必须往上抛。
            if "no such table" not in str(e):
                raise
            fg_row = cnn_row = None
        finally:
            con.close()
        # market.fear_greed_is_cnn 缺失 = 归档时 is_real_data 为假（v0.45.247 的
        # _fear_greed_is_cnn 提取器对非真实观测显式返回 None，不入档）——没有这一行
        # 就不能信任 fg_row 的值，两者必须同时存在才算"当天有真实 F&G 读数"。
        if fg_row is not None and fg_row[0] is not None and cnn_row is not None and cnn_row[0] is not None:
            try:
                v = float(fg_row[0])
                is_cnn = bool(float(cnn_row[0]))
            except (TypeError, ValueError):
                v = float("nan")
                is_cnn = False
            if math.isfinite(v):
                val = {"value": v, "is_cnn": is_cnn}

    _FG_LOOKUP_CACHE[key] = val
    return val


def _tier_size_pct(conf: str) -> float:
    return float(CONFIG["size_pct_by_tier"].get(conf, 0.0))


def _validate_size_scale_schedule() -> List[Dict]:
    """`CONFIG["size_scale_schedule"]` 的唯一读法（v0.45.852）：返回按 `from` 升序的条目，写坏了就抛。

    缺键 / 空表 ⇒ `[]`（不缩放）。每条必须是 `{"from": "YYYY-MM-DD", "mult": 有限且 0 < mult <= 1 的数}`，
    `from` 不许重复。上限 1：这张表只用来**收**规模，放大是另一个未经验证的假设，要放大先改这里的判据。
    """
    raw = CONFIG.get("size_scale_schedule")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"CONFIG['size_scale_schedule'] 必须是列表，得到 {type(raw).__name__}")
    out, seen = [], set()
    for i, e in enumerate(raw):
        if not isinstance(e, dict) or set(e) != {"from", "mult"}:
            raise ValueError(f"CONFIG['size_scale_schedule'][{i}] 必须恰好是 {{'from', 'mult'}}，得到 {e!r}")
        frm, mult = e["from"], e["mult"]
        try:
            ok_date = isinstance(frm, str) and datetime.strptime(frm, "%Y-%m-%d").strftime("%Y-%m-%d") == frm
        except ValueError:
            ok_date = False
        if not ok_date:
            raise ValueError(f"CONFIG['size_scale_schedule'][{i}]['from']={frm!r} 不是 YYYY-MM-DD")
        if (not isinstance(mult, (int, float)) or isinstance(mult, bool)
                or not math.isfinite(mult) or not (0 < mult <= 1)):
            raise ValueError(f"CONFIG['size_scale_schedule'][{i}]['mult']={mult!r} 必须是 (0, 1] 内的有限数")
        if frm in seen:
            raise ValueError(f"CONFIG['size_scale_schedule'] 里 from={frm} 重复")
        seen.add(frm)
        out.append({"from": frm, "mult": float(mult)})
    return sorted(out, key=lambda e: e["from"])


def _size_scale(as_of: str) -> Tuple[float, str]:
    """开仓日 `as_of` 生效的规模缩放（v0.45.852）。返回 (乘数, sizing_note 追加片段)；没有命中 ⇒ `(1.0, "")`。"""
    mult = 1.0
    for e in _validate_size_scale_schedule():
        if e["from"] <= as_of:
            mult = e["mult"]
    return (mult, f",scale×{mult:.2f}") if mult != 1.0 else (1.0, "")


def _fg_exposure_multiplier(direction: str, market_fear_greed: Optional[Dict]) -> Tuple[float, str]:
    """v0.45.262：`fg_exposure_gate` 的仓位乘数。返回 (乘数, sizing_note 追加片段)。

    `enabled=False`（默认）、没有当天 F&G 读数、或读数不在极端区间、或方向与极端区间不匹配
    —— 一律 `(1.0, "")`，即不调整、`sizing_note` 不留痕迹。这个函数是
    `_compute_position_size` 之外的独立乘数（不塞进那个函数的签名）：`_compute_position_size`
    只管"这个置信度该给多大仓位"，不知道方向；方向相关的调整放在调用方。

    只收紧顺势方向：极度贪婪日的新多头、极度恐惧日的新空头——不给逆势方向加仓
    （加仓是在现有基础上多引入一个未经验证的正向假设，未经验证前不做，见 CONFIG 里
    `fg_exposure_gate` 上方的完整推导）。
    """
    gate = CONFIG.get("fg_exposure_gate") or {}
    if not gate.get("enabled", False) or not market_fear_greed:
        return 1.0, ""
    value = market_fear_greed.get("value")
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return 1.0, ""
    is_bull = "bull" in direction
    if is_bull and value > gate.get("extreme_greed", 75):
        mult = float(gate.get("long_size_mult", 1.0))
        return mult, f",fg_extreme_greed×{mult:.2f}"
    if not is_bull and value < gate.get("extreme_fear", 25):
        mult = float(gate.get("short_size_mult", 1.0))
        return mult, f",fg_extreme_fear×{mult:.2f}"
    return 1.0, ""


def _compute_position_size(
    nav: float,
    conf: str,
    ticker: str,
    closed: List[Dict],
    low_conviction: bool = False,
    as_of: str = "",
    vol_ann: Optional[float] = None,
) -> Tuple[float, str]:
    """返回 (size_usd, sizing_note)。

    sizing_mode="tier"：v0.39.0 固定分档，逐字节等于旧算法，note="tier"。
    sizing_mode="vol_target"（v0.45.100）：
        size_pct = clamp(target / σ × 100, min, max) × conf_multiplier[conf]
      σ 取 vol_ann（年化 %），未给则查 signal_archive；查不到 → 退回分档，
      note="tier_fallback(no_vol)" 并打 warning——降级必须在仓位记录里可见。
    两种模式之后都再乘 _size_multiplier，低置信仍减半。
    """
    mode = CONFIG.get("sizing_mode", "tier")
    note = "tier"
    if mode == "vol_target":
        vt = CONFIG["vol_target"]
        if vol_ann is None:
            vol_ann = _lookup_vol_ann(ticker, as_of)
        # NaN / inf / <=0 与缺失同等对待（bool(nan) is True，不能靠真值判断）。
        # v0.45.104 删掉了这里的 `isinstance(vol_ann, bool)`：_lookup_vol_ann 只
        # 返回 float(row[0]) 或 None，生产上没有任何调用方传 vol_ann，这条永不触发。
        # 保留 `isinstance(..., (int, float))` 是另一件事——它挡的是下一行
        # math.isfinite 在非数字入参上直接 TypeError（vol_ann 是公开 kwarg）。
        if (not isinstance(vol_ann, (int, float))
                or not math.isfinite(vol_ann) or vol_ann <= 0):
            vol_ann = None
        if vol_ann is None:
            _log.warning("[仓位] %s @ %s 无可用 volatility_20d（≤%d 天内），"
                         "退回分档仓位", ticker, as_of or "?",
                         int(vt["vol_source_max_age_days"]))
            base_pct = _tier_size_pct(conf)
            note = "tier_fallback(no_vol)"
        else:
            raw_pct = float(vt["target_position_vol_pct"]) / float(vol_ann) * 100.0
            lo, hi = float(vt["size_pct_min"]), float(vt["size_pct_max"])
            clamped = min(max(raw_pct, lo), hi)
            base_pct = clamped * float(vt["conf_multiplier"].get(conf, 0.0))
            clamp_tag = ("" if clamped == raw_pct
                         else (",clamp_min" if clamped == lo else ",clamp_max"))
            note = f"vol_target(σ={vol_ann:.1f}%→{base_pct:.1f}%{clamp_tag})"
    elif mode == "tier":
        base_pct = _tier_size_pct(conf)
    else:
        raise ValueError(f"CONFIG['sizing_mode']={mode!r} 未知，"
                         f"只认 {' / '.join(repr(m) for m in _SIZING_MODES)}")

    mult = _size_multiplier(ticker, closed)
    size = nav * (base_pct / 100.0) * mult
    # 低方向置信（v0.22.0）：IV 偏高 + 共振未触发 + 分数模糊区间 → 仓位减半
    if low_conviction:
        size *= 0.5
    return size, note


def _open_position(
    snapshot: Dict,
    nav: float,
    as_of: str,
    ticker_ohlc: Dict[str, Dict],
    closed: List[Dict],
    market_fear_greed: Optional[Dict] = None,
) -> Optional[Position]:
    """用 as_of 日的 Close 作为入场价（成本模型里的滑点会再扣一次）"""
    ticker = snapshot["ticker"]
    direction = snapshot["direction"]
    conf = _infer_confidence(snapshot)
    low_conv = bool(snapshot.get("low_conviction", False))

    # v0.45.111：分数拿不到就不开仓，与下面 size_usd / entry_price 两道守卫同款
    # （非法输入 → return None，调用方 continue）。
    #
    # 原来写的是 `score=_snapshot_score(snapshot) or 0.0`，注释还辩解说"上游
    # _should_open 已保证分数存在，这里只是类型收口"。两点都站不住：
    #   1. **它是个会落盘的伪造值**。score 从 Position 传进 ClosedTrade（见
    #      _close_position），写进 closed_trades.jsonl，再被 ibkr_sync（导出给
    #      用户下单的 actions）、alpha_hive_mcp、chart_engine 读走。缺分记成
    #      0.0 不是"收口"，是往账本里写一个没人发生过的分数——而 0.0 在这套
    #      量表里还恰好是"最强看空"，是所有可能的谎话里最糟的一个。
    #   2. **"上游保证过"不是不检查的理由**，是 v0.45.3 那条判据的反面教材：
    #      问"这个默认值会不会让下游误以为掌握了信息"——会。真要依赖上游，
    #      就该在依赖断掉时炸掉或降级，而不是无声地编一个数。
    #
    # 选 return None 而不是 raise：本函数已有两道同形态守卫，调用方 run_for_date
    # 对 None 的处理（跳过该候选、当天继续）是现成且正确的；为一个上游已挡住的
    # 状态引入新的异常路径，收益不抵风险。
    score = _snapshot_score(snapshot)
    if score is None:
        _log.warning("[PaperPortfolio] %s %s composite_score 缺失或非有限值（%r）——"
                     "跳过开仓。正常情况下 _should_open 已经挡住，走到这里说明"
                     "两处守卫不同步了。", as_of, ticker, snapshot.get("composite_score"))
        return None

    size_usd, sizing_note = _compute_position_size(
        nav, conf, ticker, closed, low_conviction=low_conv, as_of=as_of)
    # v0.45.262：F&G 组合层敞口门——`enabled=False`（默认）时 fg_mult 恒为 1.0、
    # fg_note 恒为空串，size_usd/sizing_note 逐字节不变。乘数应用在校验**之前**，
    # 与下面 low_conviction 已经在 _compute_position_size 内部生效的顺序一致——
    # 校验的应当是"所有调整叠加后的最终仓位"，不是叠加前的中间值。
    fg_mult, fg_note = _fg_exposure_multiplier(direction, market_fear_greed)
    if fg_mult != 1.0:
        size_usd *= fg_mult
        sizing_note += fg_note
    # v0.45.852：按日期生效的规模缩放（`size_scale_schedule`）。同样乘在校验之前；没命中时逐字节不变。
    scale_mult, scale_note = _size_scale(as_of)
    if scale_mult != 1.0:
        size_usd *= scale_mult
        sizing_note += scale_note
    # v0.45.97：`size_usd <= 1` 挡不住 NaN（NaN 的任何比较都返回 False），
    # 于是 NaN 会一路走到 `shares = size_usd / entry_price` 变成 NaN 仓位。
    if not isinstance(size_usd, (int, float)) or not math.isfinite(size_usd) or size_usd <= 1:
        return None

    # 入场价：用 snapshot 的 entry_price 或当日 Close
    entry_price = float(snapshot.get("entry_price") or 0)
    if (not math.isfinite(entry_price) or entry_price <= 0) and as_of in ticker_ohlc:
        entry_price = ticker_ohlc[as_of]["Close"]
    # v0.45.97：同上，`<= 0` 放 NaN 过去
    if not math.isfinite(entry_price) or entry_price <= 0:
        return None

    # SL / TP 价位
    if "bull" in direction:
        sl = entry_price * (1 - CONFIG["sl_pct"] / 100.0)
        tp = entry_price * (1 + CONFIG["tp_pct"] / 100.0)
    else:  # bear
        sl = entry_price * (1 + CONFIG["sl_pct"] / 100.0)
        tp = entry_price * (1 - CONFIG["tp_pct"] / 100.0)

    shares = size_usd / entry_price

    # T+10 日期（自然日 +14 粗略覆盖 10 个交易日）
    entry_dt = datetime.strptime(as_of, "%Y-%m-%d")
    time_stop_dt = entry_dt + timedelta(days=14)

    # v0.45.111：复用上面已校验的 score。此处原有一次独立的 _snapshot_score 调用
    # 和一个 `else "N/A"` 分支——加了顶部守卫后该分支不可达，留着会让人以为
    # "缺分也能开仓、只是显示 N/A"，与实际行为相反，故一并删掉。
    rationale = f"score={score:.1f} · {conf}"
    if low_conv:
        rationale += " · ⚠️低置信-减半仓"
    if sizing_note:
        rationale += f" · {sizing_note}"

    return Position(
        ticker=ticker,
        direction="bullish" if "bull" in direction else "bearish",
        entry_date=as_of,
        entry_price=entry_price,
        sl_price=round(sl, 4),
        tp_price=round(tp, 4),
        shares=round(shares, 4),
        size_usd=round(size_usd, 2),
        time_stop_date=time_stop_dt.strftime("%Y-%m-%d"),
        confidence=conf,
        score=score,
        rationale=rationale,
        sizing=sizing_note,
    )


# ══════════════════════════════════════════════════════════════════════════════
# 拆股口径（v0.45.416）
# ══════════════════════════════════════════════════════════════════════════════
#
# 事故形状（生产至今没发生过：10-05 核过，08-01 起交易过的 30 个标的零拆股；03-01 起全部 52 个有快照 / 账本的
# 标的只有 CRWD 07-02 1 拆 4，组合从没持有过它）：Yahoo 在除权日把**全部**历史日线回溯复权
# （`auto_adjust=False` 照样——它只管股息不管拆股）。仓位的 entry / SL / TP 是开仓当时（复权前）的绝对价位，
# 而 Step 1 每天把 (entry_date, as_of] 的全部日线重扫一遍：拆股后第一次运行，1 拆 2 的复权价约为入场价一半 ⇒
# 多头入场次日「触发」止损（−7% 再扣成本）、空头「触发」止盈（+15%），出场日**倒填**到入场后第一天；
# `_mark_to_market` 也拿复权前的入场价对复权后的收盘。账本里会多一笔从没发生过的交易。
#
# 修法：仓位换到复权口径——shares × r、entry / SL / TP ÷ r（r = Yahoo「Stock Splits」列：2.0 = 1 拆 2，
# 0.1 = 10 并 1；除权日之前的日线被除以它），size_usd 不变；记进 `Position.split_adjustments`，同一除权日只换一次。
# shares 与 entry_price 不取整：两者之积不变（F&G 前瞻检验的自证键 `round(shares × entry_price, 2)` 跨调整不变）。
#
# 「口径变没变」由**这次拿到的日线自己**判：入场价 ÷ 入场日收盘。实测（10-05，账本 91 笔）两者最大只差 0.68%
# （入场价是收盘后的 CBOE 价，95 分位 0.12%），所以超出 `_SPLIT_BASIS_TOL` 即「这份日线不是入场时的口径」——
# 只有这时才去问 Yahoo 拆股记录（要的是精确比例与除权日）。理由：
#   ① 生产与回放结果一致：判据只看喂进来的日线。F&G 前瞻检验的回放行情库（v0.45.415 时点数据）给第 d 个
#     重放日的就是 Yahoo 第 d 天给生产的日线 ⇒ 两边在同一天、因同一份日线做同一个决定。单看拆股记录不行：
#     Yahoo 已记拆股、日线还没复权（或反过来）时，记录与日线口径不一致，照记录换会在另一个方向造假交易。
#   ② 时点安全：只换除权日 ∈ (entry_date, as_of] 的拆股。拆股记录是**查询当天** Yahoo 的全部记录（回放时含
#     as_of 之后的拆股），过滤在这里；未来拆股只用来给「这份日线是事后复权的」一个诊断名（`future_split`）。
#   ③ 不多打网络：没有拆股时一次请求都不加（Step 11 给 F&G 的 45s 预算不受影响）；拆股后每个
#     (标的, 入场日) 每进程每天**成功**至多一次（`_SPLIT_EVENTS_CACHE`）。失败不缓存——回放里取不到会在之后每个
#     重放日（A / B / 逐日重锚各一遍）再试，且回放判 `lookup_failed` 而生产当天取到了 ⇒ 两边分叉、F&G 自证会掉
#     （看得见，不静默；拆股跨仓本就罕见）。拆股记录不经回放窗口 / 行情库：它是查询当天的全部记录，时点靠下面的过滤。
#
# 判不了 ⇒ **这一天不碰这个仓位**（不查出场、按入场价估值、记 ERROR、run_for_date 返回 `split_unresolved`、
# 当天净值行带 `split_unresolved`、组合卡片标「口径待核」），下一次运行重判——宁可晚一天出场，不往账本里写
# 假交易（`_check_exit` 每天重扫全段，推迟的出场在自愈那天按原日期、原价位补记）。几种：拆股记录取不到
# （`lookup_failed`）、有拆股但比例对不上日线（`ratio_mismatch`）、只有 as_of 之后的拆股对得上（`future_split`：
# 这份日线不是时点数据——生产不会遇到，非时点回放如 `--rehearse` 会）、入场日那根日线缺失且确有待换的拆股
# （`no_entry_bar`）、对不上 ≥ `_SPLIT_UNEXPLAINED_TOL` 而 Yahoo 没有能解释它的拆股（`unexplained`：Yahoo 已复权、
# 记录还没跟上，或入场价坏了——后者**不会自愈**，每天 ERROR 直到有人修入场价）、拆股逻辑本身抛了意外异常
# （`error`，由 run_for_date 兜住，只影响这一个仓位）。对不上但不到那么多、且 Yahoo 确认没有拆股 ⇒ 不是口径问题，
# 照常（WARNING）——入场价偶尔是前一日收盘，一天的涨跌不该让仓位永远冻住。
#
# ⚠️ 已知不覆盖：同一份日线里一部分复权、一部分没复权（Yahoo 漏复权的形状）——入场日那根仍是旧口径，
# 判据看不出来。真实日线上没见过；回放行情库在除权当天 Step 11 的确会给出这种混合视图，但只给「重放日 =
# 除权日」那一天，而 Step 11 的重放窗口是 [FORWARD_START, 今天)，除权日要到次日（行情库已确认修订、
# 按生效日给复权后的版本）才被重放。

#: 入场价与入场日收盘的容差（相对）。超出才去查拆股；拆股比例与观测比的匹配也用它。
_SPLIT_BASIS_TOL = 0.03
_SPLIT_LOG_TOL = math.log1p(_SPLIT_BASIS_TOL)
#: 对不上这么多、Yahoo 却没有能解释它的拆股 ⇒ 判不了（`unexplained`）。在它与 `_SPLIT_BASIS_TOL` 之间的照常（WARNING）：
#: 入场价偶尔是前一日收盘（ScoutBee 价缺失时的回落），一天的涨跌不该冻住仓位。
_SPLIT_UNEXPLAINED_TOL = 0.25
_SPLIT_UNEXPLAINED_LOG = math.log1p(_SPLIT_UNEXPLAINED_TOL)
#: (ticker, start, 查询日 PDT) → [(除权日, 比例)]。只放成功结果；键带查询日，长驻进程跨天会重取。
_SPLIT_EVENTS_CACHE: Dict[Tuple[str, str, str], List[Tuple[str, float]]] = {}


def _fetch_split_events(ticker: str, start: str) -> Tuple[Optional[List[Tuple[str, float]]], str]:
    """Yahoo 记的拆股 `[(除权日, 比例)]`（除权日 ≥ start，到查询当天为止，**不按 as_of 过滤**）。失败 ⇒ `(None, 原因)`。

    用 `history(start=, actions=True)` 的「Stock Splits」列，不用 `Ticker.splits`：后者取数失败时返回空 Series，
    与「没有拆股」同形；这里空结果 / 缺列算失败，「有日线、列全是 0」才算「没有拆股」。
    """
    key = (ticker, start, pdt_today())
    if key in _SPLIT_EVENTS_CACHE:
        return _SPLIT_EVENTS_CACHE[key], ""
    # 解析也在 try 里：响应形状不对（索引不是日期等）同样是「取不到」，不许冲出去打断整个 run_for_date
    try:
        import yfinance as yf
        hist = yf.Ticker(ticker).history(start=start, auto_adjust=False, actions=True)
        if hist is None or len(hist) == 0:
            return None, "空结果"
        if "Stock Splits" not in hist.columns:
            return None, "响应没有 Stock Splits 列"
        events: List[Tuple[str, float]] = []
        for idx, v in hist["Stock Splits"].items():
            try:
                r = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(r) and r > 0 and r != 1.0:
                events.append((idx.strftime("%Y-%m-%d"), r))
    except Exception as e:  # noqa: BLE001 —— 由调用方记 ERROR / WARNING 并决定动作
        return None, f"{type(e).__name__}: {e}"
    events.sort()
    _SPLIT_EVENTS_CACHE[key] = events
    return events, ""


def _apply_split(pos: Position, ex_date: str, ratio: float, as_of: str) -> None:
    """把仓位就地换到除权日 `ex_date`、比例 `ratio` 之后的口径。size_usd 不变；shares × entry_price 不变（不取整）。"""
    pos.shares = pos.shares * ratio
    pos.entry_price = pos.entry_price / ratio
    pos.sl_price = round(pos.sl_price / ratio, 4)
    pos.tp_price = round(pos.tp_price / ratio, 4)
    pos.split_adjustments.append({"ex_date": ex_date, "ratio": ratio, "applied_as_of": as_of})


def _reconcile_split_basis(pos: Position, as_of: str, ohlc: Dict[str, Dict]) -> Dict:
    """让仓位与这份日线同一口径（见上方区块注释）。返回 `{"status": ...}`：

      · `ok`         ——口径一致（或 Yahoo 确认没有拆股），照常查出场；
      · `applied`    ——已就地换口径，`events` 为本次换的 `[(除权日, 比例)]`，照常查出场；
      · `unresolved` ——判不了，`reason` / `detail` 说明，调用方这一天不碰这个仓位。
    """
    entry = pos.entry_price
    if not (isinstance(entry, (int, float)) and math.isfinite(entry) and entry > 0):
        return {"status": "ok"}
    ref = ohlc.get(pos.entry_date)
    ref_close = ref.get("Close") if ref else None
    if isinstance(ref_close, (int, float)) and math.isfinite(ref_close) and ref_close > 0:
        obs = entry / ref_close
        if abs(math.log(obs)) <= _SPLIT_LOG_TOL:
            return {"status": "ok"}          # 绝大多数日子走这里：不打网络
    else:
        obs = None
        if not ohlc:
            return {"status": "ok"}          # 一根日线都没有：没有可比的，也没有能触发出场的
    events, err = _fetch_split_events(pos.ticker, pos.entry_date)
    if events is None:
        if obs is None:
            # 证据弱（只是缺入场日那根）：不能因为一次取数失败就冻住仓位
            _log.warning("[PaperPortfolio] %s %s 入场日 %s 没有日线、拆股记录也取不到（%s）——按口径未变照常处理",
                         as_of, pos.ticker, pos.entry_date, err)
            return {"status": "ok"}
        return {"status": "unresolved", "reason": "lookup_failed",
                "detail": f"入场价/入场日收盘={obs:.4f}，拆股记录取不到：{err}"}
    done = {a.get("ex_date") for a in pos.split_adjustments}
    pending = [(x, r) for x, r in events if pos.entry_date < x <= as_of and x not in done]
    future = [(x, r) for x, r in events if x > as_of]
    if obs is None:
        if not pending:
            return {"status": "ok"}
        return {"status": "unresolved", "reason": "no_entry_bar",
                "detail": f"有待换的拆股 {pending}，但入场日 {pos.entry_date} 没有日线、判不了这份日线的口径"}
    r_pending = math.prod(r for _, r in pending)

    def _fits(r: float) -> bool:
        return abs(math.log(obs) - math.log(r)) <= _SPLIT_LOG_TOL

    if pending and _fits(r_pending):
        for x, r in pending:
            _apply_split(pos, x, r, as_of)
        return {"status": "applied", "events": pending}
    if future and _fits(r_pending * math.prod(r for _, r in future)):
        return {"status": "unresolved", "reason": "future_split",
                "detail": f"入场价/入场日收盘={obs:.4f} 只对得上 as_of 之后的拆股 {future}——这份日线是事后复权的，"
                          "不是时点数据；只换除权日 ≤ as_of 的拆股"}
    if pending:
        return {"status": "unresolved", "reason": "ratio_mismatch",
                "detail": f"入场价/入场日收盘={obs:.4f}，待换拆股 {pending} 的比例积 {r_pending:g} 对不上"}
    if abs(math.log(obs)) >= _SPLIT_UNEXPLAINED_LOG:
        return {"status": "unresolved", "reason": "unexplained",
                "detail": f"入场价/入场日收盘={obs:.4f}，Yahoo 在 ({pos.entry_date}, {as_of}] 没有能解释它的拆股"
                          "——要么 Yahoo 已复权、拆股记录还没跟上，要么入场价本身坏了"}
    _log.warning("[PaperPortfolio] %s %s 入场价 %.4f 与入场日 %s 收盘 %.4f 差 %.1f%%，但 Yahoo 在 (%s, %s] 没有拆股"
                 "——不是口径问题，照常处理（入场价可能是陈旧报价）",
                 as_of, pos.ticker, entry, pos.entry_date, ref_close, (obs - 1) * 100, pos.entry_date, as_of)
    return {"status": "ok"}


def _check_exit(pos: Position, as_of: str, ohlc: Dict[str, Dict]) -> Optional[Tuple[str, float, str]]:
    """
    扫描 (entry_date, as_of] 区间的每日 OHLC，检查 SL/TP/TIME 触发。
    返回 (exit_reason, exit_price, exit_date) 或 None（仍持仓）。

    保守规则：同日同时触发 SL+TP → 先 SL（悲观）。
    """
    start = datetime.strptime(pos.entry_date, "%Y-%m-%d") + timedelta(days=1)
    end = datetime.strptime(as_of, "%Y-%m-%d")
    time_stop = datetime.strptime(pos.time_stop_date, "%Y-%m-%d")

    dates_in_range = sorted([d for d in ohlc.keys() if
                              start <= datetime.strptime(d, "%Y-%m-%d") <= end])

    for d in dates_in_range:
        bar = ohlc[d]
        lo, hi = bar["Low"], bar["High"]
        dt = datetime.strptime(d, "%Y-%m-%d")

        if pos.direction == "bullish":
            hit_sl = lo <= pos.sl_price
            hit_tp = hi >= pos.tp_price
            if hit_sl and hit_tp:
                return ("SL", pos.sl_price, d)     # 保守
            if hit_sl:
                return ("SL", pos.sl_price, d)
            if hit_tp:
                return ("TP", pos.tp_price, d)
        else:  # bearish
            hit_sl = hi >= pos.sl_price
            hit_tp = lo <= pos.tp_price
            if hit_sl and hit_tp:
                return ("SL", pos.sl_price, d)
            if hit_sl:
                return ("SL", pos.sl_price, d)
            if hit_tp:
                return ("TP", pos.tp_price, d)

        # 时间止损：持仓到 T+10 日，无论方向强平
        if dt >= time_stop:
            return ("TIME", bar["Close"], d)

    return None


def _close_position(pos: Position, exit_reason: str, exit_price: float, exit_date: str) -> Tuple[ClosedTrade, float]:
    """平仓，返回 (ClosedTrade, pnl_usd)"""
    if pos.direction == "bullish":
        gross_pct = (exit_price - pos.entry_price) / pos.entry_price * 100.0
    else:
        gross_pct = (pos.entry_price - exit_price) / pos.entry_price * 100.0

    holding_days = (datetime.strptime(exit_date, "%Y-%m-%d") -
                    datetime.strptime(pos.entry_date, "%Y-%m-%d")).days
    holding_days = max(1, holding_days)

    # 成本：SL/TIME 触发时出场滑点额外加（默认 10bp/边；SL 触发加到 20bp/边 = 止损穿透溢价）
    # ⚠️ override_slippage_bps 传的是"单边 bp"，apply_costs 内部 ×2 变双边
    extra_slip = 20.0 if exit_reason == "SL" else None
    cost_res = apply_costs(gross_pct, pos.direction, pos.ticker, holding_days,
                           override_slippage_bps=extra_slip)
    net_pct = cost_res["net_return_pct"]
    pnl_usd = pos.size_usd * (net_pct / 100.0)

    trade = ClosedTrade(
        ticker=pos.ticker,
        direction=pos.direction,
        entry_date=pos.entry_date,
        entry_price=pos.entry_price,
        exit_date=exit_date,
        exit_price=round(exit_price, 4),
        holding_days=holding_days,
        shares=pos.shares,
        gross_return_pct=round(gross_pct, 4),
        net_return_pct=round(net_pct, 4),
        cost_pct=cost_res["cost_pct"],
        pnl_usd=round(pnl_usd, 2),
        exit_reason=exit_reason,
        confidence=pos.confidence,
        score=pos.score,
        split_adjustments=[dict(a) for a in pos.split_adjustments],
    )
    # v0.40.0 (D): 三重屏障标签回流——SL/TP/TIME 出场结果写入 pheromone.db，
    # 为未来 meta-labeling（用屏障结果训练"该不该信/该下多大"）攒数据。
    # 本期只写不读：ML 训练启用需 ≥100 笔样本（当前 ~25 笔）。失败不影响平仓。
    # run_replay 沙盒回放不回写（_REPLAY_MODE 守卫，防实验数据污染生产表）。
    if not _REPLAY_MODE:
        try:
            _record_barrier_outcome(trade)
        except Exception as _e_bo:
            import logging as _lg
            _lg.getLogger("alpha_hive").debug("barrier_outcome 回写失败(非致命): %s", _e_bo)
    return trade, pnl_usd


# v0.40.0: 回放模式标志——run_replay 期间为 True，屏障结果不回写生产 DB
_REPLAY_MODE = False


def _record_barrier_outcome(trade: "ClosedTrade") -> None:
    """把三重屏障出场结果幂等写入 pheromone.db 的 barrier_outcomes 表。"""
    import sqlite3
    db_path = _pheromone_db_path()
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS barrier_outcomes (
                ticker TEXT NOT NULL,
                entry_date TEXT NOT NULL,
                direction TEXT,
                exit_date TEXT,
                exit_reason TEXT,      -- SL / TP / TIME
                net_return_pct REAL,
                holding_days INTEGER,
                score REAL,
                confidence TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (ticker, entry_date)
            )
        """)
        con.execute("""
            INSERT INTO barrier_outcomes
                (ticker, entry_date, direction, exit_date, exit_reason,
                 net_return_pct, holding_days, score, confidence)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ticker, entry_date) DO UPDATE SET
                exit_date=excluded.exit_date,
                exit_reason=excluded.exit_reason,
                net_return_pct=excluded.net_return_pct,
                holding_days=excluded.holding_days
        """, (trade.ticker, trade.entry_date, trade.direction, trade.exit_date,
              trade.exit_reason, trade.net_return_pct, trade.holding_days,
              trade.score, trade.confidence))
        con.commit()
    finally:
        con.close()


def _mark_to_market(positions: List[Position], as_of: str,
                    split_unresolved: Optional[Dict[Tuple[str, str], str]] = None) -> Tuple[float, List[Dict]]:
    """计算当前持仓 mark-to-market 未实现损益

    `split_unresolved`（v0.45.416）：`{(ticker, entry_date): reason}`——拆股口径判不了的仓位按入场价估值（未实现
    盈亏记 0、明细带 `split_unresolved`），不拿可能是另一口径的收盘去比入场价（1 拆 2 会凭空 −50%）。
    """
    split_unresolved = split_unresolved or {}
    unrealized = 0.0
    details = []
    for pos in positions:
        _unresolved = split_unresolved.get((pos.ticker, pos.entry_date))
        ohlc = {} if _unresolved else _fetch_ohlc(
            pos.ticker, pos.entry_date,
            (datetime.strptime(as_of, "%Y-%m-%d") + timedelta(days=_EXIT_OHLC_LOOKAHEAD_DAYS)).strftime("%Y-%m-%d"))
        cur_price = pos.entry_price
        if as_of in ohlc:
            cur_price = ohlc[as_of]["Close"]
        elif ohlc:
            # 回退到最近一日
            latest = max(ohlc.keys())
            cur_price = ohlc[latest]["Close"]

        if pos.direction == "bullish":
            u_pct = (cur_price - pos.entry_price) / pos.entry_price * 100.0
        else:
            u_pct = (pos.entry_price - cur_price) / pos.entry_price * 100.0
        u_usd = pos.size_usd * (u_pct / 100.0)
        unrealized += u_usd
        row = {
            "ticker": pos.ticker,
            "direction": pos.direction,
            "entry_price": pos.entry_price,
            "current_price": round(cur_price, 2),
            "unreal_pct": round(u_pct, 2),
            "unreal_usd": round(u_usd, 2),
            "sl_price": pos.sl_price,
            "tp_price": pos.tp_price,
            "size_usd": pos.size_usd,
        }
        if _unresolved:
            row["split_unresolved"] = _unresolved
        details.append(row)
    return unrealized, details


# ══════════════════════════════════════════════════════════════════════════════
# 主入口：run_daily（单日回放）/ bootstrap_from_history（首次启动）
# ══════════════════════════════════════════════════════════════════════════════

def _load_snapshots_for_date(date_str: str) -> List[Dict]:
    """读取指定日期所有 ticker snapshot"""
    out = []
    for f in SNAPSHOT_DIR.glob(f"*_{date_str}.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            out.append(d)
        except Exception:
            continue
    return out


def _all_snapshot_dates() -> List[str]:
    dates = set()
    for f in SNAPSHOT_DIR.glob("*_*.json"):
        parts = f.stem.split("_")
        if len(parts) >= 2:
            dates.add(parts[-1])
    return sorted(dates)


_LAST_RUN: Optional[Dict] = None


def run_stats() -> Optional[Dict]:
    """本进程最近一次 `run_for_date` 的结局（v0.45.448）：{"as_of", "ok", "error"}。
    `scan_timing.counters()["paper_portfolio"]` 读它 → status.json → alert_manager（error ⇒ P2）。
    本进程没跑过 ⇒ None：None 是「没测到」，不是「跑过没事」。"""
    return dict(_LAST_RUN) if _LAST_RUN is not None else None


def run_for_date(as_of: str, verbose: bool = False,
                 market_fear_greed: Optional[Dict] = None) -> Dict:
    """见 `_run_for_date`。v0.45.448：
    - 整轮读-改-写持 `paper_portfolio_state/` 目录锁（`ledger_io.locked`）——手动补跑与定时扫描撞上时，后到者等前者
      写完再读持仓 / 现金，不会拿旧快照开平仓、再把对方的记录覆盖掉；
    - 结局记进 `run_stats()`：此前日报把这里的任何异常当「非致命」吞成一行 WARNING，**组合整轮没跑也不红**。"""
    global _LAST_RUN, _OHLC_RUN_OUTCOMES
    _prev_outcomes, _OHLC_RUN_OUTCOMES = _OHLC_RUN_OUTCOMES, {}   # v0.45.509：本轮日线取数结局
    try:
        with ledger_io.locked(POSITIONS_FILE.parent):
            res = _run_for_date(as_of, verbose=verbose, market_fear_greed=market_fear_greed)
    except Exception as exc:  # noqa: BLE001 - 记下来、原样抛：调用方的处理不变
        _LAST_RUN = {"as_of": as_of, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        raise
    finally:
        _OHLC_RUN_OUTCOMES = _prev_outcomes
    _LAST_RUN = {"as_of": as_of, "ok": True, "error": None}
    if res.get("skipped"):   # v0.45.535：整天跳过 ⇒ status.json ⇒ alert_manager P2（成功时形状不变）
        _LAST_RUN.update(skipped=res["skipped"], ohlc_unavailable=list(res.get("ohlc_unavailable") or []))
    return res


# v0.45.858：整天跳过后的补跑（编排器 Step 6a 在**新进程**里调；新进程才带得上重探后的代理环境）。
# 退出码（CLI `run --retry-skipped`）：0 = 无事可做 / 已补上；10 = 还没写进去（check-only 的「需要补」，或补跑时仍整天跳过）；
# 11 = 拒绝（账本已跑过更晚的日期）；12 = 那天没有扫描快照（没扫描就不该有净值行）；
# 13 = （仅 --require-scan-skip）扫描自己没报「整天跳过」——Step 2 可能没跑到纸面组合，快照可能只落一半，不补。
RETRY_EXIT_CODES = {"already_done": 0, "recovered": 0, "needs_retry": 10, "still_skipped": 10,
                    "refused_later_run": 11, "no_scan_data": 12, "scan_not_skipped": 13}


def _scan_reported_skip(as_of: str) -> bool:
    """扫描进程自己落盘的 scan_timing.json 是不是**这一天**、并且 `counters.paper_portfolio.skipped` 有值。
    编排器补跑只在它为真时动手：「没有净值行 + 有扫描快照」还包括 Step 2 中途死掉 / 超时、根本没跑到纸面组合的日子——
    那种日子快照可能只落了一半，用它开仓是没人批准过的动作。读不出 / 日期不对 / 没这一项 ⇒ False（不补）。"""
    try:
        import scan_timing
        snap = json.loads(Path(scan_timing.default_path()).read_text(encoding="utf-8"))
        pp_c = (snap.get("counters") or {}).get("paper_portfolio")
        return snap.get("date") == as_of and isinstance(pp_c, dict) and bool(pp_c.get("skipped"))
    except Exception:  # noqa: BLE001 - 判不了就不补，调用方会按 scan_not_skipped 报出来
        return False


def retry_skipped(as_of: str, check_only: bool = False, verbose: bool = False,
                  require_scan_skip: bool = False) -> Dict:
    """`as_of` 这天组合若被整天跳过（没有净值行），就按原逻辑再跑一次；其余情形一律不动账本。

    为什么只补「最新一天」：跳过日什么都没写（不开仓、不写净值 / 持仓 / meta），补跑 = 把同一天按原逻辑再跑一遍，入场价仍是
    `as_of` 当天收盘（不是补跑时刻的价）。但**账本已经跑过更晚的日期**（`meta.last_run_date > as_of`）时补一个更早的日期，
    持仓 / 现金 / 出场顺序都会错位 ⇒ 拒绝（11），不是静默跳过。
    判「已补上」只看账本里有没有这一天的净值行，不看调用方的退出码。
    ⚠️ 检查与 `run_for_date` 不在同一把锁里：编排器一天只有一个写者按序调它，这里不假装能防并发手动跑——
    同日重跑本身幂等（净值行去重），最坏是白跑一轮。"""
    if any(e.get("date") == as_of for e in _load_jsonl(EQUITY_FILE)):
        return {"outcome": "already_done", "as_of": as_of}
    last = _load_meta().get("last_run_date")
    if last and str(last) > as_of:
        return {"outcome": "refused_later_run", "as_of": as_of, "last_run_date": str(last)}
    if not _load_snapshots_for_date(as_of):
        return {"outcome": "no_scan_data", "as_of": as_of}
    if require_scan_skip and not _scan_reported_skip(as_of):
        return {"outcome": "scan_not_skipped", "as_of": as_of}
    if check_only:
        return {"outcome": "needs_retry", "as_of": as_of}
    res = run_for_date(as_of, verbose=verbose)
    if res.get("skipped"):
        return {"outcome": "still_skipped", "as_of": as_of, "skipped": res["skipped"],
                "ohlc_unavailable": list(res.get("ohlc_unavailable") or [])}
    return {"outcome": "recovered", "as_of": as_of, "nav": res.get("nav")}


def _ohlc_run_gaps() -> Tuple[List[str], List[str]]:
    """本轮（`run_for_date` 内）日线取数：（一次都没取到的标的，取到过也失败过的标的），各自排序。"""
    out = _OHLC_RUN_OUTCOMES or {}
    return (sorted(t for t, (ok, bad) in out.items() if bad and not ok),
            sorted(t for t, (ok, bad) in out.items() if bad and ok))


def _run_for_date(as_of: str, verbose: bool = False,
                  market_fear_greed: Optional[Dict] = None) -> Dict:
    """
    执行指定日期的 paper portfolio 操作：
    1. 扫描现有仓位 → 检查 SL/TP/TIME 触发 → 平仓
    2. 读取当日符合条件的报告 → 开新仓
    3. 更新 equity curve

    Args:
        market_fear_greed: v0.45.262。`{"value": float, "is_cnn": bool}` 或 `None`——
            当天的 F&G 读数，供 `fg_exposure_gate` 用（默认关闭，见 CONFIG）。
            显式传入供测试/`experiments/fg_exposure_gate_forward_test.py` 的确定性重放使用；
            不传（`None`）则按 `as_of` 是不是今天，走实时读数或历史归档查询——见下方解析逻辑。
    """
    # v0.45.104：模式名打错必须**当天**就炸，不能等到"今天恰好有候选要开仓"。
    # _compute_position_size 里的 ValueError 只在 _open_position 路径上抛，
    # 没有合格候选的日子会一路静默跑完（照常写 equity），一份错配置可以潜伏好几天。
    _mode = CONFIG.get("sizing_mode", "tier")
    if _mode not in _SIZING_MODES:
        raise ValueError(f"CONFIG['sizing_mode']={_mode!r} 未知，"
                         f"只认 {' / '.join(repr(m) for m in _SIZING_MODES)}")
    _validate_size_scale_schedule()   # v0.45.852：同理，写坏的缩放表当天就炸

    # v0.45.262：F&G 是当天全池同一个常数，一天只解析一次，不逐标的重复查询。
    # 今天 → 实时读数（复用 BuzzBee 已经在用的 fear_greed.get_fear_greed()，走它自己的
    # 1 小时缓存，不新增网络路径）；过去日期（bootstrap/run_replay）→ 查 signal_archive
    # 历史归档。任何一步失败都按"今天没有 F&G 读数"处理，不是本函数的关键路径。
    # ⚠️ `run_replay` 内部调用本函数不传这个参数——如果传给它的 `dates` 恰好含"今天"
    # （正常用法只回放过去日期，不会踩到），那一天会读到**当次调用时刻**的实时值，
    # 不是确定性的历史快照。已知边界，不在本次范围内加保护。
    if market_fear_greed is None:
        try:
            if as_of == pdt_today():
                from fear_greed import get_fear_greed
                _fg = get_fear_greed()
                if _fg.get("is_real_data"):
                    market_fear_greed = {"value": _fg["value"], "is_cnn": _fg.get("source") == "cnn"}
            else:
                market_fear_greed = _lookup_market_fear_greed(as_of)
        except Exception as _e_fg:
            _log.warning("[PaperPortfolio] %s F&G 读取失败，按当天无读数处理：%s", as_of, _e_fg)

    meta = _load_meta()
    positions = [Position(**p) for p in _load_jsonl(POSITIONS_FILE)]
    closed = _load_jsonl(CLOSED_FILE)
    cash = float(meta["cash"])

    # ── Step 1: 检查现有仓位是否触发出场 ──
    # v0.45.544：「持仓全断」的判定对象必须是**进 Step 1 之前**的全部持仓（535 原实现在 Step 1 之后取 `positions`，
    # 已平掉的仓位不在其中 ⇒ A 取到日线并平仓、B / C 取不到 ⇒ 判「全断」整天跳过，但 A 的平仓记录已写进
    # closed_trades、持仓与现金没写 ⇒ 下次运行 A 再平一次，重复记账）。
    _held_at_start = sorted({p.ticker for p in positions})
    _closed_before = len(closed)
    remaining = []
    pnl_today = 0.0
    split_adjusted: List[Dict] = []
    split_unresolved: List[Dict] = []
    for pos in positions:
        # 拉包含 as_of 的 OHLC 段
        ohlc = _fetch_ohlc(pos.ticker, pos.entry_date,
                           (datetime.strptime(as_of, "%Y-%m-%d") + timedelta(days=_EXIT_OHLC_LOOKAHEAD_DAYS)).strftime("%Y-%m-%d"))
        # v0.45.416：先让仓位与这份日线同一口径（拆股），再按绝对价位查出场——见「拆股口径」区块注释。
        # 意外异常只让**这个仓位**今天判不了（照样 ERROR + split_unresolved），不许打断整个 run_for_date：
        # 那会让当天所有仓位都不出场、不开仓、不记净值，而日报钩子只记一条 WARNING。
        try:
            basis = _reconcile_split_basis(pos, as_of, ohlc)
        except Exception as _e_split:  # noqa: BLE001 —— 下一行起照「判不了」处理，四处看得见
            basis = {"status": "unresolved", "reason": "error",
                     "detail": f"{type(_e_split).__name__}: {_e_split}"}
        if basis["status"] == "applied":
            for x, r in basis["events"]:
                split_adjusted.append({"ticker": pos.ticker, "entry_date": pos.entry_date, "ex_date": x, "ratio": r})
                _log.warning("[PaperPortfolio] %s %s 拆股（除权日 %s，比例 %g）——仓位换到复权口径：shares ×%g，"
                             "entry/SL/TP ÷%g（现 entry=%.4f SL=%.4f TP=%.4f），size_usd 不变",
                             as_of, pos.ticker, x, r, r, r, pos.entry_price, pos.sl_price, pos.tp_price)
        elif basis["status"] == "unresolved":
            split_unresolved.append({"ticker": pos.ticker, "entry_date": pos.entry_date,
                                     "reason": basis["reason"], "detail": basis["detail"]})
            _log.error("[PaperPortfolio] %s %s（入场 %s）拆股口径判不了（%s）：%s——今天不查出场、按入场价估值，"
                       "下次运行重判", as_of, pos.ticker, pos.entry_date, basis["reason"], basis["detail"])
            remaining.append(pos)
            continue
        exit_check = _check_exit(pos, as_of, ohlc)
        if exit_check:
            reason, ex_price, ex_date = exit_check
            trade, pnl = _close_position(pos, reason, ex_price, ex_date)
            _append_jsonl(CLOSED_FILE, trade.to_dict())
            cash += pos.size_usd + pnl   # 归还本金 + 净损益
            pnl_today += pnl
            closed.append(trade.to_dict())
            if verbose:
                print(f"  ← {reason} {pos.ticker} {pos.direction}  ${pos.entry_price:.2f}→${ex_price:.2f}  PnL ${pnl:+.2f}")
        else:
            remaining.append(pos)
    positions = remaining

    # ── v0.45.535：持仓日线全断 ⇒ 整天跳过（用户 2026-10-19 定）──
    # 10-14：生产 `_fetch_ohlc` 全被限流 ⇒ 0 出场、持仓按入场价估值，新仓却照开、按没扣掉当天出场的净值定额
    # （4 笔金额偏高 0.88%，次日才补出场）。判不了出场的那天，开仓的仓位基数也是错的 ⇒ 什么都不写：不开仓、不写净值行 /
    # 持仓 / meta（账本逐字节不动），下一次运行照常从 (entry_date, as_of] 补查出场。没有持仓时基数就是现金，不跳。
    # 只看持仓（Step 1 是唯一先于开仓的取数）；部分持仓取不到照旧走 `ohlc_unavailable` 标记。
    # 例外：`replay_ohlc_mask` 正在复刻的历史故障日（09-24 / 09-25 / 10-14，早于本规则）照旧——否则 F&G 自证拿新规则去
    # 比当时没有这条规则的生产，必然对不上。规则生效后的全断日生产不写净值行 ⇒ 自证本来就不重放它。
    _held = _held_at_start
    # 第二道保险：Step 1 已经写过平仓记录（`_append_jsonl(CLOSED_FILE)`）就绝不跳过——跳过只在「什么都还没写」时成立
    if _held_ohlc_outage(_held) and not _masked_replay_day() and len(closed) == _closed_before:
        (_log.info if _REPLAY_MODE else _log.error)(
            "[PaperPortfolio] %s 持仓 %d 只的日线一次都没取到（%s）——判不了出场、仓位基数不可信，整天跳过："
            "不开仓、不写净值 / 持仓 / meta，下次运行补查出场", as_of, len(_held), "、".join(_held))
        return {"as_of": as_of, "skipped": "ohlc_unavailable", "ohlc_unavailable": _held, "nav": None,
                "opened_today": 0, "positions": [], "realized_pnl_today": 0.0, "equity_snapshot": None,
                "split_adjusted": [], "split_unresolved": [], "ohlc_partial": []}

    # ── Step 2: 开新仓 ──
    snapshots = _load_snapshots_for_date(as_of)
    existing_tix = {p.ticker for p in positions}
    nav_for_sizing = cash + sum(p.size_usd for p in positions)  # 简化：用 cost basis 做 NAV
    # v0.45.97：纵深防御。上面三处已堵住已知的 NaN 来源，但只要 cash 或任何
    # 一条 size_usd 再次变成非有限值，这里就会静默地把 NaN 传给每一个新仓。
    # 宁可当天不开仓并大声报错，也不要写出 NaN 仓位——NaN 一旦落盘，
    # 之后每一天的 NAV 都继承它，且无法从状态文件反推出原始数值。
    if not math.isfinite(nav_for_sizing):
        _log.error("[PaperPortfolio] %s NAV 非有限值（cash=%r，持仓 %d 条）——"
                   "本日不开新仓。请检查 closed_trades.jsonl 最近是否有 NaN 出场价。",
                   as_of, cash, len(positions))
        snapshots = []

    # 先按 score 排序，保证高分优先吃到资金（v0.45.109：中心由两闸中点导出）
    _sort_candidates(snapshots)

    opened_count = 0
    for snap in snapshots:
        if len(positions) >= CONFIG["max_positions"]:
            break
        deployed = sum(p.size_usd for p in positions)
        if deployed / nav_for_sizing * 100 >= CONFIG["max_deployed_pct"]:
            break

        ok, reason = _should_open(snap, existing_tix, as_of=as_of)
        if not ok:
            continue

        ticker = snap["ticker"]
        ohlc = _fetch_ohlc(ticker, as_of,
                           (datetime.strptime(as_of, "%Y-%m-%d") + timedelta(days=_ENTRY_OHLC_LOOKAHEAD_DAYS)).strftime("%Y-%m-%d"))
        new_pos = _open_position(snap, nav_for_sizing, as_of, ohlc, closed,
                                 market_fear_greed=market_fear_greed)
        if new_pos is None:
            continue
        if new_pos.size_usd > cash:
            continue  # 现金不足
        positions.append(new_pos)
        existing_tix.add(ticker)
        cash -= new_pos.size_usd
        opened_count += 1
        if verbose:
            print(f"  → 开仓 {ticker} {new_pos.direction}  ${new_pos.entry_price:.2f}  size=${new_pos.size_usd:.0f} ({new_pos.confidence})")

    # ── Step 3: mark-to-market + 快照 ──
    unreal_usd, pos_details = _mark_to_market(
        positions, as_of, {(u["ticker"], u["entry_date"]): u["reason"] for u in split_unresolved})
    deployed_usd = sum(p.size_usd for p in positions)
    nav = cash + deployed_usd + unreal_usd

    equity_snapshot = {
        "date": as_of,
        "cash": round(cash, 2),
        "deployed": round(deployed_usd, 2),
        "unrealized": round(unreal_usd, 2),
        "nav": round(nav, 2),
        "positions_count": len(positions),
        "trades_closed_today": sum(1 for t in closed if t.get("exit_date") == as_of),
        "realized_pnl_today": round(pnl_today, 2),
    }
    # v0.45.416：这天有仓位拆股口径判不了 ⇒ 净值里它们按入场价估值。落进净值行，组合卡片据此标「口径待核」；
    # 没有时不写这个键（净值行逐字节同改动前）。
    if split_unresolved:
        equity_snapshot["split_unresolved"] = sorted(u["ticker"] for u in split_unresolved)
    # v0.45.509：这一轮有标的日线一次都没取到（每次请求都抛了）⇒ 它今天没查出场、按入场价估值、新仓（若是它）
    # 按入场价算——净值行带 `ohlc_unavailable`，F&G 敞口门自证据此按「那天它没有日线」重放；取到过又失败过的另记
    # `ohlc_partial`（自证不遮、只报）。都没有时不写（净值行逐字节同改动前）。
    ohlc_unavailable, ohlc_partial = _ohlc_run_gaps()
    if ohlc_unavailable:
        equity_snapshot["ohlc_unavailable"] = ohlc_unavailable
        # v0.45.535：重放里（含 F&G 自证按「没有日线」复刻历史故障日）只记 INFO——那是故意遮的，不是生产故障；
        # 打 ERROR 会让每天 Step 11 的日志里出现三条与当天无关的「故障」
        (_log.info if _REPLAY_MODE else _log.error)(
            "[PaperPortfolio] %s %d 个标的日线一次都没取到（%s）——它们今天没查出场、按入场价估值；"
            "净值行已记 ohlc_unavailable", as_of, len(ohlc_unavailable), "、".join(ohlc_unavailable))
    if ohlc_partial:
        equity_snapshot["ohlc_partial"] = ohlc_partial

    # 去重：同一天多次运行时只保留最新快照
    existing_equity = _load_jsonl(EQUITY_FILE)
    existing_equity = [e for e in existing_equity if e.get("date") != as_of]
    existing_equity.append(equity_snapshot)
    existing_equity.sort(key=lambda x: x["date"])
    _write_jsonl(EQUITY_FILE, existing_equity)

    # 保存仓位快照 + meta
    _write_jsonl(POSITIONS_FILE, [p.to_dict() for p in positions])
    meta["cash"] = cash
    meta["last_run_date"] = as_of
    # v0.40.2: 每次运行刷新 config_snapshot——此前只在 bootstrap 首次建 meta.json
    # 时写入一次，之后再没更新过，导致 v0.39.0 改参数后 meta.json 里的
    # config_snapshot 仍显示 3/9 的旧值（tp_pct=10/仓位×1/白名单=[NVDA]），
    # 纯记录展示字段，不影响实际交易（交易一直用模块内最新 CONFIG）。
    meta["config_snapshot"] = {k: (dict(v) if isinstance(v, dict) else v)
                                for k, v in CONFIG.items()}
    _save_meta(meta)

    return {
        "as_of": as_of,
        "nav": nav,
        "cash": cash,
        "positions": pos_details,
        "opened_today": opened_count,
        "realized_pnl_today": pnl_today,
        "equity_snapshot": equity_snapshot,
        # v0.45.416：今天换了口径的拆股 / 判不了口径的仓位（各 [] 表示没有）
        "split_adjusted": split_adjusted,
        "split_unresolved": split_unresolved,
        # v0.45.509：本轮日线一次都没取到 / 时有时无的标的（各 [] 表示没有）
        "ohlc_unavailable": ohlc_unavailable,
        "ohlc_partial": ohlc_partial,
    }


def bootstrap_from_history(verbose: bool = False) -> None:
    """首次启动：从 bootstrap_date 开始逐日回放所有历史 snapshot"""
    meta = _load_meta()
    if meta.get("last_run_date"):
        if verbose:
            print(f"Bootstrap 已完成到 {meta['last_run_date']}，跳过")
        return

    all_dates = _all_snapshot_dates()
    start = CONFIG["bootstrap_date"]
    all_dates = [d for d in all_dates if d >= start]
    if not all_dates:
        print(f"⚠️ 找不到 {start} 之后的 snapshot，跳过 bootstrap")
        return

    print(f"🔁 Bootstrap PaperPortfolio: {all_dates[0]} → {all_dates[-1]} ({len(all_dates)} 个交易日)")
    for d in all_dates:
        res = run_for_date(d, verbose=verbose)
        if verbose:
            if res.get("skipped"):   # v0.45.544
                print(f"   {d}  整天跳过（{res['skipped']}）")
            else:
                print(f"   {d}  NAV=${res['nav']:,.2f}  持仓={len(res['positions'])}  今日开仓={res['opened_today']}")


def run_replay(config_overrides: Dict, state_dir: Path,
               dates: Optional[List[str]] = None) -> Dict:
    """v0.38.2: 沙盒回放——在隔离状态目录 + 覆盖参数下重放历史 snapshot。

    绝不触碰生产状态（paper_portfolio_state/）：临时重绑模块级状态路径
    与 CONFIG 条目，try/finally 恢复。复用 run_for_date 全部逻辑，零行为改动。

    Args:
        config_overrides: 要覆盖的 CONFIG 键值（如 entry_score_bull /
            size_pct_by_tier / max_deployed_pct / tp_pct）。
            v0.45.100 起默认 sizing_mode="vol_target"；要复现 v0.39.0～v0.45.99
            的旧数字必须显式传 {"sizing_mode": "tier"}。
        state_dir: 沙盒状态目录（调用方负责唯一性；已存在则续跑）
        dates: 要回放的日期列表；None = 全部 snapshot 日期（含 bootstrap_date 过滤）

    Returns:
        {"equity": [...], "closed": [...], "final_nav": float, "config": dict}
    """
    global POSITIONS_FILE, CLOSED_FILE, EQUITY_FILE, META_FILE, _REPLAY_MODE, _REPLAY_AS_OF

    if dates is None:
        dates = [d for d in _all_snapshot_dates() if d >= CONFIG["bootstrap_date"]]

    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    _orig_paths = (POSITIONS_FILE, CLOSED_FILE, EQUITY_FILE, META_FILE)
    _orig_as_of = _REPLAY_AS_OF
    # v0.45.100：vol_target.conf_multiplier 是二层嵌套，一层 dict(v) 拷贝挡不住
    # 就地改内层的覆盖泄漏到生产 CONFIG——用 deepcopy 封死。
    _orig_config = copy.deepcopy(CONFIG)
    _REPLAY_MODE = True  # v0.40.0: 回放期间屏障结果不回写生产 pheromone.db
    # v0.45.104：σ 缓存是模块级的，`_VOL_ANN_CACHE.clear()` 此前在全模块里一次
    # 都没有出现过——同一进程里连跑多个沙盒（weekly_optimizer 的参数网格就是
    # 这么跑的）会互相串味：上一轮 vol_source_max_age_days 下查出的 None
    # 原样回给下一轮。进出各清一次，沙盒之间彻底隔开。
    _VOL_ANN_CACHE.clear()
    # v0.45.262：F&G 历史查询缓存同款风险——`experiments/fg_exposure_gate_forward_test.py`
    # 会在同一进程里连续跑"关闭门"/"开启门"两个沙盒 replay，键只有 (as_of, db)，
    # 不含 config_overrides，两次跑用的又是同一个 db_path，若不清就会把第一轮缓存的
    # 结果（其实与门开不开无关，纯粹是同一份数据）复用给第二轮——虽然值本身相同、
    # 不影响正确性，但会掩盖"F&G 查询确实被绕过缓存重新执行了"这件事，与
    # _VOL_ANN_CACHE 同一形状，一并清。
    _FG_LOOKUP_CACHE.clear()
    try:
        POSITIONS_FILE = state_dir / "positions.jsonl"
        CLOSED_FILE = state_dir / "closed_trades.jsonl"
        EQUITY_FILE = state_dir / "equity_curve.jsonl"
        META_FILE = state_dir / "meta.json"
        CONFIG.update(config_overrides)
        # 回放语义：白名单不参与（回放评估的是参数，不是标的选择历史）
        CONFIG["ticker_whitelist"] = config_overrides.get("ticker_whitelist", [])

        for d in dates:
            _REPLAY_AS_OF = d   # v0.45.415：回放窗口按它取日线版本（时点数据）；不开窗口时没人读
            run_for_date(d, verbose=False)

        equity = _load_jsonl(EQUITY_FILE)
        closed = _load_jsonl(CLOSED_FILE)
        return {
            "equity": equity,
            "closed": closed,
            "final_nav": equity[-1]["nav"] if equity else CONFIG["starting_capital"],
            "config": {k: (dict(v) if isinstance(v, dict) else v) for k, v in CONFIG.items()},
        }
    finally:
        POSITIONS_FILE, CLOSED_FILE, EQUITY_FILE, META_FILE = _orig_paths
        _REPLAY_AS_OF = _orig_as_of
        CONFIG.clear()
        CONFIG.update(_orig_config)
        _VOL_ANN_CACHE.clear()   # 沙盒里攒的 σ 不得漏进生产 run_for_date
        _FG_LOOKUP_CACHE.clear()
        _REPLAY_MODE = False


# ══════════════════════════════════════════════════════════════════════════════
# KPI 计算
# ══════════════════════════════════════════════════════════════════════════════

def compute_kpis(as_of: Optional[str] = None) -> Dict:
    eq = _load_jsonl(EQUITY_FILE)
    if not eq:
        return {"nav": CONFIG["starting_capital"], "total_return_pct": 0.0, "n_trades": 0}

    eq_sorted = sorted(eq, key=lambda x: x["date"])
    if as_of:
        eq_sorted = [e for e in eq_sorted if e["date"] <= as_of]
    if not eq_sorted:
        return {"nav": CONFIG["starting_capital"], "total_return_pct": 0.0, "n_trades": 0}

    latest = eq_sorted[-1]
    start_nav = CONFIG["starting_capital"]
    total_ret = (latest["nav"] - start_nav) / start_nav * 100

    # 日度回报序列
    daily_rets = []
    for i in range(1, len(eq_sorted)):
        prev = eq_sorted[i - 1]["nav"]
        cur = eq_sorted[i]["nav"]
        if prev > 0:
            daily_rets.append((cur - prev) / prev * 100.0)  # 百分比形式，匹配 sharpe_ratio 期望

    # Sharpe（按交易日 ~252/年）
    sharpe = sharpe_ratio(daily_rets, periods_per_year=252) if daily_rets else 0.0
    if sharpe is None:
        sharpe = 0.0

    # Max Drawdown
    peak = eq_sorted[0]["nav"]
    mdd = 0.0
    for e in eq_sorted:
        peak = max(peak, e["nav"])
        dd = (e["nav"] - peak) / peak * 100
        mdd = min(mdd, dd)

    # 胜率
    closed = _load_jsonl(CLOSED_FILE)
    if as_of:
        closed = [c for c in closed if c["exit_date"] <= as_of]
    wins = sum(1 for c in closed if c["pnl_usd"] > 0)
    total = len(closed)

    # SPY 基准对比
    spy_start_date = eq_sorted[0]["date"]
    spy_end_date = eq_sorted[-1]["date"]
    # v0.45.50：None 而非 0.0。spy_ret=0 会让下方 alpha_pct = total_ret - 0
    # = **组合收益本身**，读作「同期 SPY 零涨跌，全部收益都是超额 alpha」。
    # 与 portfolio_backtest 里已修的同形缺陷（v0.45.42）在另一条 KPI 链上。
    spy_ret = None
    try:
        spy_ohlc = _fetch_ohlc("SPY", spy_start_date,
                                (datetime.strptime(spy_end_date, "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d"))
        if spy_ohlc:
            _dates = sorted(spy_ohlc.keys())
            spy_start = spy_ohlc[_dates[0]]["Close"]
            spy_end = spy_ohlc[min(spy_end_date, _dates[-1])]["Close"] if spy_end_date in spy_ohlc else spy_ohlc[_dates[-1]]["Close"]
            spy_ret = (spy_end - spy_start) / spy_start * 100
    except Exception as _e_spy:
        _log.warning("compute_kpis: SPY 基准取数失败，spy_return_pct/alpha 置 None"
                     "（不以 0%% 冒充大盘零涨跌）：%s", _e_spy)
        spy_ret = None

    return {
        "nav": latest["nav"],
        "cash": latest["cash"],
        "deployed": latest["deployed"],
        "unrealized": latest["unrealized"],
        "total_return_pct": round(total_ret, 2),
        "spy_return_pct": (round(spy_ret, 2) if spy_ret is not None else None),
        "alpha_pct": (round(total_ret - spy_ret, 2) if spy_ret is not None else None),
        "sharpe": round(sharpe, 2),
        "max_drawdown_pct": round(mdd, 2),
        "win_rate_pct": round(wins / total * 100, 1) if total else 0.0,
        "trades_total": total,
        "trades_wins": wins,
        "positions_count": latest.get("positions_count", 0),
        "days_running": len(eq_sorted),
        "starting_date": eq_sorted[0]["date"],
        "latest_date": latest["date"],
    }


# ══════════════════════════════════════════════════════════════════════════════
# HTML 渲染
# ══════════════════════════════════════════════════════════════════════════════

def _render_sparkline_svg(nav_series: List[Tuple[str, float]], width: int = 320, height: int = 60) -> str:
    if len(nav_series) < 2:
        return ""
    vals = [v for _, v in nav_series]
    lo, hi = min(vals), max(vals)
    rng = hi - lo if hi > lo else 1
    pts = []
    for i, (_, v) in enumerate(nav_series):
        x = i / (len(nav_series) - 1) * width
        y = height - ((v - lo) / rng) * height
        pts.append(f"{x:.1f},{y:.1f}")
    color = "#10b981" if vals[-1] >= vals[0] else "#ef4444"
    path = "M" + " L".join(pts)
    return (f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            f'style="display:block;margin:8px 0;">'
            f'<path d="{path}" stroke="{color}" stroke-width="2" fill="none"/>'
            f'</svg>')


def _size_scale_rule_text() -> str:
    """卡片「规则」行的缩放说明（v0.45.852）：列出缩放表里的每一条；空表 ⇒ 空串。"""
    sched = _validate_size_scale_schedule()
    return "".join(f' · {e["from"]} 起新仓规模 ×{e["mult"]:g}' for e in sched)


def _sizing_rule_text() -> str:
    """组合卡片「规则」行里描述当前生效的仓位算法（v0.45.100；v0.45.852 起带规模缩放表）。"""
    return _sizing_base_rule_text() + _size_scale_rule_text()


def _sizing_base_rule_text() -> str:
    if CONFIG.get("sizing_mode", "tier") == "vol_target":
        vt = CONFIG["vol_target"]
        cm = vt["conf_multiplier"]
        # v0.45.104：曾写作「钳位 1.5–8.0% NAV」——那不是 NAV 边界。钳位作用在
        # 乘置信乘数**之前**的 target/σ 百分比上，mid 档（×0.6）实测只落
        # 0.90–4.8% NAV。卡片不能声称一个代码并不执行的区间。
        return (f'波动率目标仓位：单仓年化波动贡献 {vt["target_position_vol_pct"]}% NAV'
                f'（仓位 = 目标/σ₂₀，置信乘数前钳位 {vt["size_pct_min"]}–{vt["size_pct_max"]}%）'
                f' · 高置信 ×{cm["high"]} / 中置信 ×{cm["mid"]} · 无 σ 时退回分档')
    t = CONFIG["size_pct_by_tier"]
    return f'高置信 {t["high"]}% NAV / 中置信 {t["mid"]}%'


def render_portfolio_card() -> str:
    """渲染 $50k PaperPortfolio 卡片 HTML（插入到 CH0 或顶层）"""
    kpi = compute_kpis()
    positions = _load_jsonl(POSITIONS_FILE)
    closed = _load_jsonl(CLOSED_FILE)
    eq = _load_jsonl(EQUITY_FILE)

    if not eq:
        return (
            '<div style="margin:16px 0;padding:16px;background:var(--bg2);border-radius:10px;'
            'border:1px solid var(--border1);color:var(--text3);">'
            '📊 PaperPortfolio 尚未启动。运行 <code>python3 paper_portfolio.py bootstrap</code> 初始化。'
            '</div>'
        )

    # Sparkline
    nav_series = [(e["date"], e["nav"]) for e in sorted(eq, key=lambda x: x["date"])]
    sparkline = _render_sparkline_svg(nav_series)

    # KPI 色
    ret_col = "#10b981" if kpi["total_return_pct"] >= 0 else "#ef4444"
    # v0.45.50：alpha_pct 现在可为 None（SPY 基准不可得）
    _alpha_known = isinstance(kpi.get("alpha_pct"), (int, float))
    alpha_col = ("#6b7280" if not _alpha_known
                 else ("#10b981" if kpi["alpha_pct"] >= 0 else "#ef4444"))
    # ⚠️ 这两个必须**预先算好**：隐式字符串拼接链里放行内 if/else，
    # 三元会绑定到前面**整条链**而不是单个片段 —— 语法合法、静默出错。
    _spy_txt = (format(kpi["spy_return_pct"], "+.2f") + "%"
                if isinstance(kpi.get("spy_return_pct"), (int, float)) else "—")
    _alpha_txt = ("Alpha " + format(kpi["alpha_pct"], "+.2f") + "%"
                  if _alpha_known else "Alpha 不可用")

    # v0.45.104：降级可见性。Position.sizing 此前只落在 positions.jsonl 与
    # rationale 里，卡片一个字都不渲染——"降级必须可见"只对会去开 jsonl 的人
    # 成立。把退回分档的仓数摆到人真正会看的地方。
    _n_fb = sum(1 for p in positions
                if str(p.get("sizing", "")).startswith("tier_fallback"))
    _fallback_txt = (f'⚠️ 今日 {_n_fb}/{len(positions)} 仓退回分档（无可用 σ₂₀，'
                     f'按置信档位定仓）<br>' if _n_fb else '')
    # v0.45.416：最近一次运行里拆股口径判不了的仓位（run_for_date 写进净值行）。这些行的现价 / 浮盈不按日线算——
    # 日线可能是另一口径（1 拆 2 会凭空显示 −50%）；与净值里的处理一致（按入场价估值）。
    _split_unresolved = set(max(eq, key=lambda x: x["date"]).get("split_unresolved") or [])
    _fallback_txt += (f'⚠️ {"、".join(sorted(_split_unresolved))} 拆股口径待核（今天未查出场、按入场价估值，'
                      f'原因见日志 / run_for_date 返回的 split_unresolved）<br>' if _split_unresolved else '')

    # 持仓表格
    pos_rows = ""
    if positions:
        pos_details = []
        for p in positions:
            p_obj = Position(**p)
            if p_obj.ticker in _split_unresolved:
                pos_details.append((p_obj, None, None, None))
                continue
            ohlc = _fetch_ohlc(p_obj.ticker, p_obj.entry_date,
                                (datetime.strptime(kpi["latest_date"], "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d"))
            cur = p_obj.entry_price
            if kpi["latest_date"] in ohlc:
                cur = ohlc[kpi["latest_date"]]["Close"]
            elif ohlc:
                cur = ohlc[max(ohlc.keys())]["Close"]
            if p_obj.direction == "bullish":
                u_pct = (cur - p_obj.entry_price) / p_obj.entry_price * 100.0
            else:
                u_pct = (p_obj.entry_price - cur) / p_obj.entry_price * 100.0
            u_usd = p_obj.size_usd * (u_pct / 100.0)
            pos_details.append((p_obj, cur, u_pct, u_usd))

        for p_obj, cur, u_pct, u_usd in pos_details:
            dir_icon = "🟢" if p_obj.direction == "bullish" else "🔴"
            if cur is None:   # v0.45.416：拆股口径待核
                cur_cell = '⚠️ 口径待核'
                pnl_cell = '<td style="padding:4px 8px;text-align:right;color:var(--text3);">—</td>'
            else:
                pnl_col = "#10b981" if u_usd >= 0 else "#ef4444"
                cur_cell = f'${cur:.2f}'
                pnl_cell = (f'<td style="padding:4px 8px;text-align:right;color:{pnl_col};font-weight:600;">'
                            f'${u_usd:+.2f} ({u_pct:+.1f}%)</td>')
            pos_rows += (
                f'<tr>'
                f'<td style="padding:4px 8px;font-weight:600;">{p_obj.ticker}</td>'
                f'<td style="padding:4px 8px;">{dir_icon} {"Long" if p_obj.direction == "bullish" else "Short"}</td>'
                f'<td style="padding:4px 8px;text-align:right;">${p_obj.entry_price:.2f}</td>'
                f'<td style="padding:4px 8px;text-align:right;">{cur_cell}</td>'
                f'{pnl_cell}'
                f'<td style="padding:4px 8px;text-align:right;font-size:11px;color:var(--text3);">'
                f'${p_obj.sl_price:.2f} / ${p_obj.tp_price:.2f}</td>'
                f'<td style="padding:4px 8px;text-align:right;font-size:11px;color:var(--text3);">'
                f'{p_obj.entry_date}</td>'
                f'</tr>'
            )
    else:
        pos_rows = '<tr><td colspan="7" style="padding:10px;text-align:center;color:var(--text3);">当前无持仓</td></tr>'

    # 近 5 笔平仓
    closed_sorted = sorted(closed, key=lambda x: x["exit_date"], reverse=True)[:5]
    closed_rows = ""
    for t in closed_sorted:
        pnl_col = "#10b981" if t["pnl_usd"] >= 0 else "#ef4444"
        mark = "✅" if t["pnl_usd"] > 0 else ("❌" if t["pnl_usd"] < 0 else "➖")
        reason_label = {"TP": "止盈", "SL": "止损", "TIME": "T+10 强平"}.get(t["exit_reason"], t["exit_reason"])
        closed_rows += (
            f'<div style="padding:4px 0;font-size:12px;color:var(--text2);">'
            f'{mark} <strong>{t["ticker"]}</strong> '
            f'{"Long" if t["direction"] == "bullish" else "Short"} · {reason_label} · '
            f'${t["entry_price"]:.2f} → ${t["exit_price"]:.2f} · '
            f'<span style="color:{pnl_col};font-weight:600;">${t["pnl_usd"]:+.2f}</span> '
            f'({t["net_return_pct"]:+.1f}%) · '
            f'{t["holding_days"]}d'
            f'</div>'
        )

    deployed_pct = kpi["deployed"] / kpi["nav"] * 100 if kpi["nav"] > 0 else 0
    _closed_block = closed_rows if closed_rows else '<div style="font-size:12px;color:var(--text3);">暂无平仓记录</div>'

    return (
        '<div style="margin:16px 0;padding:20px;background:linear-gradient(135deg,rgba(34,197,94,0.06),rgba(16,185,129,0.03));'
        'border:1px solid rgba(34,197,94,0.3);border-radius:12px;">'

        # 标题行
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">'
        '<div style="font-size:14px;font-weight:700;color:#22c55e;letter-spacing:.05em;">'
        '📊 $50,000 策略模拟组合 · 透明账户</div>'
        f'<div style="font-size:10px;color:var(--text3);font-style:italic;">'
        f'自 {kpi["starting_date"]} · {kpi["days_running"]} 天 · v0.19.0</div>'
        '</div>'

        # 核心 KPI
        '<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:12px;">'
        f'<div><div style="font-size:11px;color:var(--text3);">组合净值</div>'
        f'<div style="font-size:20px;font-weight:700;color:var(--text1);">${kpi["nav"]:,.2f}</div>'
        f'<div style="font-size:12px;color:{ret_col};font-weight:600;">{kpi["total_return_pct"]:+.2f}%</div></div>'

        f'<div><div style="font-size:11px;color:var(--text3);">vs SPY</div>'
        f'<div style="font-size:20px;font-weight:700;color:var(--text1);">{_spy_txt}</div>'
        f'<div style="font-size:12px;color:{alpha_col};font-weight:600;">{_alpha_txt}</div></div>'

        f'<div><div style="font-size:11px;color:var(--text3);">Sharpe / MDD</div>'
        f'<div style="font-size:20px;font-weight:700;color:var(--text1);">{kpi["sharpe"]:.2f}</div>'
        f'<div style="font-size:12px;color:#ef4444;font-weight:600;">MDD {kpi["max_drawdown_pct"]:.1f}%</div></div>'

        f'<div><div style="font-size:11px;color:var(--text3);">胜率 / 仓位</div>'
        f'<div style="font-size:20px;font-weight:700;color:var(--text1);">{kpi["win_rate_pct"]:.1f}%</div>'
        f'<div style="font-size:12px;color:var(--text3);">'
        f'{kpi["trades_wins"]}/{kpi["trades_total"]} · 持 {kpi["positions_count"]}/{CONFIG["max_positions"]}</div></div>'
        '</div>'

        # Equity curve
        f'{sparkline}'

        # 资金利用
        f'<div style="font-size:11px;color:var(--text3);margin-bottom:12px;">'
        f'💰 现金 ${kpi["cash"]:,.2f} · 已部署 ${kpi["deployed"]:,.2f} ({deployed_pct:.1f}% NAV) · '
        f'未实现 ${kpi["unrealized"]:+,.2f}</div>'

        # 当前持仓
        '<div style="margin-bottom:12px;">'
        '<div style="font-size:11px;font-weight:700;color:var(--text3);margin-bottom:4px;">当前持仓</div>'
        '<table style="width:100%;font-size:12px;border-collapse:collapse;">'
        '<thead><tr style="border-bottom:1px solid var(--border2);color:var(--text3);">'
        '<th style="padding:4px 8px;text-align:left;">标的</th>'
        '<th style="padding:4px 8px;text-align:left;">方向</th>'
        '<th style="padding:4px 8px;text-align:right;">入场</th>'
        '<th style="padding:4px 8px;text-align:right;">当前</th>'
        '<th style="padding:4px 8px;text-align:right;">未实现</th>'
        '<th style="padding:4px 8px;text-align:right;">SL / TP</th>'
        '<th style="padding:4px 8px;text-align:right;">开仓日</th>'
        '</tr></thead>'
        f'<tbody>{pos_rows}</tbody></table>'
        '</div>'

        # 近 5 笔平仓
        '<div style="margin-bottom:8px;">'
        '<div style="font-size:11px;font-weight:700;color:var(--text3);margin-bottom:4px;">近 5 笔平仓</div>'
        f'{_closed_block}'
        '</div>'

        # 规则说明
        '<div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--border2);'
        'font-size:10px;color:var(--text3);line-height:1.6;">'
        f'{_fallback_txt}'
        f'⚙️ 规则：{_sizing_rule_text()} · '
        f'−{CONFIG["sl_pct"]}% SL / +{CONFIG["tp_pct"]}% TP / T+{CONFIG["time_stop_days"]} 强平 · '
        f'最大并行 {CONFIG["max_positions"]} 仓位 · 最大部署 {CONFIG["max_deployed_pct"]}% NAV<br>'
        '📎 含 trading_costs.py 成本（滑点 + 佣金 + 借券费）· 股票现货模拟 · 不含期权'
        '</div>'
        '</div>'
    )


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    p = argparse.ArgumentParser(description="Alpha Hive PaperPortfolio")
    p.add_argument("cmd", choices=["bootstrap", "run", "kpi", "card", "reset"],
                   help="bootstrap=回放历史 / run=跑单日 / kpi=打印KPI / card=渲染HTML / reset=清空")
    p.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--retry-skipped", action="store_true",
                   help="（仅 run）只在这天被整天跳过时补跑；有净值行 / 账本已跑过更晚日期 / 无扫描快照都不动账本。"
                        "退出码见 RETRY_EXIT_CODES")
    p.add_argument("--check-only", action="store_true", help="（配合 --retry-skipped）只判要不要补，不取数、不写")
    p.add_argument("--require-scan-skip", action="store_true",
                   help="（配合 --retry-skipped；编排器用）只在 scan_timing.json 里这天的 paper_portfolio 计数报了整天跳过时才补——"
                        "Step 2 中途死掉的日子快照可能只落一半，不能拿来开仓；手动补跑不带它")
    args = p.parse_args()

    if args.cmd == "reset":
        for f in [POSITIONS_FILE, CLOSED_FILE, EQUITY_FILE, META_FILE]:
            if f.exists():
                f.unlink()
        print("🗑  已清空 PaperPortfolio 状态")
        return

    if args.cmd == "bootstrap":
        bootstrap_from_history(verbose=args.verbose)
        kpi = compute_kpis()
        print(f"\n✅ Bootstrap 完成")
        print(f"   NAV:    ${kpi['nav']:,.2f}  ({kpi['total_return_pct']:+.2f}%)")
        if isinstance(kpi.get("alpha_pct"), (int, float)):
            print(f"   vs SPY: {kpi['spy_return_pct']:+.2f}%  Alpha: {kpi['alpha_pct']:+.2f}%")
        else:
            print("   vs SPY: 不可用（基准取数失败）  Alpha: 不可用")
        print(f"   胜率:   {kpi['win_rate_pct']:.1f}% ({kpi['trades_wins']}/{kpi['trades_total']})")
        print(f"   Sharpe: {kpi['sharpe']:.2f}  MDD: {kpi['max_drawdown_pct']:.1f}%")
        return

    if args.cmd == "run" and args.retry_skipped:
        import sys
        as_of = args.date or pdt_today()
        out = retry_skipped(as_of, check_only=args.check_only, verbose=args.verbose,
                            require_scan_skip=args.require_scan_skip)
        print(f"[retry-skipped] {as_of} → {out['outcome']}"
              + (f"（账本已跑到 {out['last_run_date']}）" if out.get("last_run_date") else "")
              + (f"（仍取不到：{'、'.join(out.get('ohlc_unavailable') or [])}）" if out["outcome"] == "still_skipped" else "")
              + (f"  NAV=${out['nav']:,.2f}" if isinstance(out.get("nav"), (int, float)) else ""))
        if out["outcome"] == "recovered":
            # 扫描进程写的 scan_timing 里还留着「整天跳过」的计数 ⇒ Step 6 会照它出 P2。补上了就把那一项改成补跑后的结局
            try:
                import scan_timing
                if not scan_timing.patch_counter(as_of, "paper_portfolio",
                                                 {"as_of": as_of, "ok": True, "error": None, "recovered_after_retry": True}):
                    print(f"[retry-skipped] ⚠️ scan_timing 里 {as_of} 的计数没改成（文件缺失 / 日期对不上 / 写失败）——Step 6 仍可能报「整天跳过」")
            except Exception as exc:  # noqa: BLE001 - 补跑本身已成功；只是告警文案可能过期，要说出来
                print(f"[retry-skipped] ⚠️ 改 scan_timing 计数失败：{type(exc).__name__}: {exc}")
        sys.exit(RETRY_EXIT_CODES[out["outcome"]])

    if args.cmd == "run":
        as_of = args.date or pdt_today()  # v0.28.0: 美股交易日
        res = run_for_date(as_of, verbose=args.verbose)
        if res.get("skipped"):   # v0.45.544：整天跳过时 nav 是 None
            print(f"\n⚠️ {as_of}  整天跳过（{res['skipped']}：{'、'.join(res.get('ohlc_unavailable') or [])}）——未开仓、未写净值")
            return
        print(f"\n📊 {as_of}  NAV=${res['nav']:,.2f}  持仓={len(res['positions'])}  "
              f"今日开仓={res['opened_today']}  已实现P&L=${res['realized_pnl_today']:+.2f}")
        return

    if args.cmd == "kpi":
        kpi = compute_kpis(args.date)
        print(json.dumps(kpi, ensure_ascii=False, indent=2))
        return

    if args.cmd == "card":
        html = render_portfolio_card()
        out = _base_dir() / "paper_portfolio_card.html"
        out.write_text(f'<!DOCTYPE html><html><head><meta charset="utf-8">'
                       f'<style>:root{{--bg2:#1a1d2e;--bg3:#252840;--border1:#2e3348;--border2:#3a4055;'
                       f'--text1:#e2e8f0;--text2:#94a3b8;--text3:#64748b;--green2:#10b981;--red2:#ef4444;--gold2:#f59e0b;}}'
                       f'body{{background:#0f1119;color:#e2e8f0;font-family:system-ui,sans-serif;padding:20px;}}</style>'
                       f'</head><body>{html}</body></html>', encoding="utf-8")
        print(f"✅ 已渲染 → {out}")
        return


if __name__ == "__main__":
    main()
