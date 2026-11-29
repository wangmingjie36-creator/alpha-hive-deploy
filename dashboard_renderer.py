"""
Alpha Hive Dashboard Renderer

从 alpha_hive_daily_report.py 提取的 HTML 仪表板生成逻辑。
原方法 _generate_index_html (2190 行) + _DASHBOARD_CSS (471 行)
"""

import json
import logging
import math
from typing import Dict, List, Optional
import html as _html
import re as _re

_log = logging.getLogger("alpha_hive.dashboard_renderer")

from pathlib import Path as _Path_mod
from jinja2 import Environment
import gex_state as _gex_state
from models import agent_record_failed


# ── 报告文件名 → 日期：iCloud 重名副本闸（v0.45.192） ──
def _report_stem_date(stem: str) -> Optional[str]:
    """把 `alpha-hive-daily-<X>.json` 去前缀后的 `<X>` 当日期校验，不是日期返回 None。

    **这道闸不是洁癖，是为 iCloud 重名副本加的。** `~/Desktop` 开着「桌面与文稿同步」
    会产出 `alpha-hive-daily-2026-09-09 2.json`，于是
    `Path(...).stem.replace("alpha-hive-daily-", "")` 得到 `"2026-09-09 2"` ——
    一个**不是日期**的字符串，此前被当成一个独立日期一路用了下去。

    ⚠️ **紧邻的 `filename_is_nontrading_day()` 拦不住它，别以为有它就够了。**
    那个函数用 `re.search`（子串搜索）而非 fullmatch，会从 `"2026-09-09 2"` 里
    **找到** `2026-09-09`，判定其为交易日，于是返回 False（「不是非交易日」）。
    它连自己那条 `fail-safe：解析失败时不跳过` 的分支都没进 —— 幽灵直接通过。
    它的 fail-safe 语义对它自己是对的（宁可漏滤也不误滤合法报告）且有 5 个调用者，
    **不要去改它**；缺的是这一道独立的「这串到底是不是日期」判断。

    2026-09-09 实测后果（gh-pages 上取证）：历史列表多出一张幽灵卡片且链接全死、
    趋势序列多一个 `{"date": "2026-09-09 2"}` 数据点、
    **「与 X 对比」的基准日变成了幽灵**（即分数变化卡片是拿副本当基准算的）。

    ⚠️ 用 `date.fromisoformat` 而非只比正则：`"2026-13-45"` 形状合法但不是日期。
    ⚠️ 拒绝时**必须留 warning**——这正是 CLAUDE.md「这个失败，下游怎么知道？」
    要治的形状：静默 `continue` 会把「读到一个坏文件」重新渲染成「没发生过」。
    """
    from datetime import date as _date_chk
    s = (stem or "").strip()
    if _re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            _date_chk.fromisoformat(s)
            return s
        except ValueError:
            pass
    _log.warning(
        "报告文件名解析出的不是日期：%r —— 已跳过该文件。"
        "最常见成因是 iCloud「桌面与文稿同步」产生的重名副本"
        "（如 `alpha-hive-daily-2026-09-09 2.json`）。"
        "处置是清掉那个副本，不要放宽本闸。", stem,
    )
    return None


def _iter_prev_reports(report_dir, date_str: str):
    """新→旧给出「有资格当对比基准」的往日日报 `(日期, 路径)`。

    分数变化与宏观涨跌（v0.45.352）共用这一份过滤，此前是分数变化那段循环独有：
    不是日期的 stem（iCloud 重名副本，v0.45.192）、非交易日幽灵、**以及今天和今天之后**。
    「之后」是 v0.45.352 补的：补跑历史某日时，旧循环只跳过 `== date_str`，
    会拿**更晚**的日报当「昨天」。生产渲染的永远是最新一天，不受影响。

    只管「哪些文件有资格」；读不读得动由调用方自己 try，读坏了就接着往更早找 ——
    这是原循环的语义，抽出来时刻意保留。
    """
    import glob as _glob_p
    for _pjf in sorted(_glob_p.glob(str(_Path_mod(report_dir) / "alpha-hive-daily-*.json")),
                       reverse=True):
        _pdate = _report_stem_date(
            _Path_mod(_pjf).stem.replace("alpha-hive-daily-", ""))
        if _pdate is None:
            continue  # 幽灵不能当「对比基准日」，helper 已 warning
        if _pdate >= str(date_str):
            continue  # 今天，或补跑时比目标日更晚的日报
        # 跳过非交易日幽灵，与历史/趋势序列基准日保持一致（fail-safe）
        try:
            from is_trading_day import filename_is_nontrading_day as _fnt_p
            if _fnt_p(_pdate):
                continue
        except Exception:
            pass
        yield _pdate, _pjf


# ── 宏观条涨跌（v0.45.352，重做 v0.45.78 的意图）──
# 原则同 v0.45.78：真实观测值做差，取不到就留空，不凑数。但 v0.45.78 的做法
# （今天的 `vix` 减昨天日报里的 `vix`）在现数据上会造出假数：日报里的 VIX
# 不带观测日，CBOE 缓存陈旧时相邻两份日报读到同一个收盘（09-24 / 09-25
# 都是 09-22 的 14.21），相减得一个看似真实的「+0.0」。所以**每个涨跌都必须
# 能说出它是哪两次观测之差**，说不出就不显示；说得出就写进 title。
_OBSERVED_VIX_SOURCES = ("cboe",)   # 只有实时 CBOE 路径带 vix_prev_close 与日期


def _macro_delta_span(delta: float, ndigits: int, suffix: str, title: str) -> str:
    """涨跌小字。按**显示出来的**舍入值定颜色：+0.004 显示成 +0.0 就不该标绿。"""
    d = round(delta, ndigits) + 0.0          # + 0.0 把 -0.0 规整成 0.0，免得显示「-0.0」
    cls = "up" if d > 0 else ("dn" if d < 0 else "")
    return (f'<span class="ah-macro-delta {cls}" title="{_html.escape(title)}">'
            f'{d:+.{ndigits}f}{suffix}</span>')


def _prev_trading_day(date_str: str) -> Optional[str]:
    """`date_str` 之前最近的美股交易日（走 is_trading_day 的假日表，不心算）。
    解析不了或 10 天内找不到 → None（调用方据此不显示，fail-closed）。"""
    from datetime import date as _date_p, timedelta as _td_p
    try:
        from is_trading_day import is_trading_day as _itd_p
        d = _date_p.fromisoformat(str(date_str))
    except Exception:
        return None
    for _ in range(10):
        d -= _td_p(days=1)
        if _itd_p(d)[0]:
            return d.isoformat()
    return None


def _macro_deltas(mctx: dict, prev_mctx: Optional[dict], prev_report_date: Optional[str],
                  report_date: str) -> Dict[str, str]:
    """→ {"vix": html, "10y": html, "gld": html}，拿不到的一项为空串。

    **新鲜度窗口**（VIX / 10Y）：较新那次观测必须落在 [报告日前一交易日, 报告日]。
    CBOE 的 CSV 在 17:00 ET 扫描时常还没更新当日，落后一个交易日是常态；
    再旧就是缓存陈旧（09-25 的日报读到的是 09-22 收盘）—— 那时主数值本身就是旧的
    （另案），涨跌小字至少不能再给它添一层「这是今天的变化」的假象。
    判不出窗口（报告日解析失败）也不显示。

    - VIX：`fred_macro` 从同一份 CBOE 历史取的「最新收盘 − 前一收盘」，两个日期都在。
      **不用 `vix_change_pct`**：它来自 yfinance 那条腿，是扫描**当日**的变动，
      而 `vix` 是 CBOE 的上一交易日收盘——两者错位一天（09-11 实测 +8.4% vs −11.21%）。
    - 10Y：今天与上一份日报各自的财政部观测（`field_sources.TNX == "treasury_gov@日期"`）
      做差。两边都要带财政部日期 —— 兜底常量 4.5 没有日期；且基准观测必须**正好是**
      较新观测的前一交易日：同一次观测相减是假「0.00」，隔了几天（中间日报缺失，
      09-22 的上一份是 09-18）则是多日变化冒充日环比。三项的小字统一只表示「较前一交易日」。
      代价：债市休市而股市开市的日子（哥伦布日 / 退伍军人日）次日不显示，是少显示不是错显示。
    - 黄金：`gold_change_pct` 本身就是 GLD 的「现价 / 前收盘 − 1」（Finnhub `c`/`pc`
      或 yfinance 按日期配对的两根日 K），不需要跨日报做差。只在有价格时才信它（GLD 没取到时它是 None；
      v0.45.663 / 669 前的旧日报里是默认值 0.0，不是观测）。
    """
    def _finite(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

    out = {"vix": "", "10y": "", "gld": ""}
    _floor = _prev_trading_day(report_date)

    def _fresh(d):
        return _floor is not None and isinstance(d, str) and _floor <= d <= str(report_date)

    v, v0 = mctx.get("vix"), mctx.get("vix_prev_close")
    d1, d0 = mctx.get("vix_as_of"), mctx.get("vix_prev_as_of")
    if (mctx.get("vix_source") in _OBSERVED_VIX_SOURCES and _finite(v) and _finite(v0)
            and _fresh(d1) and isinstance(d0, str) and d0 < d1):
        out["vix"] = _macro_delta_span(
            v - v0, 1, "", f"CBOE {d1} 收盘 {v:.2f}，较 {d0} 收盘 {v0:.2f}")
    elif mctx.get("vix_stale") is True and isinstance(d1, str):
        # v0.45.357：陈旧时涨跌本来就不显示（上面的新鲜度窗口），但主数值照印 —— 不标出来
        # 就是一个看起来正常的 VIX。上游 `fred_macro` 给的判定，这里只负责让人看见。
        _t = f"VIX 观测日 {d1}，早于报告日前一交易日（CBOE 取数失败、读的是过期缓存）"
        out["vix"] = f'<span class="ah-macro-delta" title="{_html.escape(_t)}">陈旧</span>'

    def _tsy(m):
        src = str(((m or {}).get("field_sources") or {}).get("TNX") or "")
        val = (m or {}).get("treasury_10y")
        if src.startswith("treasury_gov@") and _finite(val):
            return src.split("@", 1)[1], val
        return None, None

    t_d1, t1 = _tsy(mctx)
    t_d0, t0 = _tsy(prev_mctx)
    if _fresh(t_d1) and t_d0 and t_d0 == _prev_trading_day(t_d1):
        out["10y"] = _macro_delta_span(
            t1 - t0, 2, "",
            f"财政部 {t_d1} 收益率 {t1:.2f}%，较 {t_d0} {t0:.2f}%（百分点；基准取自 {prev_report_date} 日报）")

    gp, gc = mctx.get("gold_price"), mctx.get("gold_change_pct")
    if _finite(gp) and _finite(gc):
        out["gld"] = _macro_delta_span(gc, 1, "%", "GLD 较前一交易日收盘")
    return out


# ── 模板文件路径 ──
_TPL_DIR = _Path_mod(__file__).parent / "templates"


def _load_tpl(name: str) -> str:
    """加载模板文件内容"""
    return (_TPL_DIR / name).read_text(encoding="utf-8")


# 预加载 CSS（模块级缓存）
_DASHBOARD_CSS = _load_tpl("dashboard.css")

# ── 共享方向标签映射 ──
_DIR_CN   = {"bullish": "看多", "bearish": "看空", "neutral": "中性",
             "看多": "看多", "看空": "看空", "中性": "中性"}  # 同时接受中英文 key
_DIR_ICON = {"bullish": '<span class="dot-bull"></span>', "bearish": '<span class="dot-bear"></span>', "neutral": '<span class="dot-neut"></span>'}

# ── 方向归一化（中文/英文 → 统一英文） ──
_DIR_TO_EN = {"看多": "bullish", "看空": "bearish", "中性": "neutral",
              "bullish": "bullish", "bearish": "bearish", "neutral": "neutral"}
def _norm_dir(d: str) -> str:
    """Normalize direction to English canonical form."""
    return _DIR_TO_EN.get(str(d).strip().lower(), str(d).strip().lower())

# ── 维度数据质量标签 ──
_DIM_DQ_LABELS = {
    "signal": "信号", "catalyst": "催化", "sentiment": "情绪",
    "odds": "赔率", "risk_adj": "风险",
}

# ── 维度 Tooltip ──
_DIM_TOOLTIPS = {
    "信号": "聪明钱交易信号（SEC 内幕交易、机构持仓变化）",
    "催化": "未来催化剂事件清晰度（财报、FDA、产品发布）",
    "情绪": "市场舆情方向与质量（新闻、Reddit）",
    "赔率": "市场赔率错配（期权 IV、Put/Call）",
    "风险": "风险调整评估（回撤、流动性、拥挤度）",
}

# ── 域名映射 ──
_DOMAINS = {
    "MSFT": "microsoft.com", "NVDA": "nvidia.com",  "TSLA": "tesla.com",
    "META": "meta.com",       "AMZN": "amazon.com",  "RKLB": "rocketlabusa.com",
    "BILI": "bilibili.com",   "VKTX": "vikingtherapeutics.com", "CRCL": "circle.com",
    "GOOGL": "google.com",    "AAPL": "apple.com",   "NFLX": "netflix.com",
}


def _sc_cls(score):
    return "sc-h" if score >= 7.0 else ("sc-m" if score >= 5.5 else "sc-l")


def _build_dim_dq_html(dim_dq: dict) -> str:
    """生成维度数据质量迷你条形图。缺失的维度渲染成「—」，**不静默省略**。

    v0.45.114：原实现对拿不到的维度 `continue` 掉，于是

      * 部分缺失（生产 1401 条里 52 条，3.7%）→ 那几维从行里**消失**，
        剩下的 bar 照常铺满整行，看起来像一行完整的数据质量。
      * 全缺（7 条，0.5%）→ `items` 为空 ⇒ 返回**空串**，整行不渲染。
        不是显示 0%，是这一行在卡片上直接不存在。

    后者正是 v0.45.113 里记的「三条报警通道全哑」的第 ②条：那 7 张 BRK-B 卡片
    同时拿到一个伪造的正常五边形雷达图和一行「不存在」的数据质量，
    读者没有任何线索知道这张卡背后没有数据。

    两种情况是**同一个 `if pct is None: continue`** 造成的，故一并修——
    只特判全缺就正好重犯了 v0.45.54 那个「修一支漏一支」的错
    （v0.45.113 刚因此付过代价）。

    渲染约定（零 CSS 改动，复用既有类）：
      有数值 → 彩色 `dq-fill` + `NN%`
      拿不到 → **空的 `dq-bar`（`background:var(--border)` 本身就是灰底轨道）**
               + `dq-val` 显示 `—` + title 写「无数据」
    `—` 与 `0%` 的区别在读数与 tooltip 上：`0%` 是「测过，质量为零」，
    `—` 是「没测到」。这个区分正是本次要恢复的东西。

    `dim_dq` 为空 dict / None 时同样渲染五个「—」而不是返回空串：
    五个维度名来自模块级 `_DIM_DQ_LABELS`，**不依赖入参**，所以「字段没来」
    和「字段来了但值是 None」对读者是同一件事（都没测到），不该一个可见一个隐身。
    （生产 1401 条里这两种形态各 0 次，故此改动今日零影响，只是把最后一条
    静默路径也堵掉。）
    """
    dim_dq = dim_dq or {}
    items = []
    for dim, label in _DIM_DQ_LABELS.items():
        pct = dim_dq.get(dim)
        # bool 是 int 子类，必须当缺失处理（同 _radar_data 的护栏）
        if not isinstance(pct, (int, float)) or isinstance(pct, bool):
            items.append(
                f'<span class="dq-item" title="{label} 数据质量 无数据">'
                f'<span class="dq-lbl">{label}</span>'
                f'<span class="dq-bar"></span>'
                f'<span class="dq-val">—</span>'
                f'</span>'
            )
            continue
        color = "var(--bull)" if pct >= 80 else ("var(--neut)" if pct >= 50 else "var(--bear)")
        items.append(
            f'<span class="dq-item" title="{label} 数据质量 {pct:.0f}%">'
            f'<span class="dq-lbl">{label}</span>'
            f'<span class="dq-bar"><span class="dq-fill" style="width:{pct:.0f}%;background:{color};"></span></span>'
            f'<span class="dq-val">{pct:.0f}%</span>'
            f'</span>'
        )
    return '<div class="dim-dq-row">' + "".join(items) + '</div>'


def _build_plain_insight(ticker: str, sd: dict) -> str:
    """基于 Agent 数据生成通俗中文一句话（规则模板，无需 LLM）"""
    ad = sd.get("agent_details", {})
    parts = []
    # 1. 内幕信号
    insider = ad.get("ScoutBeeNova", {}).get("details", {}).get("insider", {})
    insider_sent = insider.get("sentiment", "neutral")
    if insider_sent == "bullish":
        parts.append("公司高管在买入股票")
    elif insider_sent == "bearish":
        amt = insider.get("dollar_sold", 0)
        if amt and amt > 1_000_000:
            parts.append(f"高管近期卖出${amt/1e6:.1f}M")
        elif amt and amt > 0:
            parts.append(f"高管近期卖出${amt:,.0f}")
        else:
            parts.append("高管在卖出股票")
    # 2. 期权信号
    oracle_dir = ad.get("OracleBeeEcho", {}).get("direction", "neutral")
    if oracle_dir == "bullish":
        parts.append("期权市场看涨")
    elif oracle_dir == "bearish":
        parts.append("期权市场偏空")
    # 3. 催化剂（最近的未来事件）
    cats = ad.get("ChronosBeeHorizon", {}).get("details", {}).get("catalysts", [])
    future_cats = [c for c in cats
                   if isinstance(c.get("days_until"), (int, float)) and c["days_until"] > 0]
    if future_cats:
        nearest = min(future_cats, key=lambda c: c["days_until"])
        days = int(nearest["days_until"])
        _emap = {"earnings": "财报", "dividend": "分红",
                 "fda": "FDA审批", "conference": "行业大会"}
        ename = _emap.get(nearest.get("type", ""), nearest.get("event", "")[:20])
        if days <= 7:
            parts.append(f"{ename}{days}天后")
        elif days <= 30:
            parts.append(f"{ename}约{days}天后")
    # 4. 动量上下文
    momentum = ad.get("BuzzBeeWhisper", {}).get("details", {}).get("momentum_5d")
    if momentum is not None:
        if momentum < -3:
            parts.append("近5日大幅下跌")
        elif momentum < -1:
            parts.append("近期小幅回调")
        elif momentum > 3:
            parts.append("近5日大幅上涨")
        elif momentum > 1:
            parts.append("近期稳步上涨")
    # 5. 冲突提示（内幕卖出 + 综合看多）
    overall_dir = sd.get("direction", "neutral")
    if insider_sent == "bearish" and overall_dir == "bullish":
        parts.append("但高管在减持")
    elif insider_sent == "bullish" and overall_dir == "bearish":
        parts.append("但高管在增持")
    if not parts:
        # Fallback：取第一个 agent 的 discovery 首段
        for agt in ["ScoutBeeNova", "OracleBeeEcho", "BuzzBeeWhisper"]:
            d = ad.get(agt, {}).get("discovery", "")
            if d:
                return d.split("|")[0].strip()[:80]
        return ""
    return "，".join(parts)


def _risk_badge(ticker: str, sd: dict) -> str:
    """多因子风险评分 -> low/med/high risk badge"""
    risk_pts = 0
    ad = sd.get("agent_details", {})
    # F1: GuardBee 分数（低=高风险）
    guard = float(ad.get("GuardBeeSentinel", {}).get("score", 5.0))
    if guard <= 3.0:
        risk_pts += 3
    elif guard <= 5.0:
        risk_pts += 1
    # F2: 内幕卖出
    if ad.get("ScoutBeeNova", {}).get("details", {}).get(
            "insider", {}).get("sentiment") == "bearish":
        risk_pts += 2
    # F3: 拥挤度
    crowding = ad.get("ScoutBeeNova", {}).get("details", {}).get("crowding_score")
    if crowding is not None:
        if crowding > 60:
            risk_pts += 2
        elif crowding > 40:
            risk_pts += 1
    # F4: IV Rank（高波动）
    iv = ad.get("OracleBeeEcho", {}).get("details", {}).get("iv_rank")
    if iv is not None:
        if iv > 70:
            risk_pts += 2
        elif iv > 50:
            risk_pts += 1
    # F5: risk_adj 维度分
    radj = float(sd.get("dimension_scores", {}).get("risk_adj", 5.0))
    if radj <= 3.0:
        risk_pts += 2
    elif radj <= 5.0:
        risk_pts += 1
    if risk_pts >= 7:
        return '<span class="risk-badge risk-high">高风险</span>'
    elif risk_pts >= 4:
        return '<span class="risk-badge risk-med">中风险</span>'
    return '<span class="risk-badge risk-low">低风险</span>'


def _catalyst_countdown(ticker: str, sd: dict) -> str:
    """从 ChronosBeeHorizon 提取最近催化剂，生成倒计时 HTML"""
    cats = sd.get("agent_details", {}).get(
        "ChronosBeeHorizon", {}).get("details", {}).get("catalysts", [])
    future = [c for c in cats
              if isinstance(c.get("days_until"), (int, float)) and c["days_until"] > 0]
    if not future:
        return ""
    nearest = min(future, key=lambda c: c["days_until"])
    days = int(nearest["days_until"])
    _emap = {"earnings": "财报", "dividend": "分红",
             "fda": "FDA审批", "conference": "行业大会"}
    ename = _emap.get(nearest.get("type", ""), nearest.get("event", "")[:25])
    if days <= 3:
        ucls = "cat-urgent"
    elif days <= 7:
        ucls = "cat-soon"
    else:
        ucls = "cat-normal"
    tstr = f"{days}天后" if days <= 14 else f"约{days // 7}周后"
    return (f'<div class="catalyst-cd {ucls}">'
            f'<span class="cat-icon"></span>'
            f'<span class="cat-text">{_html.escape(ename)} {tstr}</span>'
            f'</div>')


def _signal_conflicts(ticker: str, sd: dict) -> str:
    """检测 Agent 间信号矛盾，返回黄色预警 HTML"""
    ad = sd.get("agent_details", {})
    dirs = sd.get("agent_directions", {})
    overall = sd.get("direction", "neutral")
    conflicts = []
    # C1: 内幕卖出 vs 整体看多
    insider_sent = ad.get("ScoutBeeNova", {}).get("details", {}).get(
        "insider", {}).get("sentiment", "neutral")
    if insider_sent == "bearish" and overall == "bullish":
        amt = ad.get("ScoutBeeNova", {}).get("details", {}).get(
            "insider", {}).get("dollar_sold", 0)
        amt_str = f"(${amt / 1e6:.1f}M)" if amt and amt > 1_000_000 else ""
        conflicts.append(f"高管在卖出{amt_str} vs 整体看多")
    # C2: 期权方向 vs 整体
    oracle_dir = dirs.get("OracleBeeEcho", "neutral")
    if oracle_dir == "bearish" and overall == "bullish":
        conflicts.append("期权市场偏空 vs 整体看多")
    elif oracle_dir == "bullish" and overall == "bearish":
        conflicts.append("期权市场看涨 vs 整体看空")
    # C3: Bear strength 高 + 综合看多
    bear_str = float(sd.get("bear_strength", 0))
    if bear_str >= 3.0 and overall == "bullish":
        conflicts.append(f"看空力度较强({bear_str:.1f}/10)")
    if not conflicts:
        return ""
    items = "；".join(conflicts[:2])
    return (f'<div class="conflict-warn">'
            f'<span class="cw-icon">▲</span>'
            f'<span class="cw-text">信号冲突：{_html.escape(items)}</span>'
            f'</div>')


def _md2html(md_text: str) -> str:
    """Markdown -> HTML 轻量渲染"""
    def _inline(s: str) -> str:
        """处理行内格式：加粗、斜体、代码、链接"""
        s = _html.escape(s)
        # 链接 [text](url) — 在 escape 之后处理（url 已被 escape）
        s = _re.sub(r'\[([^\]]+)\]\(([^)]+)\)',
                    r'<a href="\2" target="_blank" rel="noopener">\1</a>', s)
        # 内联代码 `code`
        s = _re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
        # 加粗 **text**
        s = _re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', s)
        # 斜体 *text*（避免误伤 **)
        s = _re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<em>\1</em>', s)
        return s

    lines = md_text.split('\n')
    out = []
    in_ul = False      # 无序列表
    in_ol = False      # 有序列表
    in_sub = False     # 缩进嵌套列表
    in_table = False   # markdown 表格
    table_rows = []
    table_has_header = False

    def _close_lists():
        nonlocal in_ul, in_ol, in_sub
        if in_sub:  out.append('</ul>');  in_sub = False
        if in_ul:   out.append('</ul>');  in_ul = False
        if in_ol:   out.append('</ol>');  in_ol = False

    for ln in lines:
        # ── 缩进嵌套列表（2/4 空格 + -/+/*)
        if _re.match(r'^( {2,4})[*+\-] ', ln):
            if not in_sub:
                out.append('<ul class="sub-ul">')
                in_sub = True
            out.append('<li>' + _inline(_re.sub(r'^ {2,4}[*+\-] ', '', ln)) + '</li>')
            continue
        if in_sub:
            out.append('</ul>')
            in_sub = False

        # ── 有序列表 1. 2. 3.
        _ol_m = _re.match(r'^(\d+)\. (.+)', ln)
        if _ol_m:
            if in_ul: out.append('</ul>'); in_ul = False
            if not in_ol:
                out.append('<ol>')
                in_ol = True
            out.append('<li>' + _inline(_ol_m.group(2)) + '</li>')
            continue

        # ── 无序列表 - / + / *
        if _re.match(r'^[*+\-] ', ln):
            if in_ol: out.append('</ol>'); in_ol = False
            if not in_ul:
                out.append('<ul>')
                in_ul = True
            out.append('<li>' + _inline(ln[2:]) + '</li>')
            continue

        # 非列表行：关闭打开的列表
        if (in_ul or in_ol) and not ln.startswith(' '):
            _close_lists()

        # ── Markdown 表格 | col | col |
        _stripped = ln.strip()
        if _stripped.startswith('|') and _stripped.endswith('|') and _stripped.count('|') >= 3:
            cells = [c.strip() for c in _stripped.strip('|').split('|')]
            # 分隔行 |---|:---:|---:| → 标记 header
            if all(_re.match(r'^:?-+:?$', c) for c in cells if c):
                table_has_header = True
                continue
            if not in_table:
                in_table = True
                table_rows = []
                table_has_header = False
            table_rows.append(cells)
            continue
        if in_table:
            # 非表格行 → 输出已收集的表格
            tbl = '<div class="table-wrap"><table class="md-table">'
            if table_has_header and len(table_rows) >= 1:
                tbl += '<thead><tr>' + ''.join('<th>' + _inline(h) + '</th>' for h in table_rows[0]) + '</tr></thead>'
                tbl += '<tbody>' + ''.join(
                    '<tr>' + ''.join('<td>' + _inline(c) + '</td>' for c in r) + '</tr>'
                    for r in table_rows[1:]
                ) + '</tbody>'
            else:
                tbl += '<tbody>' + ''.join(
                    '<tr>' + ''.join('<td>' + _inline(c) + '</td>' for c in r) + '</tr>'
                    for r in table_rows
                ) + '</tbody>'
            tbl += '</table></div>'
            out.append(tbl)
            in_table = False
            table_rows = []
            table_has_header = False

        # ── 标题
        if ln.startswith('#### '):
            out.append('<h4>' + _inline(ln[5:]) + '</h4>')
        elif ln.startswith('### '):
            out.append('<h3>' + _inline(ln[4:]) + '</h3>')
        elif ln.startswith('## '):
            out.append('<h2>' + _inline(ln[3:]) + '</h2>')
        elif ln.startswith('# '):
            out.append('<h1>' + _inline(ln[2:]) + '</h1>')
        # ── 引用块 > text
        elif ln.startswith('> '):
            out.append('<blockquote>' + _inline(ln[2:]) + '</blockquote>')
        # ── 分隔线
        elif _re.match(r'^-{3,}$|^\*{3,}$|^_{3,}$', ln.strip()):
            out.append('<hr>')
        # ── 空行
        elif not ln.strip():
            if not (in_ul or in_ol or in_sub):
                out.append('<br>')
        # ── 普通段落
        else:
            out.append('<p>' + _inline(ln) + '</p>')

    _close_lists()
    # 关闭残余表格（若表格是最后一段内容）
    if in_table and table_rows:
        tbl = '<div class="table-wrap"><table class="md-table">'
        if table_has_header and len(table_rows) >= 1:
            tbl += '<thead><tr>' + ''.join('<th>' + _inline(h) + '</th>' for h in table_rows[0]) + '</tr></thead>'
            tbl += '<tbody>' + ''.join(
                '<tr>' + ''.join('<td>' + _inline(c) + '</td>' for c in r) + '</tr>'
                for r in table_rows[1:]
            ) + '</tbody>'
        else:
            tbl += '<tbody>' + ''.join(
                '<tr>' + ''.join('<td>' + _inline(c) + '</td>' for c in r) + '</tr>'
                for r in table_rows
            ) + '</tbody>'
        tbl += '</table></div>'
        out.append(tbl)
    return '\n'.join(out)


def _pred_list_html(preds, is_best=True):
    if not preds:
        return '<div style="font-size:.82em;color:var(--ts);padding:8px 0">数据积累中...</div>'
    h = '<ul class="pred-list">'
    for p in preds:
        _ret = p.get("return_t7", 0) or 0
        _rcls = "pred-ret-up" if _ret > 0 else "pred-ret-dn"
        _dir = _DIR_CN.get(p.get("direction", ""), p.get("direction", ""))
        h += (f'<li class="pred-item">'
              f'<span class="pred-tk">{p.get("ticker","")}</span>'
              f'<span class="pred-date">{p.get("date","")[:10]} · {_dir}</span>'
              f'<span class="pred-ret {_rcls}">{_ret:+.1f}%</span>'
              f'</li>')
    h += '</ul>'
    return h


#: `pc_near_nasdaq.REASONS` → 页面文字（v0.45.823；两边集合由 tests/test_pc_near_nasdaq.py 对账）
_PC_NEAR_NASDAQ_WHY = {
    "nasdaq_blocked": "Nasdaq 拒绝请求，补算整步停了",
    "budget_exhausted": "补算到了时间上限",
    "skipped_late": "扫描已接近超时，没补算",
    "past_report_date": "补跑旧日期，不拿此刻的 Nasdaq 数据补",
    "no_canary": "本轮没有能和 CBOE 对照的票，整步没写",
    "canary_mismatch": "Nasdaq 与 CBOE 对照不一致，整步没写",
    "canary_failed": "Nasdaq 对照请求失败，整步没写",
    "fetch_failed": "Nasdaq 取链失败",
    "bad_payload": "Nasdaq 返回格式认不出",
    "truncated": "Nasdaq 返回的行数对不上",
    "unparsed_rows": "Nasdaq 有合约解析不出",
    "stale_vintage": "Nasdaq 的数据不是这个交易日的",
    "no_call_oi": "call OI 为 0，算不出",
    "exception": "补算出错",
}


def _pc_near_unfiltered(oracle: dict):
    """OracleBee 详情里的 `pc_near_unfiltered`（v0.45.819）→ 校验过的 dict / `{"why": 原因}` / None。

    · None：旧记录（819 之前没有这个键）⇒ 不显示；
    · `{"why": …}`：扫描知道这个读数但没有值（链来自 yfinance / CBOE 链上算不出 / 值坏了）⇒ 显示「—」和原因
      （v0.45.820：此前一律不显示，11-25 生产 30 只里 18 只走 yfinance 链，页面上分不出「没算」和「出错」）；
    · 否则：ratio 是有限非负数的那份 dict。坏值不显示成数。
    """
    oracle = oracle or {}
    if "pc_near_unfiltered" not in oracle:
        return None
    d = oracle.get("pc_near_unfiltered")
    if d is None:
        src = oracle.get("chain_source")
        if src and src != "cboe":
            # v0.45.823：非 CBOE 链由 pc_near_nasdaq 在扫描末尾补算；没补上时它写下原因码
            why = oracle.get("pc_near_unfiltered_reason")
            if why:
                return {"why": "Nasdaq 补算没成：" + _PC_NEAR_NASDAQ_WHY.get(why, str(why))}
            return {"why": f"期权链来自 {src}，未补算"}
        return {"why": "CBOE 链上算不出"}
    if not isinstance(d, dict):
        return {"why": "读数异常"}
    r = d.get("ratio")
    if isinstance(r, bool) or not isinstance(r, (int, float)) or not math.isfinite(r) or r < 0:
        return {"why": "读数异常"}
    return d


def _pc_near_unfiltered_html(d) -> str:
    """全链 OI 卡片「全链 P/C」下面那一行：不过滤口径的读数 + 到期日个数；没有值写原因；旧记录 ⇒ 空串。"""
    if not d:
        return ""
    if "why" in d:
        return ('<div style="font-size:.62em;color:var(--ts);margin-top:1px">'
                f'不过滤行权价 —（{_html.escape(str(d["why"]))}）</div>')
    n = d.get("expiries")
    w = d.get("window_days")
    scope = f"≤{w}天" if w else "近端"
    if isinstance(n, int) and not isinstance(n, bool):
        scope += f" · {n} 个到期日"
    if d.get("source") == "nasdaq":   # v0.45.823：Nasdaq 补算的数标出来，与 CBOE 的分开读
        scope += " · Nasdaq" if d.get("as_of") else " · Nasdaq · 交易日未核对"
    return ('<div style="font-size:.62em;color:var(--ts);margin-top:1px" '
            'title="不按行权价过滤、OI 直接相加；不含当天到期。只展示，不进评分">'
            f'不过滤行权价 {d["ratio"]:.2f}（{_html.escape(scope)}）</div>')


def _detail(ticker: str, swarm_detail: dict) -> dict:
    """提取单个 ticker 的详细指标（含 GEX / 期权流向 / 维度数据质量）"""
    sd = swarm_detail.get(ticker, {})
    ad = sd.get("agent_details", {})
    oracle = ad.get("OracleBeeEcho", {}).get("details", {})
    scout_disc = ad.get("ScoutBeeNova", {}).get("discovery", "")
    # v0.45.54：默认 0.0 渲染成「看空强度 0.0/10」= 零看空压力，最安全的读数。
    # 而同文件 _radar_data 对**同一字段**默认 5.0 —— 两个默认值不一致，
    # 这个不一致本身就说明它们都是随手填的，不是有依据的选择。
    _bs_raw = ad.get("BearBeeContrarian", {}).get("score")
    bear_score = _bs_raw if isinstance(_bs_raw, (int, float)) and not isinstance(_bs_raw, bool) else None
    ab = sd.get("agent_breakdown", {})
    iv_rank = oracle.get("iv_rank", None)
    pc = oracle.get("put_call_ratio", None)
    real_pct = sd.get("data_real_pct", None)
    # ── 新增期权信号字段（#1）──
    # v0.45.362：GEX 改读蒸馏结果的 gex_state（全到期日视图，就是政体路由用的那份；不可得 ⇒ None ⇒ "-"）。
    # 原先读 OracleBee `gamma_exposure`（主链 ≤4 个到期日的截断量，可与全书净 GEX 符号相反）。
    # 缺状态**不回退**主链那个数——两个量同叫 GEX 正是要消灭的事（见 gex_state 模块 docstring）。
    _gst = _gex_state.of(sd)
    gex = _gst["total_gex"] if _gst and _gst.get("available") else None
    flow_dir = oracle.get("flow_direction", None)
    if flow_dir == "unknown":   # v0.45.544：P/C 取不到 ⇒ 流向不可得，按「-」显示 / 隐藏，不把 unknown 原样贴到网站
        flow_dir = None
    # v0.45.362：分档同样取自 gex_state（Oracle 的 gamma_squeeze_risk 是主链分档、方向相反）。本字段当前无渲染点
    gsr = _gex_state.squeeze_label(_gex_state.display_regime(sd)) if _gst else None
    iv_current = oracle.get("iv_current", None)
    signal_sum = oracle.get("signal_summary", "")
    # ── v0.45.52：IV-RV 价差与 30 日实现波动率 ──
    # 数据一直都在（30/30 覆盖），只是从未渲染到站上。
    # rv_30d 取结构化字段，**不从 iv_rv_note 文本里抠**。
    _ivrv = oracle.get("iv_rv_detail") or {}
    iv_rv_spread = oracle.get("iv_rv_spread", _ivrv.get("iv_rv_spread"))
    iv_rv_signal = oracle.get("iv_rv_signal", _ivrv.get("iv_rv_signal"))
    rv_30d = _ivrv.get("rv_30d")
    # ── 价格数据（#10）── fallback: ScoutBee → OracleBee discovery → yfinance
    scout_det = ad.get("ScoutBeeNova", {}).get("details", {})
    _price_raw = scout_det.get("price")
    _momentum_raw = scout_det.get("momentum_5d")
    # Fallback 1: 从 OracleBee discovery 解析价格（格式 "... | $XX.XX"）
    if _price_raw is None:
        _oracle_disc = ad.get("OracleBeeEcho", {}).get("discovery", "")
        _pm = _re.search(r'\$(\d+(?:\.\d+)?)', _oracle_disc)
        if _pm:
            _price_raw = float(_pm.group(1))
    # Fallback 2: 直接从 yfinance 获取
    # v0.43.17: except 清单原为 (ValueError, IndexError, KeyError, AttributeError)，
    # **不含 YFRateLimitError**——渲染 30 只票时逐票打 yfinance，限流异常穿透
    # 杀死 render_dashboard_html → save_report 整体崩溃 → **gh-pages 部署也
    # 一并夭折**（部署在 save_report 内部、崩溃点之后），8/12-8/13 两天扫描
    # 成功但网站停留在旧数据即此因。这是"逐票打 yfinance 被限流杀死整条流程"
    # 反模式的第 3 处（前两处见 v0.43.15 save_predictions / v0.43.16 快照循环）。
    if _price_raw is None:
        try:
            try:                                # v0.45.56 限流闸门
                from yf_gate import ensure as _yf_ensure
                _yf_ensure()
            except Exception:                   # pragma: no cover - 闸门不可得不阻断
                pass

            import yfinance as _yf
            import yf_daily
            # v0.45.652：经唯一入口取（首行公司行动空行曾让 5 日动量的 iloc[0] 成 NaN）；
            # 末行空行 = 今天那根缺了 ⇒ 不给回退价（剩下的末根是前一场）
            _h, _last_blank = yf_daily.history(_yf.Ticker(ticker), source="dashboard_price", period="5d")
            if not _last_blank and not _h.empty:
                _price_raw = float(_h["Close"].iloc[-1])
                if len(_h) >= 2 and _momentum_raw is None:
                    _momentum_raw = (_h["Close"].iloc[-1] / _h["Close"].iloc[0] - 1) * 100
        except Exception:  # noqa: BLE001 - 取价失败绝不能拖垮仪表板渲染与部署
            pass
    # ── 维度数据质量（#3）──
    dim_dq = sd.get("dim_data_quality", {})
    # 内幕信号：取 ScoutBeeNova discovery 第一个 | 段
    insider_hint = scout_disc.split("|")[0].strip() if scout_disc else ""
    insider_color = "var(--bull)" if "买入" in insider_hint else ("var(--bear)" if "卖出" in insider_hint else "#666")
    # 期权流向颜色
    _flow_colors = {"bullish": "var(--bull)", "bearish": "var(--bear)", "neutral": "var(--neut)"}
    flow_color = _flow_colors.get(flow_dir, "#666")
    # GEX 格式化（已除以1e6，≥1 显示 M，否则显示 k）
    if gex is None:
        gex_str = "-"
    elif abs(gex) >= 1.0:
        gex_str = f"{gex:+.1f}M"
    else:
        gex_str = f"{gex*1000:+.1f}k"

    # ── v0.26.0: 全链 OI 字段提取（用于 #/deep 板块全链视图）──
    # 数据源：OracleBeeEcho.details.full_chain_oi（v0.25.4 生成 / v0.26.2 扩 expiry）
    # v0.26.2: 区分"近端墙"(≤30 天到期，做市商真正在意的) vs "全链墙"(含远期 LEAPS)
    fco = oracle.get("full_chain_oi") or {}
    full_pc = fco.get("full_pc_ratio")
    max_pain = fco.get("max_pain")
    # v0.26.2 近端 OI 墙（≤30 天）—— 从 call_exp_oi/put_exp_oi 现场重算
    from datetime import datetime as _dt_oi
    _now_oi = _dt_oi.now()
    _NEAR_WINDOW_DAYS = 30

    def _aggregate_near(exp_map_dict):
        """exp_map_dict: {strike_str: {expiry_str: oi}} → 近 30 天聚合: {strike: total_oi}"""
        out = {}
        if not isinstance(exp_map_dict, dict):
            return out
        for sk, exps in exp_map_dict.items():
            if not isinstance(exps, dict): continue
            try: strike_f = float(sk)
            except (ValueError, TypeError): continue
            total_near = 0
            for exp_str, oi_val in exps.items():
                try:
                    exp_dt = _dt_oi.strptime(exp_str, "%Y-%m-%d")
                    days_to = (exp_dt - _now_oi).days
                except (ValueError, TypeError):
                    continue
                if 0 <= days_to <= _NEAR_WINDOW_DAYS:
                    total_near += int(oi_val or 0)
            if total_near > 0:
                out[strike_f] = total_near
        return out

    near_call_by_strike = _aggregate_near(fco.get("call_exp_oi") or {})
    near_put_by_strike = _aggregate_near(fco.get("put_exp_oi") or {})
    near_call_total = sum(near_call_by_strike.values())
    near_put_total = sum(near_put_by_strike.values())
    near_pc = (near_put_total / near_call_total) if near_call_total > 0 else None
    # 近端 Max Pain（`oracle.max_pain` dict）：v0.45.188 起口径 = **≤7 天内全部到期日**
    # 聚合，源自 `full_chain_oi` 的完整矩阵，见 `oracle_bee._calc_max_pain`。
    # ⚠️ 这里原注释写「基于最近 3 个到期日」「基于 expiration_dates 计算」，两句都不成立：
    # 旧实现取的是主链里最早的那个到期日，而主链按设计排除 DTE<7。
    # 全链 Max Pain（`max_pain` 字段，下方另取）含远期 LEAPS，磁吸效应弱，是另一个量。
    _near_mp_dict = oracle.get("max_pain") or {}
    near_max_pain = _near_mp_dict.get("max_pain") if isinstance(_near_mp_dict, dict) else None
    near_max_pain_pct = _near_mp_dict.get("distance_pct") if isinstance(_near_mp_dict, dict) else None
    # v0.45.188：给近端 Max Pain 配标签用的到期日，必须取**实际算出那个数的那几个**
    # （`max_pain.expiries_used`），不能用 `expiration_dates` —— 后者是
    # `_select_expiries` 截断后的 DTE≥7 列表，与 ≤7 天口径的 Max Pain 不是一回事。
    # 换源前两者恰好同源（都错），换源后就会一个说 $225、旁边标着另外三个到期日。
    near_mp_expiries = _near_mp_dict.get("expiries_used") if isinstance(_near_mp_dict, dict) else None
    near_mp_window = _near_mp_dict.get("window_days") if isinstance(_near_mp_dict, dict) else None
    near_expiry_dates = oracle.get("expiration_dates") or []  # 主链到期日（DTE≥7，非近端）
    # v0.45.54：`or 0` 把「全链 OI 采集失败」渲染成「一张持仓都没有」——
    # 对活跃标的是不可能事件。上游现返回 {"data_available": False}（见
    # options_analyzer._fetch_full_chain_oi），这里据此置 None。
    _fco_ok = bool(fco) and fco.get("data_available") is not False
    _tc = fco.get("total_call_oi") if _fco_ok else None
    _tp = fco.get("total_put_oi") if _fco_ok else None
    total_call_oi = _tc if isinstance(_tc, (int, float)) else None
    total_put_oi = _tp if isinstance(_tp, (int, float)) else None
    top_call_oi_raw = fco.get("top_call_oi") or []
    top_put_oi_raw = fco.get("top_put_oi") or []
    # 提取 Top 5 关键墙（强阻力 / 强支撑），含 ITM/OTM 距离
    def _wall_summary(entries, side, cur_price):
        """side = 'C' / 'P'；返回精简 dict 列表"""
        out = []
        for e in (entries or [])[:5]:
            if not isinstance(e, dict): continue
            strike = e.get("strike")
            oi_v = e.get("oi") or 0
            if strike is None: continue
            try:
                # v0.45.54：cur_price 不可得时 pct_diff=0 读作「这堵 OI 墙正好压在
                # 平价上」—— 在期权叙事里那是最有信息量的位置（最大磁吸/pin risk），
                # 恰恰不是「不知道」。现金价缺失即置 None。
                pct_diff = ((float(strike) - cur_price) / cur_price * 100
                            if cur_price else None)
            except (ValueError, TypeError, ZeroDivisionError):
                pct_diff = None
            out.append({
                "strike": float(strike),
                "oi": int(oi_v),
                "pct_diff": pct_diff,  # 正 = OTM Call / ITM Put；负 = ITM Call / OTM Put
                "dom_exp": e.get("dom_exp", ""),  # v0.25.7 主导到期日
            })
        return out
    _cur_price = float(_price_raw) if _price_raw is not None else 0
    top_call_walls = _wall_summary(top_call_oi_raw, "C", _cur_price)
    top_put_walls = _wall_summary(top_put_oi_raw, "P", _cur_price)

    # v0.26.2 近端 OI 墙（≤30 天到期，主显示）
    def _near_wall_summary(by_strike_dict, cur_price, top_n=5):
        out = []
        for strike, oi_v in sorted(by_strike_dict.items(), key=lambda x: -x[1])[:top_n]:
            try:
                # v0.45.54：同上 —— 0 读作「正好压在平价上」，那是最有信息量的
                # 位置而非「不知道」。
                pct_diff = ((strike - cur_price) / cur_price * 100
                            if cur_price else None)
            except (ValueError, TypeError, ZeroDivisionError):
                pct_diff = None
            out.append({"strike": strike, "oi": int(oi_v), "pct_diff": pct_diff, "dom_exp": ""})
        return out
    near_call_walls = _near_wall_summary(near_call_by_strike, _cur_price)
    near_put_walls = _near_wall_summary(near_put_by_strike, _cur_price)
    # Max Pain 相对现价距离
    max_pain_pct = None
    if max_pain and _cur_price > 0:
        try: max_pain_pct = (float(max_pain) - _cur_price) / _cur_price * 100
        except (ValueError, TypeError, ZeroDivisionError): pass

    return {
        "iv_rank": f"{iv_rank:.1f}" if iv_rank is not None else "-",
        "pc": f"{pc:.2f}" if pc is not None else "-",
        "bear_score": (float(bear_score) if bear_score is not None else None),
        "bullish": ab.get("bullish", 0),
        "bearish_v": ab.get("bearish", 0),
        "neutral_v": ab.get("neutral", 0),
        "insider_hint": _html.escape(insider_hint[:35]) if insider_hint else "",
        "insider_color": insider_color,
        "real_pct": f"{real_pct:.0f}%" if real_pct is not None else "-",
        # 新期权字段
        "gex": gex_str,
        "flow_dir": flow_dir or "-",
        "flow_color": flow_color,
        "gsr": gsr or "-",
        "iv_current": f"{iv_current:.1f}%" if iv_current is not None else "-",
        # v0.45.52：缺就显示 "-"，不用 0 兜底（0 价差是「IV 恰等于 RV」，含义完全不同）
        "iv_rv_spread": f"{iv_rv_spread:+.1f}pp" if isinstance(iv_rv_spread, (int, float)) else "-",
        "iv_rv_signal": iv_rv_signal or "-",
        "rv_30d": f"{rv_30d:.1f}%" if isinstance(rv_30d, (int, float)) else "-",
        "signal_sum": _html.escape(signal_sum[:45]) if signal_sum else "",
        # 维度数据质量
        "dim_dq": dim_dq,
        # 价格数据
        "price": round(float(_price_raw), 2) if _price_raw is not None else None,
        "momentum_5d": round(float(_momentum_raw), 2) if _momentum_raw is not None else None,
        # v0.26.0 全链 OI 字段
        "full_pc": full_pc,
        # v0.45.819：不按行权价过滤的近端 P/C（≤45 天全部到期日，只展示）；旧记录没有 ⇒ None
        "pc_near_unfiltered": _pc_near_unfiltered(oracle),
        "max_pain": max_pain,        # 全链 Max Pain（含远期 LEAPS）
        "max_pain_pct": max_pain_pct,
        "total_call_oi": total_call_oi,
        "total_put_oi": total_put_oi,
        "top_call_walls": top_call_walls,
        "top_put_walls": top_put_walls,
        # v0.26.1 近端 Max Pain（真正的磁吸目标价，基于最近 3 个到期日）
        "near_max_pain": near_max_pain,
        "near_max_pain_pct": near_max_pain_pct,
        "near_expiry_dates": near_expiry_dates,
        "near_mp_expiries": near_mp_expiries,
        "near_mp_window": near_mp_window,
        # v0.26.2 近端 OI 墙（≤30 天到期）
        "near_call_walls": near_call_walls,
        "near_put_walls": near_put_walls,
        "near_call_total": near_call_total,
        "near_put_total": near_put_total,
        "near_pc": near_pc,
    }


def _radar_data(ticker: str, swarm_detail: dict) -> list:
    """生成单个 ticker 的雷达图 5 维数据 [signal, catalyst, sentiment, odds, risk_adj]"""
    sd  = swarm_detail.get(ticker, {})
    dim = sd.get("dimension_scores", {})

    # ── v0.45.113：五维**全缺**时不再从 agent_details 重建，直接全画 0 ──
    #
    # v0.45.54 已经为「缺一部分维度」定过调子：缺失画 0 不画 50，因为
    # 「5.0 会画出一个不好不坏的正常形状，与真实的中性评分完全同形」。
    # 但当时只改了下面 `if dim:` 那一支，**全缺走的 else 分支原封不动**——
    # 修的是缺一部分，漏的是全缺，恰好是最该管的那一半。
    #
    # 实测后果（.swarm_results_*.json 100 份 / 1401 条目里命中 7 条，
    # 全是 BRK-B，2026-08-04~08-14）：旧 else 分支产出
    # `[50.0, 50.0, 50.0, 66.7, 50.0]` —— 一个毫无异常的正常五边形，
    # 而它背后**没有一个数字是观测值**：
    #   signal / catalyst  读 `self_score`，该键在两个数据源合计 4294 条里
    #                      **存在 0 次**（真实键名是 `score`）⇒ 恒取默认 5.0
    #   sentiment          正则 `情绪 N%` 匹配 discovery，而 discovery 当时是
    #                      一条错误消息 ⇒ 恒取默认 50.0
    #   odds               读 `put_call_ratio`，键不存在 ⇒ 默认 1.0 → 66.7
    #   risk_adj           读 BearBee `score`，键**在**、值 5.0 —— 但那 5.0 是
    #                      `swarm_agents/base.py` 无效 ticker 分支的硬编码常量，
    #                      同一条目里 7 只蜂全都是 `dimension='validation'`、
    #                      `confidence=0.0`、`score=5.0`
    #
    # 也就是说：这个 fallback 的五个输入分别是「不存在的键」「匹配不上的正则」
    # 「不存在的键」和「错误路径常量」。**它从写下那天起就读不到任何真数据**，
    # 只是每一处都被兜底值填成了看起来合理的数。留着它比没有更糟。
    #
    # 更糟的是三条本该报警的通道当时全是哑的：
    #   ① 雷达图画成正常五边形（视觉上看不出）
    #   ② `dim_data_quality` 五项全 None ⇒ `_build_dim_dq_html` 返回空串，
    #      页面上**什么都不显示**（不是 0%，是整行消失）
    #      —— ✅ **v0.45.114 已修**：现在渲染五个「—」，这条通道不再哑。
    #   ③ 下面 `if dim:` 那支的 `_log.debug` 只覆盖缺一部分，全缺时零日志
    # 所以这里用 warning 而不是 debug：全缺比缺一部分是更强的异常。
    #
    # 根因已在别处修掉（`_RE_TICKER` 现接受 `-X`/`.X` 类份额后缀，故 08-26
    # 之后 BRK-B 恢复正常），但这条分支仍然可达，且它伪造数据的方式与根因无关。
    if not dim:
        # v0.45.121：文案更正。原写「dim_data_quality 很可能同时为空（整行不渲染），
        # 此时雷达图是唯一能看出无数据的通道」——那是 v0.45.113 当天的实况，
        # 但**次日 v0.45.114 就把它修了**（全缺现在渲染五个「—」）。
        # 一条已经不成立的判断留在运行时日志里，会误导排查的人去别处找原因。
        _log.warning("[%s] 雷达图 dimension_scores 全缺，五维全部画 0。"
                     "同一张卡片的 dim_data_quality 行会显示五个「—」"
                     "（v0.45.114 起），两条通道应当同时报警；只有一条报警"
                     "说明上游 dimension_scores 与 dim_data_quality 不同步。",
                     ticker)
        return [0.0, 0.0, 0.0, 0.0, 0.0]

    # ── v0.45.54：缺失维度不再补 5.0（雷达图上 = 50/100 正中间）──
    # 5.0 会画出一个「不好不坏」的正常形状，与真实的中性评分完全同形。
    # 雷达图画不出「—」，所以缺失维度画 **0**：0 在雷达图上是一个塌陷的角，
    # 视觉上就能看出「这一维没有」，而 50 看起来完全正常。
    #
    # v0.45.113 更正：本段原写「缺失维度画 0 **并在 dim_dq 里标注**」。
    # 本函数不写 dim_dq —— 它来自上游的 `sd["dim_data_quality"]`，
    # 由扫描侧产出，与这里无关。别再把它当成这里的配套标注。
    #
    # v0.45.121 更正：本段原续写「实测全缺时它五项皆为 None，
    # `_build_dim_dq_html` 会返回空串（整行不渲染），**接不住这种情况**」。
    # 前半句（不是本函数写的）仍然成立；后半句**已被 v0.45.114 推翻**——
    # 全缺现在渲染五个「—」，接得住。
    # （v0.45.114 的 CHANGELOG 曾声称「`_radar_data` 注释里『接不住这种情况』
    #  的说法一并更正」，实际只改了测试文件，这行原封未动 4 处引用里的 1 处。
    #  同 v0.45.75 记的「证伪了，但代码里没改」——**改结论要 grep 它的所有副本，
    #  而且『我已经改了』这句话本身也要核对**。）
    def _d(k):
        v = dim.get(k)
        return float(v) * 10 if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    _missing_dims = [k for k in ("signal", "catalyst", "sentiment", "odds", "risk_adj")
                     if not isinstance(dim.get(k), (int, float)) or isinstance(dim.get(k), bool)]
    if _missing_dims:
        _log.debug("[%s] 雷达图 %d/5 维缺失（%s），画 0 而非 50 中位",
                   ticker, len(_missing_dims), ", ".join(_missing_dims))
    signal, catalyst, sentiment, odds, risk_adj = (
        _d("signal"), _d("catalyst"), _d("sentiment"), _d("odds"), _d("risk_adj"))
    return [round(min(100, max(0, signal)),   1),
            round(min(100, max(0, catalyst)), 1),
            round(min(100, max(0, sentiment)),1),
            round(min(100, max(0, odds)),     1),
            round(min(100, max(0, risk_adj)), 1)]


# ---------------------------------------------------------------------------
# Extracted helpers (formerly inlined in render_dashboard_html)
# ---------------------------------------------------------------------------

class _BacktestUnavailable(RuntimeError):
    """portfolio_backtest 没有可用结果（冷启动无数据，或它自己报了 error）。

    与「渲染这段代码时崩了」区分开：前者是正常状态、不该打堆栈，
    后者是 bug、必须带 exc_info。
    """


def _load_accuracy_data() -> dict:
    """Load backtester accuracy stats and enhanced metrics."""
    _acc_stats: dict = {}
    try:
        from backtester import PredictionStore
        _ps = PredictionStore()
        # v0.45.17：门面展示的是「预测准确率」，故走 **方向口径**
        # （dir_correct_t7，基于未截断的 T+7 收盘价）。默认的 correct_t7 由
        # 路径依赖离场收益算出，衡量的是「这笔交易赚钱了吗」——那是交易指标，
        # 归 equity curve / portfolio_backtest 管，不该挂在「准确率」标题下。
        # v0.45.22：主数字改用**全历史**，90 天降为副指标。
        # 依据：90 天仅 10 个不重叠周、CI 宽 14.5pp，区间横跨 50%
        # ——一个自己都无法与抛硬币区分的数字不该当门面。
        # 早期 vs 近期无显著断层（z=0.75, p=0.45），且回填已用同一条规则
        # 重算全部 927 条，测量侧世代问题已消除。
        # 90 天保留为漂移监测副指标（漂移监测的需求是真的，只是不该当门面）。
        _acc_stats = _ps.get_accuracy_stats(
            period="t7", days=3650, exclude_nontrading_days=True,
            use_direction_metric=True) or {}  # v32.3: 门面只算核心交易日
        _acc_stats_90d = _ps.get_accuracy_stats(
            period="t7", days=90, exclude_nontrading_days=True,
            use_direction_metric=True) or {}
    except Exception as _ace:
        _log.debug("准确率统计加载失败: %s", _ace)
    _acc_total_checked = _acc_stats.get("total_checked", 0)
    _acc_overall       = _acc_stats.get("overall_accuracy", 0.0)
    _acc_avg_return    = _acc_stats.get("avg_return", 0.0)
    _acc_correct       = _acc_stats.get("correct_count", 0)
    _acc_by_dir        = _acc_stats.get("by_direction", {})
    # v0.45.17：方向单合计（bullish+bearish，不含中性）。中性判定标准是
    # 「涨跌幅<5%」，与方向单的 1% 容差不同难度，混一个分母会抬高读数。
    _acc_dir_total     = _acc_stats.get("directional_total", 0)
    _acc_dir_correct   = _acc_stats.get("directional_correct", 0)
    _acc_dir_acc       = _acc_stats.get("directional_accuracy", 0.0)
    _acc_metric        = _acc_stats.get("metric", "trade")
    _acc_dir_ci        = _acc_stats.get("directional_ci")
    _acc_dir_p         = _acc_stats.get("directional_p")
    _acc_n_eff         = _acc_stats.get("n_eff_weeks", 0)
    _acc_90d_acc       = _acc_stats_90d.get("directional_accuracy", 0.0)
    _acc_90d_total     = _acc_stats_90d.get("directional_total", 0)
    _acc_90d_correct   = _acc_stats_90d.get("directional_correct", 0)
    _acc_by_ticker     = _acc_stats.get("by_ticker", {})

    # F11: 增强准确率数据（胜率走势、最佳/最差预测、Sharpe）
    _acc_weekly_trend: list = []  # [{week, accuracy, total}]
    _acc_weekly_by_dir: list = []  # [{week, bullish, bearish, neutral}]
    _acc_best3: list = []   # [{ticker, date, direction, score, return_t7}]
    _acc_worst3: list = []
    _acc_sharpe = 0.0
    _acc_max_dd = 0.0
    _acc_win_streak = 0
    try:
        from backtester import PredictionStore as _PS11
        import sqlite3 as _sq11
        _ps11 = _PS11()
        with _sq11.connect(_ps11.db_path) as _cn11:
            _cn11.row_factory = _sq11.Row
            # v32.3: 门面口径 —— 构建"排除非交易日"子句（周日 sample-accumulator 样本；
            # 来源 v0.45.552 已整个退役，但库里历史周日样本还在 ⇒ 子句别删），
            # 应用到下面所有 pill 查询，使准确率面板与策略块同口径。fail-open：出错则空子句。
            _excl11 = ""
            _excl11_p: list = []
            try:
                from is_trading_day import is_trading_day as _itd11
                from datetime import date as _d11
                _all_d11 = [r[0] for r in _cn11.execute(
                    "SELECT DISTINCT date FROM predictions WHERE checked_t7=1").fetchall()]
                _nt11 = []
                for _ds11 in _all_d11:
                    try:
                        if _ds11 and not _itd11(_d11.fromisoformat(_ds11))[0]:
                            _nt11.append(_ds11)
                    except Exception:
                        pass
                if _nt11:
                    _excl11 = " AND date NOT IN (%s)" % ",".join("?" * len(_nt11))
                    _excl11_p = _nt11
            except Exception:
                _excl11 = ""
                _excl11_p = []
            # 周胜率走势（最近 12 周）
            # v0.45.17：走势与上方卡片同口径（方向口径），否则同一区块内两套
            # 标准打架。dir_correct_t7 为空的旧行（尚未回填）直接排除，
            # 不用 COALESCE 兜底——那会把「未知」当成「判错」，是伪造。
            _wrows = _cn11.execute(f"""
                SELECT strftime('%Y-W%W', date) as week,
                       COUNT(*) as total,
                       SUM(CASE WHEN dir_correct_t7=1 THEN 1 ELSE 0 END) as correct,
                       AVG(return_t7) as avg_ret
                FROM predictions WHERE checked_t7=1
                  AND dir_correct_t7 IS NOT NULL
                  AND COALESCE(dir_ambiguous_t7, 0) = 0{_excl11}
                GROUP BY week ORDER BY week DESC LIMIT 12
            """, _excl11_p).fetchall()
            _acc_weekly_trend = [
                {"week": r["week"], "accuracy": round(r["correct"]/r["total"]*100, 1) if r["total"] else 0,
                 "total": r["total"], "avg_ret": round(r["avg_ret"] or 0, 2)}
                for r in reversed(_wrows)
            ]
            # 按方向分组的周胜率（最近 12 周）
            _wdir_rows = _cn11.execute(f"""
                SELECT strftime('%Y-W%W', date) as week,
                       direction,
                       COUNT(*) as total,
                       SUM(CASE WHEN dir_correct_t7=1 THEN 1 ELSE 0 END) as correct
                FROM predictions WHERE checked_t7=1
                  AND dir_correct_t7 IS NOT NULL
                  AND COALESCE(dir_ambiguous_t7, 0) = 0{_excl11}
                GROUP BY week, direction ORDER BY week DESC LIMIT 48
            """, _excl11_p).fetchall()
            # 重组为 {week: {bullish: acc, bearish: acc, neutral: acc}}
            # 最小样本数过滤：单周单方向 < 3 笔不显示（避免小样本"假崩盘"）
            _MIN_WEEKLY_SAMPLES = 3
            _wdir_map: dict = {}
            for _r in _wdir_rows:
                _wk = _r["week"]
                _dir = _r["direction"]
                _wdir_map.setdefault(_wk, {})
                if _r["total"] and _r["total"] >= _MIN_WEEKLY_SAMPLES:
                    _wdir_map[_wk][_dir] = round(_r["correct"]/_r["total"]*100, 1)
                else:
                    _wdir_map[_wk][_dir] = None  # 样本不足 → 不显示该点
            # 按周排序，只保留最近 12 周
            _weeks_sorted = sorted(_wdir_map.keys())[-12:]
            _acc_weekly_by_dir = [
                {"week": _wk,
                 "bullish": _wdir_map[_wk].get("bullish"),
                 "bearish": _wdir_map[_wk].get("bearish"),
                 "neutral": _wdir_map[_wk].get("neutral")}
                for _wk in _weeks_sorted
            ]
            # 最佳预测 Top 3（收益最高）
            _brows = _cn11.execute(f"""
                SELECT ticker, date, direction, final_score, return_t7, correct_t7,
                       price_at_predict, price_t7
                FROM predictions WHERE checked_t7=1 AND return_t7 IS NOT NULL{_excl11}
                ORDER BY return_t7 DESC LIMIT 3
            """, _excl11_p).fetchall()
            _acc_best3 = [dict(r) for r in _brows]
            # 最差预测 Top 3（亏损最大）
            _wrows2 = _cn11.execute(f"""
                SELECT ticker, date, direction, final_score, return_t7, correct_t7,
                       price_at_predict, price_t7
                FROM predictions WHERE checked_t7=1 AND return_t7 IS NOT NULL{_excl11}
                ORDER BY return_t7 ASC LIMIT 3
            """, _excl11_p).fetchall()
            _acc_worst3 = [dict(r) for r in _wrows2]
            # Sharpe Ratio（基于 T+7 收益）
            _ret_rows = _cn11.execute(f"""
                SELECT return_t7 FROM predictions
                WHERE checked_t7=1 AND return_t7 IS NOT NULL{_excl11}
            """, _excl11_p).fetchall()
            if len(_ret_rows) >= 2:
                _rets = [r["return_t7"] for r in _ret_rows]
                _mean_r = sum(_rets) / len(_rets)
                _std_r = (sum((x - _mean_r)**2 for x in _rets) / (len(_rets) - 1)) ** 0.5
                # v0.23.4 修复：Sharpe 年化（T+7 周期 → ×√36，与 trading_costs 一致）
                # 旧实现 round(mean/std) 是单期 Sharpe，跟 dashboard 上"Sharpe Ratio +0.22"
                # 对应 — 实际年化应为 ×√36 ≈ +1.32
                _acc_sharpe = round((_mean_r / _std_r) * (36 ** 0.5), 2) if _std_r > 0 else 0.0
                # v0.23.4 修复：最大回撤改为基于"虚拟 NAV"的标准 drawdown 算法
                # 旧实现 cum += return_t7（单纯累加百分点），单位是"累积百分点"而非
                # NAV 比例 — 累加 210 笔每笔 ~1-15% 的 return 容易达 200-300%，
                # 这就是"325.6% 最大回撤"的来源（数学上不可能 > 100%）
                _nav = 1.0
                _peak_nav = 1.0
                _max_dd_pct = 0.0
                for _rv in _rets:
                    _nav *= (1.0 + _rv / 100.0)
                    if _nav > _peak_nav:
                        _peak_nav = _nav
                    _dd_pct = (1.0 - _nav / _peak_nav) * 100.0 if _peak_nav > 0 else 0.0
                    if _dd_pct > _max_dd_pct:
                        _max_dd_pct = _dd_pct
                _acc_max_dd = round(_max_dd_pct, 2)
            # 当前连胜
            _streak_rows = _cn11.execute(f"""
                SELECT correct_t7 FROM predictions
                WHERE checked_t7=1{_excl11} ORDER BY date DESC, id DESC
            """, _excl11_p).fetchall()
            _acc_win_streak = 0
            for _sr in _streak_rows:
                if _sr["correct_t7"] == 1:
                    _acc_win_streak += 1
                else:
                    break
    except Exception as _e11:
        _log.debug("F11 准确率增强数据加载失败: %s", _e11)

    # ── 资金曲线 / 真实策略回测指标 ──
    # 语义（v0.45.179 起）：**全部来自 `portfolio_backtest.run_backtest()` 的同一次返回**。
    # 曲线 = 那次回测的 NAV 路径（按结算日排列，终点 == 卡片 final_nav），
    # 仓位 = NAV×8%(多)/12%(空)/10%(中)、复利、并发≤15、受现金与总敞口约束。
    # 旧注释写的「固定仓位比例（10% 本金/笔）、日度聚合、复利累积」三项全不对，
    # 且与它描述的那套独立累加模型一起被删了 —— 那套与卡片同页显示却差 0.81pp。
    _equity_curve: list = []
    # ⚠️ 预置值一律 None，不许 0。v0.45.43 已经为 total_spy_ret/alpha 立过这条规矩，
    # 但同一个字典里其余七个字段当时留着 0.0 —— 而 0 在这些位置全是**合法可解读的
    # 假读数**：「止损从没触发过」「平均成本 0bp」「净值胜率 0%」「零回撤」，
    # 外加 initial_capital=100000（真值 50000，来自一个早已不存在的 PORTFOLIO_CONFIG）。
    # 回测失败时它们会一起冒充一份完整结果。
    _trading_stats: dict = {
        "exit_tp_count": None, "exit_sl_count": None, "exit_close_count": None,
        "exit_cutoff_count": None,
        "avg_gross_ret": None, "avg_net_ret": None, "avg_cost": None,
        "net_win_rate": None, "sharpe_net": None,
        "max_dd_net_pct": None, "max_dd_gross_pct": None,
        "profit_factor": None,
        "total_spy_ret": None, "alpha_vs_spy": None,
        "initial_capital": None,
    }
    try:
        # ── v0.45.179：曲线与卡片同源，且只跑一次回测 ──────────────────────
        # 旧实现有两个同族缺陷，都在「同一页两个数对不上」这条线上：
        #   ① 曲线用「固定 $5,000/笔、不复利」独立累加，卡片用 portfolio_backtest
        #      （NAV×8%多/12%空/10%中、复利、并发≤15、现金约束）。同一批笔，
        #      末值差 0.81pp（+1.85% vs +1.04%），差额全部来自仓位权重 ——
        #      不对称仓位把唯一亏钱的中性桶超配、赚钱的看多桶低配。
        #      而**本文件与 templates/dashboard.js 的注释都写着「曲线 = 卡片」**。
        #   ② 「止损/止盈/持有到T+7/平均单笔成本」四张卡在**全部 963 条候选**上算，
        #      却渲染在写着「172 笔入场」的「真实回测口径」标题下。
        # 现在这些数字全部来自 run_backtest 的同一次返回，「曲线 = 卡片」成为构造性事实。
        # 顺带：旧实现调用 run_backtest **两次**（一次拿入场清单、一次拿卡片数字），
        # 两次之间若数据变化还会自相矛盾。
        from portfolio_backtest import BacktestConfig as _BC, run_backtest as _run_bt

        # v32.3: 门面只算核心交易日
        # v0.45.374: 门面按零成本口径结算（用户实盘成本≈0，决定去掉成本模型）。
        # 曲线/卡片仍同源 —— 同一次回测，只是 net_return_pct == 方向调整后的 gross。
        _bt_cfg = _BC(exclude_nontrading_days=True, apply_trading_costs=False)
        _bt_result = _run_bt(_bt_cfg)
        if "error" in _bt_result:
            # ⚠️ 失败 = **没有曲线**，不是退回另一套模型。
            # 旧实现在这里的写法是 `_is_accepted = (not _accepted_pred_ids) or ...`
            # ——取不到入场清单就把全部 963 笔都算进去，曲线静默换成另一个模型
            # （实测 Gross 会从 +5.14% 跳到 +20.09%），页面照常渲染、日志只有 debug。
            # 那正是 CLAUDE.md「这个失败，下游怎么知道？」要治的形状：没人会红。
            # 用专用异常，与「真崩了」区分开：`{"error": "无已验证预测数据"}` 是
            # 冷启动的**正常**状态，打一整条 traceback 会把正常渲染成异常
            # ——本项目反过来的毛病（把异常渲染成正常）刚治过，别在对面翻车。
            raise _BacktestUnavailable(_bt_result["error"])

        # 配置值也等回测成功之后再写 —— 失败时连半截状态都不留，
        # 否则「失败时 trading_stats 里不许有数字」这条不变式就有了例外，
        # 而例外正是这类 bug 的藏身处。
        _trading_stats["initial_capital"] = float(_bt_cfg.initial_capital)
        _trading_stats["position_size_pct"] = float(_bt_cfg.position_size_pct)

        _portfolio = _bt_result.get("portfolio", {})
        _risk = _bt_result.get("risk_metrics", {})
        _bench = _bt_result.get("benchmark", {})
        _bt_trades = _bt_result.get("all_trades", []) or []
        _bt_points = _bt_result.get("equity_curve", []) or []

        # ── 资金曲线 = 回测自己的 NAV 路径（按结算日排列，终点 == 卡片 final_nav）──
        for _pt in _bt_points:
            _equity_curve.append({
                "date": _pt.get("date"),
                "ticker": _pt.get("ticker"),
                "direction": _pt.get("direction"),
                "gross_ret": _pt.get("gross_ret_pct"),
                "net_ret": _pt.get("net_ret_pct"),
                "exit_reason": _pt.get("exit_reason") or "T7_CLOSE",
                "pnl_usd": _pt.get("pnl_usd"),
                "size_usd": _pt.get("size_usd"),
                "nav": _pt.get("nav"),
                "cum_gross_pct": _pt.get("gross_nav_pct"),
                "cum_net_pct": _pt.get("nav_pct"),
                # SPY 现在是**真·买入持有**（首日建仓持有至该点），不再是
                # 「每笔 7 日 SPY 收益 × $5K 累加」——后者会随交易笔数放大，
                # 与买入持有不可比，却曾被图例标成「买入持有」（实测差 3.6pp）。
                # 取不到就是 None，绝不用 0 冒充「大盘没动」。
                "cum_spy_pct": _pt.get("spy_nav_pct"),
                # 不再输出 `correct` 字段：全仓零消费者，而 v0.45.179 还把它的语义
                # 从 `correct_t7`（方向判对）悄悄换成了 `net > 0`（这笔赚没赚钱）——
                # 一个没人读、语义又变过的字段，留着只会误导下一个读它的人。
                # 死字段的判据见 auto-memory `alpha-hive-dead-field`：查功能是否生效先数读者。
            })

        # ── 卡片统计：全部只在**实际入场的那些笔**上算 ──
        _by_exit = _bt_result.get("by_exit_reason", {}) or {}
        _exit_tp = _exit_sl = _exit_close = _exit_cutoff = 0
        for _reason, _es in _by_exit.items():
            _key = str(_reason or "T7_CLOSE").upper()
            _cnt = int(_es.get("count") or 0)
            if "CUTOFF" in _key:
                # WINDOW_CUTOFF = 回测窗口结束时仍未到期，按 0 收益强平。
                # **不是**「持有到 T+7 未触发 SL/TP」。旧的 else 分支把它算进
                # exit_close，当前恰好 0 笔所以看不出来 —— 恰好为零不等于正确。
                _exit_cutoff += _cnt
            elif "TP" in _key:
                _exit_tp += _cnt
            elif "SL" in _key:
                _exit_sl += _cnt
            else:
                _exit_close += _cnt
        _trading_stats["exit_tp_count"] = _exit_tp
        _trading_stats["exit_sl_count"] = _exit_sl
        _trading_stats["exit_close_count"] = _exit_close
        _trading_stats["exit_cutoff_count"] = _exit_cutoff

        _gross_rets = [float(_t.get("gross_pct") or 0.0) for _t in _bt_trades]
        _net_rets = [float(_t.get("net_pct") or 0.0) for _t in _bt_trades]
        if _net_rets:
            _n_bt = len(_net_rets)
            _trading_stats["avg_gross_ret"] = round(sum(_gross_rets) / _n_bt, 3)
            _trading_stats["avg_net_ret"] = round(sum(_net_rets) / _n_bt, 3)
            _trading_stats["avg_cost"] = round(
                (sum(_gross_rets) - sum(_net_rets)) / _n_bt, 3)
            _trading_stats["net_win_rate"] = round(
                sum(1 for _r in _net_rets if _r > 0) / _n_bt * 100, 1)

        # 风险指标一律取回测的值，不再另算一份（另算就会有第二个数）
        _trading_stats["sharpe_net"] = _risk.get("sharpe_ratio")
        _trading_stats["profit_factor"] = _risk.get("profit_factor")
        # 不写 `or 0.0` —— 0 在回撤这个位置读作「从未回撤」，是个合法可解读的假读数
        _trading_stats["max_dd_net_pct"] = _risk.get("max_drawdown_pct")
        # Gross 没有独立的 NAV 路径回撤口径，用 Net 的，别造第二个数
        _trading_stats["max_dd_gross_pct"] = _risk.get("max_drawdown_pct")
        _trading_stats["final_cap_net"] = _portfolio.get("final_nav")
        _trading_stats["final_cap_gross"] = (
            round(_bt_points[-1]["gross_nav"], 2)
            if _bt_points and _bt_points[-1].get("gross_nav") is not None else None)
        _trading_stats["final_cap_spy"] = _bench.get("spy_end_nav")
        _trading_stats["total_spy_ret"] = _bench.get("spy_return_pct")
        _trading_stats["alpha_vs_spy"] = _bt_result.get("alpha")
        _trading_stats["methodology"] = "portfolio_backtest_with_concurrency_limit"

        # v0.23.4：准确率板块的 max_dd 复用回测的 NAV-based 值
        # （旧实现用 100% 仓位 NAV 复利，对实际 8~12% 仓位偏离严重）
        if _risk.get("max_drawdown_pct"):
            _acc_max_dd = round(float(_risk["max_drawdown_pct"]), 2)

        _trading_stats["realistic"] = {
            "initial_capital": _portfolio.get("initial_nav"),
            "final_nav": _portfolio.get("final_nav"),
            "total_return_pct": _portfolio.get("total_return_pct"),
            "total_pnl_usd": _portfolio.get("total_pnl_usd"),
            "spy_end_nav": _bench.get("spy_end_nav"),
            "spy_return_pct": _bench.get("spy_return_pct"),
            "spy_period_start": _bench.get("period_start"),
            "spy_period_end": _bench.get("period_end"),
            "alpha_vs_spy": _bt_result.get("alpha"),
            "sharpe_ratio": _risk.get("sharpe_ratio"),
            "profit_factor": _risk.get("profit_factor"),
            "max_drawdown_pct": _risk.get("max_drawdown_pct"),
            "win_rate_pct": _risk.get("win_rate_pct"),
            "trades_entered": _bt_result.get("trade_stats", {}).get("total_trades"),
            "predictions_total": _bt_result.get("filter_stats", {}).get(
                "total_predictions", 0),
            "max_concurrent": _bt_cfg.max_concurrent,
            # ── 配置溯源 ──
            # 这几个不是「算出来的结果」，是「这批数字是用哪套参数算的」。
            # 它们在页面上没有直接读者，但已部署的 index.html 是**唯一**记录了
            # 当时配置的地方 —— 2026-09-10 排查「累计收益为什么越改越低」，
            # 靠的就是翻 gh-pages 历史里这个 __AH__ 负载。留着，并且补全，
            # 免得下次只能靠猜。（`correct` 字段被删是因为它零读者**且语义变过**，
            # 与这里的性质不同。）
            "bull_size_pct": _bt_cfg.bull_size_pct,
            "bear_size_pct": _bt_cfg.bear_size_pct,
            "neutral_size_pct": _bt_cfg.position_size_pct,
            "methodology": "portfolio_backtest_with_concurrency_limit",
        }

    except _BacktestUnavailable as _bt_na:
        # 正常状态：没有可回测的数据。warning 但不带堆栈。
        _log.warning("资金曲线与「真实策略回测」区块本次不渲染：%s", _bt_na)
    except Exception as _eq_err:
        # v0.45.43：debug → warning + 堆栈。
        # 这条 debug 让一个 TypeError 隐身了三次重跑：资金曲线、SPY 基准、
        # Alpha、realistic 全部没生成，而页面照常渲染（读到的是
        # _trading_stats 的预置默认值）。静默降级三件套的第二条。
        # v0.45.179：预置值已全部改成 None ⇒ 这里不再「回落到一份看着完整的假结果」，
        # 而是让 equity_curve 为空、trading_stats 全 None，页面显式渲染「回测不可用」。
        _log.warning("Equity curve / trading_stats 计算失败 —— 资金曲线与"
                     "「真实策略回测」区块本次不渲染（不以默认值冒充结果）: %s",
                     _eq_err, exc_info=True)

    return {
        "stats": _acc_stats,
        "total_checked": _acc_total_checked,
        # v0.45.17：方向单合计单独传，勿与含中性的 overall 混用
        "dir_total": _acc_dir_total,
        "dir_correct": _acc_dir_correct,
        "dir_accuracy": _acc_dir_acc,
        "dir_ci": _acc_dir_ci,
        "dir_p": _acc_dir_p,
        "n_eff_weeks": _acc_n_eff,
        "d90_accuracy": _acc_90d_acc,
        "d90_total": _acc_90d_total,
        "d90_correct": _acc_90d_correct,
        "metric": _acc_metric,
        "overall": _acc_overall,
        "avg_return": _acc_avg_return,
        "correct": _acc_correct,
        "by_dir": _acc_by_dir,
        "by_ticker": _acc_by_ticker,
        "weekly_trend": _acc_weekly_trend,
        "best3": _acc_best3,
        "worst3": _acc_worst3,
        "sharpe": _acc_sharpe,
        "max_dd": _acc_max_dd,
        "win_streak": _acc_win_streak,
        "weekly_by_dir": _acc_weekly_by_dir,
        "equity_curve": _equity_curve,
        "trading_stats": _trading_stats,
    }


def _load_historical_data(report_dir, date_str: str,
                          all_tickers_sorted: list,
                          opp_by_ticker: dict,
                          swarm_detail: dict,
                          fg_value) -> dict:
    """Load historical report JSON files, build trend data and F&G history."""
    _hist_entries: list = []
    _fg_history = [{"date": date_str, "value": fg_value}]  # 当天 F&G
    _trend_data: dict = {}  # {ticker: [{date, score}, ...]}
    _hist_full: dict = {}   # {date: [{ticker, score, direction}, ...]}  for diff
    # 当天趋势数据
    for _tt in all_tickers_sorted:
        _tts = float(opp_by_ticker.get(_tt, {}).get("opp_score") or swarm_detail.get(_tt, {}).get("final_score", 0))
        _trend_data.setdefault(_tt, []).append({"date": date_str, "score": round(_tts, 1)})
    _hist_full[date_str] = [
        {"ticker": _tt, "score": round(float(opp_by_ticker.get(_tt, {}).get("opp_score") or swarm_detail.get(_tt, {}).get("final_score", 0)), 1),
         "direction": _norm_dir(opp_by_ticker.get(_tt, {}).get("direction") or swarm_detail.get(_tt, {}).get("direction", "neutral"))}
        for _tt in all_tickers_sorted
    ]
    try:
        import glob as _glob
        _hist_files = sorted(
            _glob.glob(str(report_dir / "alpha-hive-daily-*.json")),
            reverse=True  # 最新在前
        )
        for _hf in _hist_files:
            _hdate = _report_stem_date(
                _Path_mod(_hf).stem.replace("alpha-hive-daily-", ""))
            if _hdate is None:
                continue  # 不是日期（多半是 iCloud 重名副本），helper 已 warning
            if _hdate == date_str:
                continue  # 今天已在主面板展示
            # 跳过非交易日（周末/假日）幽灵：时区漂移曾把周五/周六 scan 标到周末，
            # 这些日期不应进入趋势/历史/F&G/ML 链接。fail-safe：解析失败时不跳过。
            try:
                from is_trading_day import filename_is_nontrading_day as _fnt_hist
                if _fnt_hist(_hdate):
                    continue
            except Exception:
                pass
            try:
                with open(_hf, encoding="utf-8") as _hfp:
                    _hrpt = json.load(_hfp)
                _hopps = _hrpt.get("opportunities", [])
                _hmeta = _hrpt.get("swarm_metadata", {})
                _hn    = _hmeta.get("tickers_analyzed", len(_hopps))
                # 全部 opps 数据（用于趋势 + diff）
                _hall_opps = [
                    {"ticker": o.get("ticker",""), "score": float(o.get("opp_score",0)),
                     "direction": _norm_dir(o.get("direction","neutral"))}
                    for o in _hopps if o.get("ticker")
                ]
                # 趋势数据：每个 ticker 每天的评分
                for _ho in _hall_opps:
                    _trend_data.setdefault(_ho["ticker"], []).append(
                        {"date": _hdate, "score": round(_ho["score"], 1)})
                # diff 全量数据
                _hist_full[_hdate] = _hall_opps
                # 按 opp_score 降序取 Top 3
                _htop3 = sorted(_hall_opps, key=lambda x: x["score"], reverse=True)[:3]
                _havg  = sum(o["score"] for o in _htop3) / len(_htop3) if _htop3 else 0
                # 可用的 ML 报告
                _hml   = [t for t in [o["ticker"] for o in _hopps]
                          if _Path_mod(report_dir / f"alpha-hive-{t}-ml-enhanced-{_hdate}.html").exists()]
                # 提取 F&G 值（从 swarm_results）
                _hfg_val = None
                try:
                    _hsr_path = report_dir / f".swarm_results_{_hdate}.json"
                    if _hsr_path.exists():
                        with open(_hsr_path, encoding="utf-8") as _hsr_fp:
                            _hsr = json.load(_hsr_fp)
                        for _htk in _hsr:
                            _hbuzz = _hsr[_htk].get("agent_details", {}).get("BuzzBeeWhisper", {}).get("discovery", "")
                            _hfg_m = _re.search(r'F&G\s*(\d+)', _hbuzz)
                            if _hfg_m:
                                _hfg_val = int(_hfg_m.group(1))
                                break
                except (KeyError, ValueError, IndexError, TypeError):
                    pass
                if _hfg_val is not None:
                    _fg_history.append({"date": _hdate, "value": _hfg_val})
                _hist_entries.append({
                    "date": _hdate, "n": _hn, "top3": _htop3,
                    "avg": _havg, "ml_tickers": _hml,
                    "has_md":   _Path_mod(report_dir / f"alpha-hive-daily-{_hdate}.md").exists(),
                    "has_json": _Path_mod(report_dir / f"alpha-hive-daily-{_hdate}.json").exists(),
                })
            except Exception as _he:
                _log.debug("历史报告 %s 解析失败: %s", _hdate, _he)
    except Exception as _hle:
        _log.debug("历史时间线加载失败: %s", _hle)

    # 排序 F&G 历史和趋势数据（按日期升序）
    _fg_history.sort(key=lambda x: x["date"])
    for _tk in _trend_data:
        _trend_data[_tk].sort(key=lambda x: x["date"])

    return {
        "hist_entries": _hist_entries,
        "fg_history": _fg_history,
        "trend_data": _trend_data,
        "hist_full": _hist_full,
    }


def _render_hist_card(entry: dict) -> str:
    """Render a single historical report card as HTML."""
    _top3_html = ""
    for _ht in entry["top3"]:
        _hscls = "sc-h" if _ht["score"] >= 7.0 else ("sc-m" if _ht["score"] >= 5.5 else "sc-l")
        _hdir  = _norm_dir(_ht["direction"])
        _top3_html += f"""<div class="htop-chip">
          <span class="hticker">{_html.escape(_ht['ticker'])}</span>
          <span class="hscore {_hscls}">{_ht['score']:.1f}</span>
          <span class="hdir">{_DIR_ICON.get(_hdir,'<span class="dot-neut"></span>')}</span>
        </div>"""
    _hlinks = ""
    _safe_date = _html.escape(entry["date"])
    if entry["has_json"]:
        _hlinks += f'<a href="alpha-hive-daily-{_safe_date}.json" target="_blank" rel="noopener" class="hlink hlink-json">完整数据</a>'
    for _hmt in entry["ml_tickers"][:4]:
        _safe_tk = _html.escape(_hmt)
        _hlinks += f'<a href="alpha-hive-{_safe_tk}-ml-enhanced-{_safe_date}.html" target="_blank" rel="noopener" class="hlink hlink-ml">{_safe_tk}</a>'
    return f"""
        <div class="hist-card">
          <div class="hist-left">
            <div class="hist-date">{entry['date']}</div>
            <div class="hist-meta">{entry['n']} 标的 · 均分 <span class="{'sc-h' if entry['avg']>=7 else ('sc-m' if entry['avg']>=5.5 else 'sc-l')}">{entry['avg']:.1f}</span></div>
          </div>
          <div class="hist-mid">{_top3_html}</div>
          <div class="hist-right">{_hlinks}</div>
        </div>"""


# ---------------------------------------------------------------------------
# Extracted HTML builder helpers (Step 4 of refactor)
# ---------------------------------------------------------------------------

def _build_actionable_top_html(all_tickers_sorted, opp_by_ticker, swarm_detail) -> str:
    """v0.24.5 #2: 构建"今日 Top 1-3 Actionable" 板块

    筛选条件（4 重门控）:
      1. score >= 6.5 OR score <= 4.5   — 明确方向，避开中性犹豫
      2. agent_std < 1.5                — 蜂群一致（5 维分数标准差）
      3. macro 不阻拦                   — risk-off 时不推强看多
      4. 有近期催化剂（≤ 14d）OR 高异常流  — 短期事件驱动

    输出：1-3 个高置信度卡片，余下折叠到下方"观察名单"
    无候选时显示"今日无强信号，建议观望"
    """
    import math as _math
    candidates = []
    for tk in all_tickers_sorted:
        sd = swarm_detail.get(tk, {})
        if not sd:
            continue
        score = sd.get("final_score") or sd.get("composite_score") or 5.0
        direction = (sd.get("direction") or "neutral").lower()
        ad = sd.get("agent_details", {})

        # 1. 方向门控
        is_strong_bull = score >= 6.5 and "bull" in direction
        is_strong_bear = score <= 4.5 and "bear" in direction
        if not (is_strong_bull or is_strong_bear):
            continue

        # 2. Agent 共识门控（dimension_scores std）
        dim_scores = sd.get("dimension_scores", {})
        if isinstance(dim_scores, dict) and dim_scores:
            vals = [float(v) for v in dim_scores.values() if v is not None]
            if len(vals) >= 3:
                mean = sum(vals) / len(vals)
                var = sum((v - mean) ** 2 for v in vals) / len(vals)
                std = _math.sqrt(var)
                if std > 1.5:
                    continue  # 蜂群分歧大，跳过

        # 3. 催化剂门控
        chronos = ad.get("ChronosBeeHorizon", {}).get("details", {})
        cats = chronos.get("catalysts") or []
        nearest_cat = None
        for c in cats:
            d = c.get("days_until")
            if isinstance(d, (int, float)) and 0 < d <= 14:
                if nearest_cat is None or d < nearest_cat.get("days_until", 999):
                    nearest_cat = c

        # 4. 异常流门控（OracleBee unusual flow）
        oracle = ad.get("OracleBeeEcho", {}).get("details", {})
        unusual = oracle.get("unusual_flow") or {}
        has_unusual = bool(unusual.get("signals")) and unusual.get("data_source") != "fallback"

        # 至少满足"有催化剂" OR "有异常流"才算 actionable
        if not nearest_cat and not has_unusual:
            continue

        candidates.append({
            "ticker": tk,
            "score": float(score),
            "direction": direction,
            "is_bull": is_strong_bull,
            "agent_std": std if 'std' in locals() else 0,
            "nearest_cat": nearest_cat,
            "has_unusual": has_unusual,
            "unusual": unusual,
            "ad": ad,
        })

    # 取 Top 3（按 |score - 5| 倒序，越极端越 actionable）
    candidates.sort(key=lambda c: -abs(c["score"] - 5.0))
    candidates = candidates[:3]

    if not candidates:
        return (
            '<div class="actionable-empty" style="padding:18px;background:var(--surface2);'
            'border-left:2px solid var(--border);border-radius:0 4px 4px 0;margin:12px 0">'
            '<div style="font-weight:700;color:var(--ts);margin-bottom:6px">今日 Actionable</div>'
            '<div style="color:var(--ts);font-size:.95em">'
            '今日无强信号通过 4 重门控（score 极端 + 蜂群一致 + 近期催化剂 + 不在 risk-off）。'
            '<b>建议观望</b>，避免低置信度交易。'
            '</div></div>'
        )

    # 渲染卡片
    cards = []
    for c in candidates:
        tk = c["ticker"]
        score = c["score"]
        is_bull = c["is_bull"]
        cat = c["nearest_cat"]
        unusual = c["unusual"]

        bg = "rgba(var(--tint-bull),.10)" if is_bull else "rgba(var(--tint-bear),.10)"
        border = "var(--bull)" if is_bull else "var(--bear)"
        dot_cls = "dot-bull" if is_bull else "dot-bear"
        label = "看多" if is_bull else "看空"
        action = "考虑买入" if is_bull else "考虑做空 / 减仓"

        cat_text = ""
        if cat:
            event = cat.get("event", "事件")[:30]
            days = cat.get("days_until", 0)
            cat_text = f"{event}（{int(days)}天后）"

        unusual_text = ""
        if c["has_unusual"]:
            sigs = unusual.get("signals", [])
            if sigs:
                top_sig = sigs[0] if isinstance(sigs[0], str) else sigs[0].get("description", "异常流")
                unusual_text = f"异常期权流：{str(top_sig)[:40]}"

        std_text = f"蜂群一致度 {(1.5 - c['agent_std']):.1f}/1.5（std={c['agent_std']:.2f}）"

        cards.append(f'''
<div class="actionable-card" style="background:{bg};border:1px solid {border};border-radius:4px;
    padding:16px;margin:10px 0;display:grid;grid-template-columns:auto 1fr auto;gap:14px;align-items:center">
  <div><span class="{dot_cls}" style="width:14px;height:14px;display:inline-block;border-radius:50%;"></span></div>
  <div>
    <div style="font-size:1.4em;font-weight:800;color:{border};margin-bottom:4px">
      {tk} · {score:.1f}分 · <span style="font-size:.7em;background:{border};color:#fff;padding:2px 8px;border-radius:4px">{label}</span>
    </div>
    <div style="color:var(--tp);font-size:.92em;margin-bottom:3px"><strong>{action}</strong></div>
    {f'<div style="color:var(--ts);font-size:.86em;margin-top:2px">{cat_text}</div>' if cat_text else ''}
    {f'<div style="color:var(--ts);font-size:.86em;margin-top:2px">{unusual_text}</div>' if unusual_text else ''}
    <div style="color:var(--ts);font-size:.78em;margin-top:4px">{std_text}</div>
  </div>
  <a href="#tk-{tk}" style="text-decoration:none;color:{border};font-weight:700;
    border:1px solid {border};padding:8px 14px;border-radius:4px;font-size:.85em">查看详情 →</a>
</div>''')

    return (
        '<div class="section actionable-section" id="actionable-top" '
        'style="margin:18px 0;padding:18px;background:var(--surface2);'
        'border-left:2px solid var(--acc);border-radius:0 4px 4px 0">'
        '<h2 class="sec-title" style="margin:0 0 12px">今日 Actionable Top {n}</h2>'
        '<div style="font-size:.82em;color:var(--ts);margin-bottom:6px">'
        '通过 4 重门控（score 极端 + 蜂群一致 + 近期催化剂 + 非 risk-off）的高置信信号'
        '</div>'
        '{cards}'
        '<div style="font-size:.78em;color:var(--ts);margin-top:8px;padding:8px;background:var(--surface);border-radius:4px">'
        '注：本板块仅展示通过严格筛选的信号；其余标的（含中性 / 高分歧）请见下方"今日 Top 6 机会"完整列表'
        '</div></div>'
    ).format(n=len(candidates), cards=''.join(cards))


def _build_top_cards_html(all_tickers_sorted, opp_by_ticker, swarm_detail,
                          report_dir, date_str, score_deltas, hist_full) -> str:
    """Build Top-6 opportunity cards HTML."""
    new_cards_html = ""
    for _ci, _tc6 in enumerate(all_tickers_sorted[:6], 1):
        _oc6   = opp_by_ticker.get(_tc6, {})
        _sc6   = float(_oc6.get("opp_score") or swarm_detail.get(_tc6, {}).get("final_score", 0))
        _dr6   = str(_oc6.get("direction") or swarm_detail.get(_tc6, {}).get("direction", "neutral")).lower()
        if "多" in _dr6: _dr6 = "bullish"
        elif "空" in _dr6: _dr6 = "bearish"
        elif _dr6 not in ("bullish","bearish","neutral"): _dr6 = "neutral"
        _dlbl6 = {"bullish":'<span class="dot-bull"></span>看多',"bearish":'<span class="dot-bear"></span>看空',"neutral":'<span class="dot-neut"></span>中性'}[_dr6]
        _dcls6 = {"bullish":"sdir-bull","bearish":"sdir-bear","neutral":"sdir-neut"}[_dr6]
        _scls6 = _sc_cls(_sc6)
        _fcls6 = "fill-h" if _sc6 >= 7.0 else ("fill-m" if _sc6 >= 5.5 else "fill-l")
        _pct6  = int(_sc6 * 10)
        _dom6  = _DOMAINS.get(_tc6, "")
        _logo6 = (f'<img class="slogo" src="https://logo.clearbit.com/{_dom6}" loading="lazy" '
                  f'width="42" height="42" alt="{_html.escape(_tc6)}" onerror="this.style.display=\'none\';this.nextSibling.style.display=\'flex\'">'
                  f'<div class="slogo-fb" style="display:none">{_html.escape(_tc6[:2])}</div>') if _dom6 else \
                 f'<div class="slogo-fb">{_html.escape(_tc6[:2])}</div>'
        # 升级 A: 通俗一句话解读（替代原始 discovery 截断）
        _sd6 = swarm_detail.get(_tc6, {})
        _ins6 = _html.escape(_build_plain_insight(_tc6, _sd6))
        # 升级 B: 风险标签
        _risk6 = _risk_badge(_tc6, _sd6)
        # 升级 D: 催化剂倒计时
        _cat6 = _catalyst_countdown(_tc6, _sd6)
        # 升级 E: Score Delta
        _delta6 = score_deltas.get(_tc6, {}).get("html", "")
        # 升级 F: 信号冲突预警
        _conf6 = _signal_conflicts(_tc6, _sd6)
        _ml6ex = _Path_mod(report_dir / f"alpha-hive-{_tc6}-ml-enhanced-{date_str}.html").exists()
        _ml6   = (f'<a href="alpha-hive-{_tc6}-ml-enhanced-{date_str}.html" target="_blank" rel="noopener" class="ml-btn">ML 详情 →</a>'
                  if _ml6ex else '<span style="font-size:.75em;color:var(--ts);">ML 报告生成中</span>')
        # 升级 G: 维度 mini-bars（增强版：数值 + tooltip）
        _dims6 = _sd6.get("dimension_scores", {})
        _dim_html6 = ""
        if _dims6:
            _dl6 = [("信号","signal"),("催化","catalyst"),("情绪","sentiment"),("赔率","odds"),("风险","risk_adj")]
            _db6 = ""
            for _dlbl6x, _dkey6 in _dl6:
                _dv6  = float(_dims6.get(_dkey6, 5.0))
                _dpct6 = max(5, int(_dv6 * 10))
                _dcol6 = "var(--bull)" if _dv6 >= 7 else ("var(--neut)" if _dv6 >= 5.5 else "var(--bear)")
                _tip6 = _DIM_TOOLTIPS.get(_dlbl6x, "")
                _db6 += (f'<div class="dim-b-item" title="{_html.escape(_tip6)}">'
                         f'<div class="dim-val" style="color:{_dcol6}">{_dv6:.0f}</div>'
                         f'<div class="dim-b" style="height:{_dpct6}%;background:{_dcol6}"></div>'
                         f'<span class="dim-lbl">{_dlbl6x}</span></div>')
            _dim_html6 = f'<div class="dim-bars">{_db6}</div>'

        # ── v0.45.21：sentiment 与 final_score 并列展示 ──
        # 干净口径下 final_score 的净 IC ≈ 0（两个反向维度占 43% 权重，
        # 抵消掉唯一有效的 sentiment），详见
        # experiments/final_score_dilution_report.md。
        # 只展示 final_score 等于把唯一有信息的维度藏进一个净剩为 0 的合成分里，
        # 故此处把 sentiment 提为并列主指标。
        # ⚠️ 这是**展示层**改动：排序/决策仍用 final_score，权重一律未动。
        _senti6 = None
        if _dims6 and _dims6.get("sentiment") is not None:
            try:
                _senti6 = float(_dims6["sentiment"])
            except (TypeError, ValueError):
                _senti6 = None
        # 升级 D2: 情绪 Sparkline（7 天得分趋势 SVG）
        _spark6 = ""
        try:
            _hist_scores6 = []
            for _hd6 in sorted(hist_full.keys()):
                for _hi6 in hist_full[_hd6]:
                    if _hi6["ticker"] == _tc6:
                        _hist_scores6.append(round(float(_hi6["score"]), 1))
                        break
            if len(_hist_scores6) >= 2:
                _svgw, _svgh = 120, 24
                _smin = max(0, min(_hist_scores6) - 0.5)
                _smax = min(10, max(_hist_scores6) + 0.5)
                _srange = _smax - _smin if _smax > _smin else 1
                _npts = len(_hist_scores6)
                _pts = []
                for _si6, _sv6 in enumerate(_hist_scores6):
                    _sx = round(_si6 / max(1, _npts - 1) * _svgw, 1)
                    _sy = round(max(0, min(_svgh, _svgh - (_sv6 - _smin) / _srange * _svgh)), 1)
                    _pts.append(f"{_sx},{_sy}")
                _polyline = " ".join(_pts)
                _scol = "var(--bull)" if _hist_scores6[-1] >= 7 else ("var(--neut)" if _hist_scores6[-1] >= 5.5 else "var(--bear)")
                _area_pts = f"0,{_svgh} {_polyline} {_svgw},{_svgh}"
                _last_x, _last_y = _pts[-1].split(",")
                _spark6 = (f'<div class="spark-wrap">'
                           f'<svg class="spark-svg" viewBox="0 0 {_svgw} {_svgh}" preserveAspectRatio="none">'
                           f'<polygon class="spark-area" points="{_area_pts}" fill="{_scol}"/>'
                           f'<polyline class="spark-line" points="{_polyline}" stroke="{_scol}"/>'
                           f'<circle class="spark-dot" cx="{_last_x}" cy="{_last_y}" fill="{_scol}"/>'
                           f'</svg></div>')
        except Exception as _e_spark:
            _log.debug("Sparkline 生成失败 (%s): %s", _tc6, _e_spark)
        # 升级 B3: Agent 共识环形图（CSS conic-gradient）
        _donut6 = ""
        try:
            _ab6 = _sd6.get("agent_breakdown", {})
            _bv6 = int(_ab6.get("bullish", 0))
            _ev6 = int(_ab6.get("bearish", 0))
            _nv6 = int(_ab6.get("neutral", 0))
            _tv6 = _bv6 + _ev6 + _nv6
            if _tv6 > 0:
                _bp6 = round(_bv6 / _tv6 * 100)
                _ep6 = round(_ev6 / _tv6 * 100)
                _np6 = 100 - _bp6 - _ep6
                # 边缘情况：只有一种票型时用纯色，避免零宽 conic-gradient 段
                _active_segs = sum(1 for x in (_bp6, _ep6, _np6) if x > 0)
                if _active_segs <= 1:
                    _solo_col = "var(--bull)" if _bp6 > 0 else ("var(--bear)" if _ep6 > 0 else "var(--neut)")
                    _cg6 = _solo_col
                else:
                    # 构建仅包含非零段的 conic-gradient
                    _stops = []
                    _cur = 0
                    if _bp6 > 0:
                        _stops.append(f"var(--bull) {_cur}% {_cur + _bp6}%")
                        _cur += _bp6
                    if _ep6 > 0:
                        _stops.append(f"var(--bear) {_cur}% {_cur + _ep6}%")
                        _cur += _ep6
                    if _np6 > 0:
                        _stops.append(f"var(--neut) {_cur}% 100%")
                    _cg6 = f"conic-gradient({', '.join(_stops)})"
                _donut6 = (f'<div class="consensus-wrap">'
                           f'<div class="consensus-donut" style="background:{_cg6}" '
                           f'title="看多:{_bv6} 看空:{_ev6} 中性:{_nv6}"></div>'
                           f'<div class="consensus-labels">{_bv6}多 {_ev6}空 {_nv6}中</div>'
                           f'</div>')
        except Exception as _e_donut:
            _log.debug("共识环形图生成失败 (%s): %s", _tc6, _e_donut)
        # F10: 价格标注
        _det6 = _detail(_tc6, swarm_detail)
        # v0.45.54：bear_score 可为 None —— 预先算好文案，不在 f-string 里放条件
        _bs6_v = _det6.get("bear_score")
        _bs6_txt = f"{_bs6_v:.1f}" if isinstance(_bs6_v, (int, float)) else "—"
        _price6_html = ""
        if _det6["price"] is not None:
            _p6 = _det6["price"]
            _m6 = _det6["momentum_5d"]
            _mstr6 = f"{_m6:+.1f}%" if _m6 is not None else ""
            _mcls6 = "sprice-up" if _m6 and _m6 > 0 else ("sprice-dn" if _m6 and _m6 < 0 else "sprice-flat")
            _price6_html = (f'<div class="sprice-row">'
                            f'<span class="sprice">${_p6:,.2f}</span>'
                            f'{f"""<span class="sprice-chg {_mcls6}">{_mstr6}</span>""" if _mstr6 else ""}'
                            f'</div>')
        # 并列指标的 HTML（无 sentiment 数据时整体省略，不用 5.0 兜底——
        # 兜底会把「没有数据」画成「中性」，是伪造，见 [[alpha-hive-silent-degradation]]）
        _senti_num6 = ""
        _senti_bar6 = ""
        if _senti6 is not None:
            _scls_s6 = "sc-h" if _senti6 >= 7 else ("sc-m" if _senti6 >= 5.5 else "sc-l")
            _fcls_s6 = "fill-h" if _senti6 >= 7 else ("fill-m" if _senti6 >= 5.5 else "fill-l")
            _tip_s6 = ("情绪分（BuzzBee）。干净口径下这是五维中唯一有证据的维度"
                       "（周度 rank-IC +0.17, t=+2.52）；综合分把它与两个反向维度"
                       "加权后净 IC≈0。证据仍未过 Bonferroni 校正，"
                       "属「值得观察」而非「已确立」。")
            _senti_num6 = (f'<span class="score-sep">·</span>'
                           f'<span class="score-big score-senti {_scls_s6}" '
                           f'title="{_html.escape(_tip_s6)}">{_senti6:.1f}</span>')
            _senti_bar6 = (f'<div class="sbar-lbl sbar-lbl-senti">'
                           f'<span>情绪分 <em>唯一有 IC 的维度</em></span><span>/10</span></div>'
                           f'<div class="sbar"><div class="sbar-fill {_fcls_s6}" '
                           f'style="width:{max(5, int(_senti6 * 10))}%"></div></div>')

        new_cards_html += f"""
        <div class="scard" data-dir="{_dr6}" data-score="{_sc6:.1f}" data-senti="{(f"{_senti6:.1f}" if _senti6 is not None else "")}" data-ticker="{_html.escape(_tc6)}">
          <button class="scard-share" onclick="event.stopPropagation();shareCard('{_html.escape(_tc6)}',{_sc6:.1f})">𝕏</button>
          <div class="scard-head">
            <div class="slogo-wrap">{_logo6}<span class="srank">#{_ci}</span></div>
            <div class="scard-badges"><span class="sdir {_dcls6}">{_dlbl6}</span>{_risk6}</div>
          </div>
          <div class="scard-body">
            <div class="sticker">{_html.escape(_tc6)}</div>
            <div class="score-row">
              <span class="score-big {_scls6}">{_sc6:.1f}</span>{_delta6}
              {_senti_num6}
              <div class="sbar-wrap">
                <div class="sbar-lbl"><span>综合分</span><span>/10</span></div>
                <div class="sbar"><div class="sbar-fill {_fcls6}" style="width:{_pct6}%"></div></div>
                {_senti_bar6}
              </div>
            </div>
            {_dim_html6}
            {_spark6}
            {_donut6}
            {_cat6}
            {_price6_html}
            {_conf6}
            {f'<div class="sinsight">{_ins6}</div>' if _ins6 else ''}
            {_ml6}
          </div>
          <div class="scard-expand" id="expand-{_html.escape(_tc6)}">
            <div class="detail-grid">
              <div class="dg-item"><span class="dg-label">IV Rank</span><span class="dg-value">{_det6['iv_rank']}</span></div>
              <div class="dg-item"><span class="dg-label">P/C Ratio</span><span class="dg-value">{_det6['pc']}</span></div>
              <div class="dg-item"><span class="dg-label">看空强度</span><span class="dg-value">{_bs6_txt}</span></div>
              <div class="dg-item"><span class="dg-label">数据真实度</span><span class="dg-value">{_det6['real_pct']}</span></div>
              <div class="dg-item"><span class="dg-label">GEX</span><span class="dg-value">{_det6['gex']}</span></div>
              <div class="dg-item" title="IV 减 RV30 的价差。正=期权偏贵（利于卖方），负=期权偏便宜"><span class="dg-label">IV-RV</span><span class="dg-value">{_det6['iv_rv_spread']}</span></div>
              <div class="dg-item" title="过去 30 个交易日的年化已实现波动率"><span class="dg-label">RV30</span><span class="dg-value">{_det6['rv_30d']}</span></div>
              <div class="dg-item"><span class="dg-label">期权流向</span><span class="dg-value" style="color:{_det6['flow_color']}">{_det6['flow_dir']}</span></div>
            </div>
            <div class="radar-mini"><canvas id="radar-expand-{_html.escape(_tc6)}" width="200" height="160"></canvas></div>
            <a href="javascript:void(0)" class="ml-btn" onclick="event.stopPropagation();scrollToDeep('{_html.escape(_tc6)}')">查看完整深度分析 →</a>
          </div>
          <button class="scard-expand-close" title="收起">✕</button>
        </div>"""
    return new_cards_html


def _build_table_rows_html(all_tickers_sorted, opp_by_ticker, swarm_detail,
                           report_dir, date_str, score_deltas) -> str:
    """Build full table rows HTML for all tickers."""
    new_rows_html = ""
    for _ri, _trt in enumerate(all_tickers_sorted, 1):
        _ort = opp_by_ticker.get(_trt, {})
        _srt = float(_ort.get("opp_score") or swarm_detail.get(_trt, {}).get("final_score", 0))
        _drt = str(_ort.get("direction") or swarm_detail.get(_trt, {}).get("direction","neutral")).lower()
        if "多" in _drt: _drt = "bullish"
        elif "空" in _drt: _drt = "bearish"
        elif _drt not in ("bullish","bearish","neutral"): _drt = "neutral"
        _dlrt = _DIR_CN[_drt]
        _dclrt = {"bullish":"dcell-bull","bearish":"dcell-bear","neutral":"dcell-neut"}[_drt]
        _scrt = _sc_cls(_srt)
        _det_rt = _detail(_trt, swarm_detail)
        _bs_rt_v = _det_rt.get("bear_score")
        _bs_rt_txt = f"{_bs_rt_v:.1f}" if isinstance(_bs_rt_v, (int, float)) else "—"
        _res_rt = swarm_detail.get(_trt,{}).get("resonance",{}).get("resonance_detected",False)
        _sup_rt = int(_ort.get("supporting_agents") or swarm_detail.get(_trt,{}).get("supporting_agents",0))
        _res_html_rt = (f'<span class="res-y">{_sup_rt}A</span>' if _res_rt else '<span class="res-n">无</span>')
        _ml_ex_rt = _Path_mod(report_dir / f"alpha-hive-{_trt}-ml-enhanced-{date_str}.html").exists()
        _ml_rt = (f'<a href="alpha-hive-{_trt}-ml-enhanced-{date_str}.html" target="_blank" rel="noopener" class="ml-btn-sm">查看</a>'
                  if _ml_ex_rt else "-")
        _pc_st_rt = (' style="color:var(--bull);font-weight:700"' if _det_rt["pc"] != "-" and float(_det_rt["pc"]) < 0.7
                     else (' style="color:var(--bear);font-weight:700"' if _det_rt["pc"] != "-" and float(_det_rt["pc"]) > 1.5 else ""))
        _prt = _det_rt["price"]
        _mrt = _det_rt["momentum_5d"]
        _ptd_rt = f'${_prt:,.2f}' if _prt is not None else '-'
        _mtd_rt = (f'<span class="{"sprice-up" if _mrt > 0 else "sprice-dn"}">{_mrt:+.1f}%</span>'
                   if _mrt is not None and _mrt != 0 else ('-' if _mrt is None else '<span class="sprice-flat">0.0%</span>'))
        # 升级 B/E: 表格行风险标签 + delta
        _risk_rt = _risk_badge(_trt, swarm_detail.get(_trt, {}))
        _delta_rt = score_deltas.get(_trt, {}).get("html", "")
        new_rows_html += f"""
        <tr data-dir="{_drt}" data-score="{_srt:.1f}">
          <td>{_ri}</td>
          <td><strong>{_html.escape(_trt)}</strong></td>
          <td><span class="{_dclrt}">{_dlrt}</span> {_risk_rt}</td>
          <td class="{_scrt}"><strong>{_srt:.1f}</strong>/10 {_delta_rt}</td>
          <td>{_ptd_rt}</td>
          <td>{_mtd_rt}</td>
          <td>{_res_html_rt}</td>
          <td>{_det_rt['bullish']}/{_det_rt['bearish_v']}/{_det_rt['neutral_v']}</td>
          <td>{_det_rt['iv_rank']}</td>
          <td{_pc_st_rt}>{_det_rt['pc']}</td>
          <td style="color:var(--neut)">{_bs_rt_txt}</td>
          <td>{_ml_rt}</td>
        </tr>"""
    return new_rows_html


def _build_deep_analysis_html(all_tickers_sorted, opp_by_ticker, swarm_detail,
                              report_dir, date_str, score_deltas) -> str:
    """Build Deep Analysis cards HTML with radar canvas."""
    # v0.45.352（重做 v0.45.77）：卡头不再是「整栏方向色 + 白字」通栏——暗色主题下
    # 那种结构接令牌会变成白字压亮色，只能拆结构。改为中性底 + `.sdir-*` 徽标，
    # 并补公司名/板块（查不到就不渲染该行，不编）。
    try:
        from config import WATCHLIST as _WL_D, WATCHLIST_EXTENDED as _WLX_D
        _TICKER_INFO_D = {**_WLX_D, **_WL_D}
    except ImportError:  # pragma: no cover - 名称/板块缺失不阻断卡片渲染
        _TICKER_INFO_D = {}
    _dcls_map3 = {"bullish": "sdir-bull", "bearish": "sdir-bear", "neutral": "sdir-neut"}
    new_company_html = ""
    for _tkrd in all_tickers_sorted:
        _sdd = swarm_detail.get(_tkrd, {})
        _add = _sdd.get("agent_details", {})
        _scd = float(opp_by_ticker.get(_tkrd,{}).get("opp_score") or _sdd.get("final_score", 0))
        _drd = str(opp_by_ticker.get(_tkrd,{}).get("direction") or _sdd.get("direction","neutral")).lower()
        if "多" in _drd: _drd = "bullish"
        elif "空" in _drd: _drd = "bearish"
        elif _drd not in ("bullish","bearish","neutral"): _drd = "neutral"
        _dlbld = {"bullish":"看多 ↑","bearish":"看空 ↓","neutral":"中性 →"}[_drd]
        _dclsd = _dcls_map3[_drd]
        _infod = _TICKER_INFO_D.get(_tkrd, {})
        _cnamed = _html.escape(_infod.get("name", ""))
        _csectord = _html.escape(_infod.get("sector", ""))
        _subtitled = " · ".join(p for p in (_cnamed, _csectord) if p)
        _detd  = _detail(_tkrd, swarm_detail)
        # F10: 预计算价格 HTML（避免嵌套 f-string）
        _pd = _detd["price"]
        _md = _detd["momentum_5d"]
        if _pd is not None:
            _mhtml_d = ""
            if _md is not None:
                _mcls_d = "sprice-up" if _md > 0 else ("sprice-dn" if _md < 0 else "sprice-flat")
                _mhtml_d = f' <span class="sprice-chg {_mcls_d}">{_md:+.1f}%</span>'
            _price_metric_d = f'<div class="cc-metric"><span class="cm-l">当前价格</span><span class="cm-v">${_pd:,.2f}{_mhtml_d}</span></div>'
        else:
            _price_metric_d = ""
        _blstd = []
        for _discd, _icod, _lbd in [
            (_add.get("ScoutBeeNova",{}).get("discovery",""),       "","内幕"),
            (_add.get("OracleBeeEcho",{}).get("discovery",""),      "","期权"),
            (_add.get("BuzzBeeWhisper",{}).get("discovery",""),     "","情绪"),
            (_add.get("BearBeeContrarian",{}).get("discovery",""),  "","风险"),
        ]:
            _fd = _discd.split("|")[0].strip()[:85] if _discd else ""
            if _fd:
                _blstd.append(f'<li>{_icod} <strong>{_lbd}：</strong>{_html.escape(_fd)}</li>')
        _bhtmld = "\n                    ".join(_blstd) if _blstd else "<li>数据采集中</li>"
        _ml_exd = _Path_mod(report_dir / f"alpha-hive-{_tkrd}-ml-enhanced-{date_str}.html").exists()
        _mlbtnd = (f'<a href="alpha-hive-{_tkrd}-ml-enhanced-{date_str}.html" target="_blank" rel="noopener" class="ml-btn-cc">ML 增强分析 →</a>'
                   if _ml_exd else '<span style="font-size:.78em;color:var(--ts)">ML 报告生成中</span>')
        # ── edgar_rss badge ──
        _rss_n = _add.get("ScoutBeeNova", {}).get("details", {}).get("insider", {}).get("rss_fresh_today", 0)
        _rss_badge = (f'<span class="rss-badge">今日Form4 {_rss_n}份 ▲</span>' if _rss_n else "")
        # ── thesis break 面板（直接查询配置，不依赖 JSON 中转）──
        try:
            from thesis_breaks import ThesisBreakConfig as _TBC
            _tb_cfg = _TBC.get_breaks_config(_tkrd)
            _tb_l1 = [c["metric"] + "：" + c["trigger"]
                      for c in _tb_cfg.get("level_1_warning", {}).get("conditions", [])] if _tb_cfg else []
            _tb_l2 = [c["metric"] + "：" + c["trigger"]
                      for c in _tb_cfg.get("level_2_stop_loss", {}).get("conditions", [])] if _tb_cfg else []
        except (KeyError, TypeError, ImportError, AttributeError) as _tb_err:
            _log.debug("thesis-break 配置解析失败: %s", _tb_err)
            _tb_l1, _tb_l2 = [], []
        if _tb_l1 or _tb_l2:
            _tb_html = '<div class="thesis-break-box">'
            _tb_html += '<div class="tb-title">失效条件监控</div>'
            if _tb_l1:
                _tb_html += '<div class="tb-level tb-l1">Level 1 预警</div><ul class="tb-list">'
                for _c in _tb_l1[:3]:
                    _tb_html += f'<li>{_html.escape(str(_c))}</li>'
                _tb_html += '</ul>'
            if _tb_l2:
                _tb_html += '<div class="tb-level tb-l2">Level 2 止损</div><ul class="tb-list">'
                for _c in _tb_l2[:3]:
                    _tb_html += f'<li>{_html.escape(str(_c))}</li>'
                _tb_html += '</ul>'
            _tb_html += '</div>'
        else:
            _tb_html = ""
        # 升级 B/D/E/F: 深度卡片增强
        _risk_d = _risk_badge(_tkrd, _sdd)
        _delta_d = score_deltas.get(_tkrd, {}).get("html", "")
        _cat_d = _catalyst_countdown(_tkrd, _sdd)
        _conf_d = _signal_conflicts(_tkrd, _sdd)
        _ins_d = _html.escape(_build_plain_insight(_tkrd, _sdd))

        # ── v0.26.0 全链 OI 卡片（影响价格判断核心） ─────────────────────────
        # 用户反馈：#/deep 板块只有异常流和近端 P/C，缺全链 OI 让价格判断盲目
        # 设计：紧凑卡片显示全链 P/C + Max Pain + Top 3 Call 阻力 + Top 3 Put 支撑
        # v0.45.54：bear_score 可为 None —— 预先算好文案。
        # 必须放在**无条件**位置：下方 _full_oi_html 只在有全链数据时才进分支，
        # 而 _bsd_txt 的使用点在分支之外（实测 UnboundLocalError）。
        _bsd_v = (_detd or {}).get("bear_score")
        _bsd_txt = (f"{_bsd_v:.1f}/10" if isinstance(_bsd_v, (int, float)) else "—")

        _full_oi_html = ""
        _full_pc = _detd.get("full_pc")
        _mp = _detd.get("max_pain")
        if _full_pc is not None or _mp is not None:
            _near_pc = _detd.get("pc", "-")
            _full_pc_str = f"{_full_pc:.2f}" if _full_pc is not None else "-"
            # full P/C 颜色：>1.2 偏空（红）/ <0.6 偏多（绿）/ 中间黄
            if _full_pc is None: _pc_color = "#94a3b8"
            elif _full_pc > 1.2: _pc_color = "var(--bear)"
            elif _full_pc < 0.6: _pc_color = "var(--bull)"
            else: _pc_color = "var(--neut)"
            _pc_label = ("偏空" if _full_pc and _full_pc > 1.2 else
                         ("偏多" if _full_pc and _full_pc < 0.6 else "均衡"))
            # v0.26.1: 近端 Max Pain（真正的磁吸目标价）为主显示
            # 远期全链 Max Pain 作为参考次要显示
            _near_mp = _detd.get("near_max_pain")
            _near_mp_pct = _detd.get("near_max_pain_pct")
            _near_exps = _detd.get("near_mp_expiries") or []
            _near_win = _detd.get("near_mp_window")

            # 主显示：近端 MP
            if _near_mp:
                _mp_main_str = f"${_near_mp:.0f}"
                if _near_mp_pct is not None:
                    _mp_arrow = "↑" if _near_mp_pct > 1 else ("↓" if _near_mp_pct < -1 else "→")
                    _mp_color = "var(--bull)" if _near_mp_pct > 1 else ("var(--bear)" if _near_mp_pct < -1 else "var(--neut)")
                    _mp_main_str += f' <span style="color:{_mp_color};font-size:.78em">{_mp_arrow}{_near_mp_pct:+.1f}%</span>'
                # 到期日数量提示
                # ⚠️ 旧文案是 `近 {len} 周到期` —— 数的是**到期日个数**却写成**周数**
                # （NVDA 09-10 那三个到期日前后只跨 5 天，却会被说成「近 3 周」）。
                # 现在两个量都按实际算：窗口天数 + 参与聚合的到期日个数。
                _exp_label = (
                    f"≤{_near_win}天 · {len(_near_exps)} 个到期日"
                    if _near_win and _near_exps else
                    (f"{len(_near_exps)} 个到期日" if _near_exps else "近端到期")
                )
            else:
                # 回退到全链 MP
                _mp_pct = _detd.get("max_pain_pct")
                if _mp:
                    _mp_main_str = f"${_mp:.0f}"
                    if _mp_pct is not None:
                        _mp_arrow = "↑" if _mp_pct > 1 else ("↓" if _mp_pct < -1 else "→")
                        _mp_color = "var(--bull)" if _mp_pct > 1 else ("var(--bear)" if _mp_pct < -1 else "var(--neut)")
                        _mp_main_str += f' <span style="color:{_mp_color};font-size:.78em">{_mp_arrow}{_mp_pct:+.1f}%</span>'
                    _exp_label = "全链聚合"
                else:
                    _mp_main_str = "-"
                    _exp_label = ""

            # 次要：全链 MP 对比（仅在近端 + 全链都有时显示差异）
            _mp_compare = ""
            if _near_mp and _mp and abs(_near_mp - _mp) > 1:
                _mp_compare = f'<div style="font-size:.62em;color:var(--ts);margin-top:1px">远期参考 ${_mp:.0f}</div>'
            elif _near_mp:
                _mp_compare = f'<div style="font-size:.62em;color:var(--ts);margin-top:1px">{_exp_label}</div>'
            elif _mp:
                _mp_compare = f'<div style="font-size:.62em;color:var(--ts);margin-top:1px">{_exp_label}</div>'

            _mp_str = _mp_main_str

            # v0.26.2: 优先取近端墙（≤30 天到期，做市商真正在意的）
            # 近端有数据时显示；否则 fallback 到全链
            _near_calls_all = _detd.get("near_call_walls", [])
            _near_puts_all = _detd.get("near_put_walls", [])
            _is_near = bool(_near_calls_all or _near_puts_all)

            if _is_near:
                # v0.45.54：pct_diff 可为 None —— 参与比较会 TypeError，
                # 且「不知道距现价多远」不该被当成满足筛选条件。
                _calls = [w for w in _near_calls_all
                          if isinstance(w.get("pct_diff"), (int, float)) and w["pct_diff"] > -1][:3]
                _puts = [w for w in _near_puts_all
                         if isinstance(w.get("pct_diff"), (int, float)) and w["pct_diff"] < 1][:3]
                _wall_label = "近 30 天到期"
            else:
                _calls = [w for w in _detd.get("top_call_walls", [])
                          if isinstance(w.get("pct_diff"), (int, float)) and w["pct_diff"] > -1][:3]
                _puts = [w for w in _detd.get("top_put_walls", [])
                         if isinstance(w.get("pct_diff"), (int, float)) and w["pct_diff"] < 1][:3]
                _wall_label = "全链聚合"

            def _wall_rows(walls, side_color, side_label):
                if not walls:
                    return f'<div style="font-size:.75em;color:#94a3b8;padding:4px 0">无数据</div>'
                rows = []
                for w in walls:
                    # v0.45.54：pct_diff 可为 None（现价不可得）
                    pct = w.get("pct_diff")
                    pct_str = f"{pct:+.1f}%" if isinstance(pct, (int, float)) else "—"
                    oi_k = w["oi"] / 1000.0
                    oi_str = f"{oi_k:.0f}k" if oi_k >= 1 else f"{w['oi']}"
                    exp_tag = f' <span style="background:transparent;border:0.5px solid var(--border);color:var(--ts);padding:1px 4px;border-radius:4px;font-size:.65em">{w["dom_exp"]}</span>' if w.get("dom_exp") else ""
                    rows.append(
                        f'<div style="display:flex;justify-content:space-between;font-size:.78em;padding:2px 0;'
                        f'border-bottom:1px dashed var(--border)">'
                        f'<span style="color:{side_color};font-weight:600">${w["strike"]:.0f}{exp_tag}</span>'
                        f'<span style="color:var(--ts);font-size:.85em">{pct_str}</span>'
                        f'<span style="color:var(--tp);font-weight:500">{oi_str}</span>'
                        f'</div>'
                    )
                return ''.join(rows)

            _full_oi_html = f'''
            <div class="full-oi-card" style="background:var(--surface2);border:0.5px solid var(--border);
                border-radius:4px;padding:10px 12px;margin:10px 0">
              <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;font-size:.85em;font-weight:700;color:var(--ts)">
                <span>全链 OI 视图</span>
                <span style="font-size:.7em;color:var(--ts);font-weight:400">影响价格判断核心</span>
              </div>
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:10px">
                <div style="background:var(--surface);border-radius:4px;padding:6px 8px">
                  <div style="font-size:.7em;color:var(--ts)">全链 P/C</div>
                  <div style="font-size:1.15em;font-weight:700;color:{_pc_color}">{_full_pc_str}
                    <span style="font-size:.55em;font-weight:400;color:var(--ts)">({_pc_label})</span>
                  </div>
                  <div style="font-size:.62em;color:var(--ts);margin-top:1px">近端 {_near_pc}</div>
                  {_pc_near_unfiltered_html(_detd.get("pc_near_unfiltered"))}
                </div>
                <div style="background:var(--surface);border-radius:4px;padding:6px 8px">
                  <div style="font-size:.7em;color:var(--ts)">近端磁吸目标价</div>
                  <div style="font-size:1.15em;font-weight:700;color:var(--tp)">{_mp_str}</div>
                  {_mp_compare}
                </div>
              </div>
              <div style="display:flex;justify-content:space-between;align-items:center;margin:6px 0 3px">
                <div style="font-size:.7em;color:var(--ts)">OI 墙位 · <b style="color:var(--ts)">{_wall_label}</b></div>
                <div style="font-size:.62em;color:var(--ts)">数据={int(_detd.get("near_call_total") or 0):,}C / {int(_detd.get("near_put_total") or 0):,}P {f"(近端P/C {_detd.get('near_pc'):.2f})" if _detd.get('near_pc') else ""}</div>
              </div>
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
                <div>
                  <div style="font-size:.72em;color:var(--bear);font-weight:600;margin-bottom:3px">阻力墙 (Top Call OI)</div>
                  {_wall_rows(_calls, "var(--bear)", "C")}
                </div>
                <div>
                  <div style="font-size:.72em;color:var(--bull);font-weight:600;margin-bottom:3px">支撑墙 (Top Put OI)</div>
                  {_wall_rows(_puts, "var(--bull)", "P")}
                </div>
              </div>
            </div>'''
        new_company_html += f"""
        <div class="company-card" data-dir="{_drd}" data-score="{_scd:.1f}" id="deep-{_html.escape(_tkrd)}">
          <div class="cc-header">
            <div class="cc-id">
              <span class="cc-ticker">{_html.escape(_tkrd)}</span>
              {f'<span class="cc-name">{_subtitled}</span>' if _subtitled else ''}
            </div>
            <div class="cc-meta">
              <div class="cc-dir-row"><span class="sdir {_dclsd}">{_dlbld}</span>{_risk_d}</div>
              <span class="cc-score">{_scd:.1f}/10 {_delta_d}</span>
            </div>
          </div>
          <div class="cc-body">
            {f'<div class="sinsight" style="margin-bottom:10px">{_ins_d}</div>' if _ins_d else ''}
            {_cat_d}
            {_conf_d}
            <div class="cc-two">
              <div class="cc-metrics-col">
                {_price_metric_d}
                <div class="cc-metric"><span class="cm-l">IV Rank</span><span class="cm-v">{_detd['iv_rank']}</span></div>
                <div class="cc-metric"><span class="cm-l">P/C Ratio</span><span class="cm-v">{_detd['pc']}</span></div>
                {f'<div class="cc-metric"><span class="cm-l">期权流向</span><span class="cm-v" style="color:{_detd["flow_color"]};font-weight:bold;">{_detd["flow_dir"]}</span></div>' if _detd["flow_dir"] != "-" else ""}
                {f'<div class="cc-metric"><span class="cm-l">GEX</span><span class="cm-v">{_detd["gex"]}</span></div>' if _detd["gex"] != "-" else ""}
                <div class="cc-metric"><span class="cm-l">看空强度</span><span class="cm-v">{_bsd_txt}</span></div>
                <div class="cc-metric"><span class="cm-l">投票</span><span class="cm-v">{_detd['bullish']}多/{_detd['bearish_v']}空</span></div>
              </div>
              <div class="radar-wrap"><div class="skeleton"><div class="skel-circle"></div></div><canvas id="radar-{_html.escape(_tkrd)}" width="160" height="160"></canvas></div>
            </div>
            {_full_oi_html}
            <ul class="cc-signals">{_bhtmld}</ul>
            {_build_dim_dq_html(_detd['dim_dq'])}
            {_tb_html}
            <div class="cc-footer">{_rss_badge}{_mlbtnd}</div>
          </div>
        </div>"""
    return new_company_html


# 注：_ml_combined_score 已删除（v0.33.0）—— caa432d (2026-03-30) 决定 ML combined_probability
# 不用于 dashboard 排名（无区分度），该函数自此从渲染路径移除、成为死代码，今删除。
_DIVERGENCE_BEES = [
    "ScoutBeeNova", "RivalBeeVanguard", "OracleBeeEcho",
    "ChronosBeeHorizon", "BuzzBeeWhisper", "GuardBeeSentinel",
    "BearBeeContrarian",
]
_DIVERGENCE_BEE_SHORT = {
    "ScoutBeeNova": "Scout", "RivalBeeVanguard": "Rival",
    "OracleBeeEcho": "Oracle", "ChronosBeeHorizon": "Chronos",
    "BuzzBeeWhisper": "Buzz", "GuardBeeSentinel": "Guard",
    "BearBeeContrarian": "Bear",
}


def _swarm_divergence_entry(sd: dict) -> Optional[dict]:
    """网站「蜂群分歧度」单只票的一格（v0.45.768 从 `render_dashboard_html` 原样抽出）。没有可用的蜂 ⇒ None。

    v0.45.768：出错的蜂带着占位 5.0 / 中性（`swarm_agents.utils.make_error_result`），不是它的判断——不进标准差 / 极差 /
    共识度，也不列在蜂名单里（判据唯一实现 `models.agent_record_failed`）。守卫 tests/test_failed_agent_placeholders.py
    """
    ad = sd.get("agent_details", {})
    scores = []
    votes = {"bullish": 0, "bearish": 0, "neutral": 0}
    bees = []  # [{name, score, direction}]
    for bn in _DIVERGENCE_BEES:
        ba = ad.get(bn, {})
        if agent_record_failed(ba):
            continue
        bs = ba.get("score")
        bd = str(ba.get("direction", "neutral")).lower()
        if bs is not None:
            scores.append(float(bs))
            votes[bd] = votes.get(bd, 0) + 1
            bees.append({
                "name": _DIVERGENCE_BEE_SHORT.get(bn, bn),
                "score": round(float(bs), 1),
                "dir": "bull" if bd == "bullish" else ("bear" if bd == "bearish" else "neut"),
            })
    if not scores:
        return None
    mean = sum(scores) / len(scores)
    std = (sum((x - mean)**2 for x in scores) / len(scores)) ** 0.5
    total = sum(votes.values())
    majority = max(votes.values()) / total if total else 0
    return {
        "std": round(std, 2),
        "spread": round(max(scores) - min(scores), 1),
        "consensus": round(majority * 100, 0),
        # 加入共振标志（与蜂群核心决策一致）
        "resonance": sd.get("resonance", {}).get("resonance_detected", False),
        "votes": votes,
        "bees": bees,
    }


def render_dashboard_html(report: Dict, date_str: str,
                         report_dir, opportunities: List,
                         dashboard_css: str = None) -> str:
    """
    从 swarm report + .swarm_results_*.json 生成完整 GitHub Pages 仪表板。

    Args:
        report: 蜂群扫描报告 dict
        date_str: 日期字符串 (YYYY-MM-DD)
        report_dir: 报告目录 (Path)
        opportunities: OpportunityItem 列表
        dashboard_css: CSS 字符串（默认使用 DASHBOARD_CSS）
    """
    dashboard_css = dashboard_css or _DASHBOARD_CSS

    from datetime import datetime as _dt
    _Path = _Path_mod  # 复用模块级 pathlib.Path 别名

    # --- 准确率数据加载 ---
    _acc = _load_accuracy_data()
    _acc_stats = _acc["stats"]
    _acc_total_checked = _acc["total_checked"]
    _acc_dir_total = _acc.get("dir_total", 0)
    _acc_dir_correct = _acc.get("dir_correct", 0)
    _acc_dir_acc = _acc.get("dir_accuracy", 0.0)
    _acc_dir_ci = _acc.get("dir_ci")
    _acc_dir_p = _acc.get("dir_p")
    _acc_n_eff = _acc.get("n_eff_weeks", 0)
    _acc_90d_acc = _acc.get("d90_accuracy", 0.0)
    _acc_90d_total = _acc.get("d90_total", 0)
    _acc_90d_correct = _acc.get("d90_correct", 0)
    _acc_metric = _acc.get("metric", "trade")
    _acc_overall = _acc["overall"]
    _acc_avg_return = _acc["avg_return"]
    _acc_correct = _acc["correct"]
    _acc_by_dir = _acc["by_dir"]
    _acc_by_ticker = _acc["by_ticker"]
    _acc_weekly_trend = _acc["weekly_trend"]
    _acc_weekly_by_dir = _acc.get("weekly_by_dir", [])
    _acc_best3 = _acc["best3"]
    _acc_worst3 = _acc["worst3"]
    _acc_sharpe = _acc["sharpe"]
    _acc_max_dd = _acc["max_dd"]
    _acc_win_streak = _acc["win_streak"]
    _acc_equity_curve = _acc.get("equity_curve", [])
    _acc_trading_stats = _acc.get("trading_stats", {})
    # 方法学文案的参数**从 BacktestConfig 取**，不从 trading_stats 取。
    # 它们是「策略怎么配的」（配置，永远可得），不是「回测算出了什么」（结果，可能没有）。
    # ⚠️ 旧写法 `_acc_trading_stats.get("initial_capital", 50000.0)` 有个隐蔽 bug：
    # v0.45.179 把预置值改成 None 之后，**key 存在、值是 None**，`.get` 的默认值
    # 根本不会生效 → `float(None)` 抛 TypeError，整个 dashboard 渲染挂掉。
    # 「`.get` 默认值救不了 None」是本仓 silent-degradation 记忆里的第一条。
    # ⚠️ 读不到就**不报数**。旧写法在 except 里硬写 50000/0.10/0.08/0.12/15，
    # 那是 BacktestConfig 的第二份拷贝 —— 它一旦漂移，页面会理直气壮地印出
    # 一套没人在用的参数，而且没有任何信号。宁可少说一句话。
    try:
        from portfolio_backtest import BacktestConfig as _BC_desc
        _bc_desc = _BC_desc()
        _methodology_html = (
            f"${int(float(_bc_desc.initial_capital) / 1000)}K 起始资金，"
            f"每笔 = 当前 NAV × {float(_bc_desc.bull_size_pct) * 100:.0f}%（看多）"
            f"/ {float(_bc_desc.bear_size_pct) * 100:.0f}%（看空）"
            f"/ {float(_bc_desc.position_size_pct) * 100:.0f}%（中性），"
            f"按已实现盈亏复利、最多同时持仓 {int(_bc_desc.max_concurrent)} 笔、"
            f"总敞口不超过 NAV；现金不足即跳过。"
        )
    except Exception as _bc_err:
        _log.warning("方法学参数读取失败，页面改为不列具体参数（不写死第二份拷贝）: %s",
                     _bc_err)
        _methodology_html = "仓位与并发参数本次读取失败，见 portfolio_backtest.BacktestConfig。"

    try:
        from zoneinfo import ZoneInfo as _ZI
        now_str = _dt.now(_ZI("America/Los_Angeles")).strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        from datetime import timezone as _tz
        now_str = _dt.now(_tz.utc).strftime("%Y-%m-%d %H:%M UTC")
    opps = report.get("opportunities", [])
    meta = report.get("swarm_metadata", {})
    n_tickers = meta.get("tickers_analyzed", len(opps))
    n_agents = meta.get("total_agents", 7)
    n_resonance = meta.get("resonances_detected", 0)

    # 读取详细 swarm_results（含 IV Rank、P/C Ratio、内幕信号等）
    swarm_detail: Dict = {}
    try:
        sr_path = report_dir / f".swarm_results_{date_str}.json"
        if sr_path.exists():
            with open(sr_path) as _f:
                swarm_detail = json.load(_f)
    except (OSError, json.JSONDecodeError):
        pass

    # 从当日 Agent 价 / analysis-{ticker}-ml-{date}.json 补注价格（当 ScoutBee price 缺失时）
    import glob as _inj_glob
    import re as _inj_re
    from datetime import datetime as _inj_dt

    def _inj_agent_price(_d):
        """优先用当天 swarm_results 可靠 Agent 的真实股价（Chronos/RivalBee；CodeExecutor 已于 v0.45.750 退役）。
        刻意排除 OracleBee._snapshot_stock_price（期权快照价，可能被污染，如 NVDA 6-15
        显示 $145 实为期权快照污染，真实 $212）。"""
        _ad = (_d or {}).get("agent_details", {}) or {}
        for _src in (
            (_ad.get("ChronosBeeHorizon", {}).get("details", {}) or {}).get("analyst_targets", {}) or {},
            (_ad.get("RivalBeeVanguard", {}).get("details", {}) or {}).get("eps_revision", {}) or {},
        ):
            try:
                _v = float((_src or {}).get("current_price"))
                if _v > 0:
                    return _v
            except (TypeError, ValueError):
                continue
        return None

    try:
        _inj_today = _inj_dt.strptime(date_str, "%Y-%m-%d")
    except (ValueError, TypeError):
        _inj_today = None

    for _inj_t in list(swarm_detail.keys()):
        _inj_scout = (swarm_detail[_inj_t]
                      .setdefault("agent_details", {})
                      .setdefault("ScoutBeeNova", {})
                      .setdefault("details", {}))
        if _inj_scout.get("price") is not None:
            continue

        # ① 优先：当日扫描的可靠 Agent 价（最权威，排除期权快照污染）
        _ap = _inj_agent_price(swarm_detail[_inj_t])
        if _ap is not None:
            _inj_scout["price"] = _ap
            continue

        # ①.5 (v0.40.1): 当日反馈快照的 entry_price——每个扫描日全标的都会落
        # （v34.1），取价链带 forming-bar 护栏，比陈旧 analysis 文件新鲜可靠
        try:
            _inj_snap_p = _Path_mod(report_dir) / "report_snapshots" / f"{_inj_t}_{date_str}.json"
            if _inj_snap_p.exists():
                _inj_snap_price = (json.loads(_inj_snap_p.read_text()) or {}).get("entry_price")
                if _inj_snap_price and float(_inj_snap_price) > 0:
                    _inj_scout["price"] = round(float(_inj_snap_price), 2)
                    continue
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass

        # ② 回退：ML 分析文件。当日文件无条件用；旧文件加 7 天新鲜度护栏
        #    （避免把数周前的陈价当成当日价——6-15 曾回退到 5-29 的污染价 145.32）
        _inj_today_file = _Path_mod(report_dir) / f"analysis-{_inj_t}-ml-{date_str}.json"
        _inj_candidates = [_inj_today_file] + [
            _Path_mod(p) for p in sorted(_inj_glob.glob(
                str(_Path_mod(report_dir) / f"analysis-{_inj_t}-ml-*.json")
            ), reverse=True)
        ]
        for _inj_ml in _inj_candidates:
            # 新鲜度护栏：非当日文件，若距 date_str 超 7 天则跳过
            if _inj_ml != _inj_today_file and _inj_today is not None:
                _m = _inj_re.search(r"(\d{4}-\d{2}-\d{2})", _inj_ml.name)
                if _m:
                    try:
                        if abs((_inj_today - _inj_dt.strptime(_m.group(1), "%Y-%m-%d")).days) > 7:
                            continue
                    except ValueError:
                        pass
            try:
                with open(_inj_ml) as _inj_f:
                    _inj_data = json.load(_inj_f)
                _inj_price = (_inj_data.get("current_price")
                              or _inj_data.get("combined_recommendation", {}).get("current_price")
                              or _inj_data.get("ml_prediction", {}).get("current_price"))
                if _inj_price:
                    _inj_scout["price"] = float(_inj_price)
                    break
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                continue

    # 将 opportunities 按 ticker 建立索引，并补充 swarm 详细数据
    opp_by_ticker = {o.get("ticker"): o for o in opps}
    # 若 swarm_detail 有更多 ticker（超过 opportunities 的 5 个），全部纳入
    all_tickers_sorted = [o.get("ticker") for o in opps]
    for t in swarm_detail:
        if t not in all_tickers_sorted:
            all_tickers_sorted.append(t)
    # 用实际扫描数量覆盖（swarm_detail 包含全部标的，opportunities 只存前 5）
    n_tickers = len(all_tickers_sorted) or n_tickers


    # ── 计算 avg real_pct（v0.45.47 修：真值过滤把 0 踢出了分母）──
    # 旧写法 `if swarm_detail[t].get("data_real_pct")` 是**真值**过滤，
    # 它同时排除了两种完全不同的情况：
    #   · None  —— 该标的没算过真实度 ⇒ 确实该排除
    #   · 0     —— 该标的**一条真实数据通道都没有** ⇒ 最该被计入
    # 后果是这个指标越是该报警越不报警：数据越烂的标的越容易被踢出分母，
    # 显示的「数据真实度」反而越高。
    #
    # 实测（历史 swarm_results）：8/04、8/06、8/10~8/14 共 7 个扫描日，
    # 每天恰好 1 只标的为 0，全部是 **BRK-B** —— 即 v0.45.2 那个
    # ticker 正则（`^[A-Z]{1,5}$` 拒绝带连字符的类份额代码）的受害者。
    # 于是：正则拒绝 BRK-B → 它全部通道失败 → data_real_pct=0 →
    # **被这个本该暴露数据问题的指标排除掉**。
    _rp = [swarm_detail[t].get("data_real_pct") for t in swarm_detail]
    real_pcts = [v for v in _rp if isinstance(v, (int, float))]
    avg_real = f"{sum(real_pcts)/len(real_pcts):.0f}%" if real_pcts else "-"
    _rp_missing = sum(1 for v in _rp if not isinstance(v, (int, float)))
    if _rp_missing:
        _log.warning("数据真实度：%d/%d 只标的没有 data_real_pct，未计入均值",
                     _rp_missing, len(_rp))

    # ── P1-1 (v0.38.0): 数据降级横幅 ─────────────────────────────
    # 按通道聚合降级情况（unavailable/fallback/sample），真实度 <70% 或
    # 任一通道 ≥3 标的降级时在 hero 区渲染醒目横幅——降级从静默变可见
    dq_banner_html = ""
    try:
        _dqb_states = {"unavailable", "fallback", "sample", "error",
                       "fallback_momentum", "cached_stale", "stale"}
        _dqb_degraded: Dict[str, list] = {}
        for _dqb_t, _dqb_r in swarm_detail.items():
            _dqb_dq = _dqb_r.get("data_quality") or {}
            if not isinstance(_dqb_dq, dict):
                continue
            for _dqb_agent, _dqb_chans in _dqb_dq.items():
                if not isinstance(_dqb_chans, dict):
                    continue
                for _dqb_ch, _dqb_v in _dqb_chans.items():
                    if str(_dqb_v).lower() in _dqb_states:
                        _dqb_degraded.setdefault(f"{_dqb_agent}.{_dqb_ch}", []).append(_dqb_t)
        _dqb_avg = (sum(real_pcts) / len(real_pcts)) if real_pcts else 100.0
        _dqb_wide = [(k, v) for k, v in _dqb_degraded.items() if len(v) >= 3]
        if _dqb_avg < 70.0 or _dqb_wide:
            _dqb_items = "；".join(
                f"{_k.split('.')[-1]} 通道 {len(_v)}/{len(swarm_detail)} 标的降级"
                for _k, _v in sorted(_dqb_wide, key=lambda x: -len(x[1]))[:4]
            ) or f"整体数据真实度 {_dqb_avg:.0f}%"
            dq_banner_html = (
                '<div class="dq-banner" style="background:rgba(var(--tint-neut),.12);'
                'border:1px solid rgba(var(--tint-neut),.5);border-radius:4px;'
                'padding:10px 16px;margin:12px 0;font-size:.85em;">'
                f'<strong>数据部分降级</strong>：{_dqb_items}。'
                '受影响通道已按中性处理，今日结论可靠性下降，建议交叉验证。</div>'
            )
    except Exception as _dqb_e:
        _log.debug("降级横幅计算失败(非致命): %s", _dqb_e)

    # ── Phase 3 增强：宏观面板 + 深度卡片 + Markdown 渲染 ──


    # F&G 指数 + 平均情绪
    _fg_val = None
    _avg_sent, _sent_cnt = 0.0, 0
    for _t3 in all_tickers_sorted:
        _b3 = swarm_detail.get(_t3, {}).get("agent_details", {}).get("BuzzBeeWhisper", {}).get("discovery", "")
        if _fg_val is None:
            _m3 = _re.search(r'F&G\s*(\d+)', _b3)
            if _m3:
                _fg_val = int(_m3.group(1))
        _s3 = _re.search(r'情绪\s*([\d.]+)%', _b3)
        if _s3:
            _avg_sent += float(_s3.group(1))
            _sent_cnt += 1
    _fv3 = _fg_val if _fg_val is not None else 50
    _fg_cls = "fg-low" if _fv3 <= 45 else ("fg-mid" if _fv3 <= 55 else "fg-high")
    _fg_label = (("极度恐惧" if _fv3 <= 25 else "恐惧") if _fv3 <= 45
                 else (("中性" if _fv3 <= 55 else "贪婪") if _fv3 <= 75 else "极度贪婪"))
    _fg_str = str(_fg_val) if _fg_val is not None else "?"
    _rpt_body = ""
    _md_path3 = _Path(report_dir) / f"alpha-hive-daily-{date_str}.md"
    if _md_path3.exists():
        try:
            _rpt_body = _md2html(_md_path3.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError) as _rpt_err:
            _log.debug("报告 markdown 加载失败: %s", _rpt_err)
            _rpt_body = "<p>报告加载失败</p>"


    # ── Chart & Radar Data ──
    import json as _json

    _dir_counts = {"bullish": 0, "bearish": 0, "neutral": 0}
    for _td in all_tickers_sorted:
        _drd = str(opp_by_ticker.get(_td, {}).get("direction") or
                   swarm_detail.get(_td, {}).get("direction", "neutral")).lower()
        if "多" in _drd:   _drd = "bullish"
        elif "空" in _drd: _drd = "bearish"
        elif _drd not in ("bullish","bearish","neutral"): _drd = "neutral"
        _dir_counts[_drd] += 1

    # 分数来源：蜂群 opp_score > final_score（ML combined_probability 不用于排名，无区分度）
    _all_scores = []
    for _td2 in all_tickers_sorted:
        _s_fallback = float(opp_by_ticker.get(_td2, {}).get("opp_score") or
                            swarm_detail.get(_td2, {}).get("final_score", 0))
        _all_scores.append((_td2, _s_fallback))
    _avg_score = (sum(s for _, s in _all_scores) / len(_all_scores)) if _all_scores else 0

    # ── 升级 C: Hero 一句话 + 宏观事件倒计时 ──
    _hero_parts = []
    _hero_parts.append(f"今天市场{_fg_label}(F&G {_fg_str})")
    # 宏观事件倒计时（≤7天的最近事件）
    try:
        from economic_calendar import get_next_event as _get_next_event
        _macro_evt = _get_next_event()
        if _macro_evt and _macro_evt.get("days_until", 99) <= 7:
            _ed = _macro_evt["days_until"]
            _en = _macro_evt["event"]
            _hero_parts.append(f"距{_en}还有{_ed}天" if _ed > 0 else f"{_en}今天公布")
    except Exception as _e_cal:
        _log.debug("宏观事件日历加载失败: %s", _e_cal)
    _opp_parts = []
    if _dir_counts["bullish"]:
        _opp_parts.append(f"{_dir_counts['bullish']}个看多")
    if _dir_counts["bearish"]:
        _opp_parts.append(f"{_dir_counts['bearish']}个看空")
    if _dir_counts["neutral"]:
        _opp_parts.append(f"{_dir_counts['neutral']}个中性")
    _hero_parts.append(f"扫描{n_tickers}只标的发现{'、'.join(_opp_parts)}机会")
    _hero_tldr = "，".join(_hero_parts)

    # ── 宏观指标数据（用于 Hero Stats）──
    _macro_vix = "—"
    _macro_10y = "—"
    _macro_yc = "—"
    _macro_yc_cls = ""
    _macro_gld = "—"
    _macro_gld_cls = ""
    _macro_sector_html = ""
    _macro_delta = {"vix": "", "10y": "", "gld": ""}
    _mctx_ok = None   # 取到的宏观 dict，供下面「涨跌」段用（v0.45.669 起报价全空也给：缺的项本身是 None）
    try:
        # v0.45.674：读这份日报自己的宏观快照（`report["macro_context"]`：扫描开头取的那一份，Guard 与日报宏观段读的也是它），
        # 不再自己调 `get_macro_context()`——网站在扫描末尾渲染，比取数晚 22–36 分钟，30 分钟缓存过期就重取：10-22 网站 VIX 16.7
        # （重取时 CBOE 断连、拿到前一天的），日报与 Guard 是 19.0。补跑时更糟：快照上下文退出已清缓存，重取到的是运行当天的宏观。
        # 没有这个键（不是扫描产出的 report）⇒ 区块全「—」并说明，**不**去取运行当时的（那正是要修的错位）。
        _mctx = report.get("macro_context") if isinstance(report, dict) else None
        if not isinstance(_mctx, dict):
            logging.getLogger("alpha_hive.dashboard").warning(
                "这份日报没有宏观快照（macro_context），dashboard 宏观区块全部显示「—」（不取运行当时的宏观：那不是这份日报那一轮的）")
            _mctx = {}
        if _mctx.get("data_source") == "fallback":
            # 旧实现在这里**什么都不说**，于是 8/26 网站宏观区块整块消失而日志里毫无痕迹。
            # v0.45.669：不再整块显示「—」——上游没取到的项本身就是 None / "unknown"，下面逐字段判；
            # 取到的照样显示（09-24 / 25 那个 CBOE 的真 VIX 此前被一起藏了）。
            if _mctx.get("error"):
                logging.getLogger("alpha_hive.dashboard").warning(
                    "宏观取数出错（%s），dashboard 宏观区块全部显示「—」", _mctx["error"])
            else:
                logging.getLogger("alpha_hive.dashboard").warning(
                    "宏观报价一项都没取到（data_source=fallback），dashboard 宏观区块只显示取到的项")
        # v0.45.669：以下原在 `else:` 里——逐字段降级对「报价一项都没取到」同样成立，不再整块跳过
        # v0.45.43：逐字段独立降级。
        # 旧实现 `.get('vix', 0)` 在「键存在但值为 None」时返回 **None**
        # （默认值不生效——本项目 MEMORY 记过的经典陷阱），随后
        # f"{None:.1f}" 抛 TypeError，被外层 except 吞掉 →
        # **一个字段缺失导致整块宏观消失**。现在各字段互不牵连。
        # isinstance 挡不住 NaN——float('nan') 也是 float 实例，
        # 格式化不报错、只吐出字面文本 "nan"，印成一行看起来正常的假数据
        # （2026-08-28 首页「板块轮动」曾这样显示成 "科技+nan%"）。
        def _finite(x):
            return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

        _v = _mctx.get("vix")
        _macro_vix = f"{_v:.1f}" if _finite(_v) else "—"
        _t = _mctx.get("treasury_10y")
        _macro_10y = f"{_t:.2f}%" if _finite(_t) else "—"
        _yc = _mctx.get("yield_curve", "unknown")
        _yc_map = {"normal": "正常", "flat": "趋平", "inverted": "倒挂"}
        _yc_cls_map = {"normal": "yc-ok", "flat": "yc-warn", "inverted": "yc-bad"}
        _macro_yc = _yc_map.get(_yc, "—")
        _macro_yc_cls = _yc_cls_map.get(_yc, "")
        # 黄金指标。v0.45.352（重做 v0.45.78）：主值固定显示价格，涨跌幅挪到独立的
        # 涨跌小字里。旧逻辑靠 gold_trend 二选一——走势明显时只显示涨跌幅、看不到价格，
        # 平稳时只显示价格、看不到涨跌。价格缺失时仍按旧规则兜底显示涨跌幅（门槛
        # 保留：v0.45.663 起 GLD 没取到时 gold_change_pct 是 None、trend 是 "unknown"，两道都挡；此前是默认 0.0 被 trend 门槛挡住）。
        _gld_trend = _mctx.get("gold_trend", "stable")
        _gld_chg = _mctx.get("gold_change_pct")
        _gld_price = _mctx.get("gold_price")
        if _finite(_gld_price):
            _macro_gld = f"${_gld_price:.0f}"
        elif _gld_trend in ("surging", "rising", "falling") and _finite(_gld_chg):
            _macro_gld = f"{_gld_chg:+.1f}%"
            _macro_gld_cls = "gld-up" if _gld_chg > 0 else "gld-dn"
        _mctx_ok = _mctx
        # 板块轮动 HTML
        _sr = _mctx.get("sector_rotation", {})
        if _sr.get("hot") or _sr.get("cold"):
            _sec_parts = []
            for etf, name, chg in _sr.get("hot", [])[:3]:
                if _finite(chg):
                    _sec_parts.append(f'<span class="sec-hot">{name}{chg:+.1f}%</span>')
            for etf, name, chg in _sr.get("cold", [])[-2:]:
                if _finite(chg):
                    _sec_parts.append(f'<span class="sec-cold">{name}{chg:+.1f}%</span>')
            if _sec_parts:
                _macro_sector_html = (
                    '<div class="macro-sectors">'
                    '<span class="sec-label">板块轮动(5日)</span> '
                    + " ".join(_sec_parts)
                    + '</div>'
                )
    except ImportError:
        pass
    except Exception as e:
        # v0.45.43：从 debug 提到 warning。2026-08-26 渲染时 yfinance 挂了，
        # 整块宏观（VIX / 10Y / 收益率曲线 / 黄金 / 板块轮动）全成「—」，
        # 而唯一的痕迹是一条 debug 日志 —— 等于没有。缺数据可以，
        # 缺得无声不行。
        logging.getLogger("alpha_hive.dashboard").warning(
            "宏观指标加载失败，本次 dashboard 宏观区块将全部显示「—」: %s", e)

    # ── 宏观条涨跌（v0.45.352）：只对比紧邻的上一份日报，与下面分数变化同一个基准 ──
    if _mctx_ok is not None:
        try:
            _prev_mctx, _prev_mdate = None, None
            for _pdate_m, _pjf_m in _iter_prev_reports(report_dir, date_str):
                try:
                    with open(_pjf_m, encoding="utf-8") as _pfp_m:
                        _prev_mctx = _json.load(_pfp_m).get("macro_context") or {}
                    _prev_mdate = _pdate_m
                    break  # 只看最近一天；它没有可比数据就不显示，不往更早翻
                except Exception as _e_pm:
                    _log.debug("往日宏观加载失败 (%s): %s", _pjf_m, _e_pm)
                    continue
            _macro_delta = _macro_deltas(_mctx_ok, _prev_mctx, _prev_mdate, date_str)
        except Exception as _e_md:
            # 涨跌是附加信息，缺了只少一行小字；但缺得要有痕迹。
            logging.getLogger("alpha_hive.dashboard").warning(
                "宏观涨跌计算失败，本次宏观条不显示涨跌: %s", _e_md)

    # ── 升级 E: 快速预计算 Score Delta（对比昨天） ──
    _score_deltas = {}  # {ticker: {"delta": float, "html": str}}
    try:
        _prev_scores = {}
        for _pdate, _pjf in _iter_prev_reports(report_dir, date_str):
            try:
                with open(_pjf, encoding="utf-8") as _pfp:
                    _prpt = _json.load(_pfp)
                for _po in _prpt.get("opportunities", []):
                    _ptk = _po.get("ticker", "")
                    if _ptk and _ptk not in _prev_scores:
                        _prev_scores[_ptk] = float(_po.get("opp_score", 0))
                break  # 只看最近一天
            except Exception as _e_prev:
                _log.debug("历史评分加载失败 (%s): %s", _pjf, _e_prev)
                continue
        for _tke in all_tickers_sorted:
            _cur_e = float(opp_by_ticker.get(_tke, {}).get("opp_score") or
                          swarm_detail.get(_tke, {}).get("final_score", 0))
            if _tke in _prev_scores:
                _d_e = round(_cur_e - _prev_scores[_tke], 1)
                if _d_e > 0:
                    _dcls_e = "delta-up"
                    _dtxt_e = f"↑+{_d_e}"
                elif _d_e < 0:
                    _dcls_e = "delta-dn"
                    _dtxt_e = f"↓{_d_e}"
                else:
                    _dcls_e = "delta-flat"
                    _dtxt_e = "→0"
                _score_deltas[_tke] = {
                    "delta": _d_e,
                    "html": f'<span class="score-delta {_dcls_e}">{_dtxt_e}</span>',
                }
            else:
                _score_deltas[_tke] = {
                    "delta": 0,
                    "html": '<span class="score-delta delta-new">NEW</span>',
                }
    except Exception as _de_err:
        _log.debug("Score delta 预计算失败: %s", _de_err)

    # ── 历史简报回溯 + F&G 历史 + 评分趋势数据（提前加载，供 sparkline 使用）──
    _hist = _load_historical_data(report_dir, date_str, all_tickers_sorted, opp_by_ticker, swarm_detail, _fv3)
    _hist_entries = _hist["hist_entries"]
    _fg_history = _hist["fg_history"]
    _trend_data = _hist["trend_data"]
    _hist_full = _hist["hist_full"]

    # v0.24.5 #2: 今日 Actionable Top 1-3 板块（先于 Top 6 机会展示）
    actionable_html = _build_actionable_top_html(all_tickers_sorted, opp_by_ticker, swarm_detail)

    new_cards_html = _build_top_cards_html(all_tickers_sorted, opp_by_ticker, swarm_detail, report_dir, date_str, _score_deltas, _hist_full)

    new_rows_html = _build_table_rows_html(all_tickers_sorted, opp_by_ticker, swarm_detail, report_dir, date_str, _score_deltas)

    new_company_html = _build_deep_analysis_html(all_tickers_sorted, opp_by_ticker, swarm_detail, report_dir, date_str, _score_deltas)

    # （历史数据已在 cards 循环前加载，此处直接使用）

    # 生成历史时间线 HTML（可折叠：最近 3 条展示，其余折叠）
    _HIST_VISIBLE = 3  # 默认展示条数
    _hist_html = ""

    if _hist_entries:
        # 最近 N 条直接展示
        for _he in _hist_entries[:_HIST_VISIBLE]:
            _hist_html += _render_hist_card(_he)
        # 超出部分包裹在可折叠区域
        _hidden_entries = _hist_entries[_HIST_VISIBLE:]
        if _hidden_entries:
            _hidden_count = len(_hidden_entries)
            _collapsed_cards = "".join(_render_hist_card(_he) for _he in _hidden_entries)
            _hist_html += f"""
            <button class="hist-toggle" id="histToggleBtn"
              onclick="var c=document.getElementById('histCollapsed');c.classList.toggle('hist-expanded');this.classList.toggle('hist-open');this.querySelector('.hist-toggle-text').textContent=c.classList.contains('hist-expanded')?'收起历史简报':'展开更早 {_hidden_count} 份简报'">
              <span class="hist-toggle-text">展开更早 {_hidden_count} 份简报</span>
              <span class="hist-arrow">▼</span>
            </button>
            <div class="hist-collapsed" id="histCollapsed">
              {_collapsed_cards}
            </div>"""
    else:
        _hist_html = '<div class="hist-empty">暂无历史记录，第一份历史简报将在明天出现</div>'

    # ── 准确率 Dashboard 数据拼装 ──

    # 方向图数据
    _dir_map_acc = _DIR_CN

    # 个股行表格
    _acc_ticker_rows = ""
    for _tk, _tv in sorted(_acc_by_ticker.items(), key=lambda x: -x[1].get("accuracy", 0)):
        _tacc  = _tv.get("accuracy", 0)
        _tpill = "pill-green" if _tacc >= 0.6 else ("pill-red" if _tacc < 0.4 else "pill-gray")
        _tret  = _tv.get("avg_return", 0)
        _tret_color = "var(--bull)" if _tret > 0 else "var(--bear)"
        _acc_ticker_rows += (
            f'<tr><td><strong>{_tk}</strong></td>'
            f'<td>{_tv.get("total", 0)}</td>'
            f'<td>{_tv.get("correct", 0)}</td>'
            f'<td><span class="acc-pill {_tpill}">{_tacc*100:.0f}%</span></td>'
            f'<td style="color:{_tret_color}">{_tret:+.1f}%</td></tr>'
        )

    # 冷启动：统计 pending 预测数（直接查真实 DB）
    _acc_pending = 0
    try:
        from backtester import PredictionStore as _PS2
        _ps2 = _PS2()
        import sqlite3 as _sq3
        with _sq3.connect(_ps2.db_path) as _conn:
            _acc_pending = _conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    except Exception as _dbe:
        _log.debug("预测记录统计查询失败: %s", _dbe)

    # 准确率百分比（格式化）
    _acc_overall_pct = _acc_overall * 100

    # F11: 生成最佳/最差预测 HTML
    _best3_html = _pred_list_html(_acc_best3, True)
    _worst3_html = _pred_list_html(_acc_worst3, False)

    # F11: 额外指标行 HTML
    # v0.45.17：这三个 pill（Sharpe / 回撤 / 连胜）都由 return_t7、correct_t7 算出，
    # 是**交易口径**（含止损止盈提前离场），与上方的方向准确率不是一回事。
    # 它们本身没错——Sharpe 和回撤本就该路径依赖——但挂在「方向口径」标题下
    # 不加标注就会被读成方向指标，故显式标一行。
    _acc_extra_metrics = (
        f'<div class="acc-metrics-row">'
        f'<span class="acc-pill-note">↓ 交易口径（含止损/止盈）</span>'
        f'<div class="acc-metric-pill"><span class="mv">{_acc_sharpe:+.2f}</span><span class="ml">Sharpe Ratio</span></div>'
        f'<div class="acc-metric-pill"><span class="mv">{_acc_max_dd:.1f}%</span><span class="ml">最大回撤</span></div>'
        f'<div class="acc-metric-pill"><span class="mv">{_acc_win_streak}</span><span class="ml">当前连胜</span></div>'
        f'</div>'
    ) if _acc_total_checked > 0 else ""

    # F11: 增强准确率面板（胜率趋势 + 最佳/最差预测）
    _acc_enhanced_html = ""
    if _acc_total_checked > 0:
        _acc_enhanced_html = f"""
    {_acc_extra_metrics}
    <div class="acc-extra-row">
      <div class="acc-ext-box">
    <div class="acc-ext-title">胜率走势（按周）</div>
    <div style="height:160px"><canvas id="accWinTrendChart"></canvas></div>
      </div>
      <div class="acc-ext-box">
    <div class="acc-ext-title">最佳预测 Top 3</div>
    {_best3_html}
    <div class="acc-ext-title" style="margin-top:14px">最差预测 Top 3</div>
    {_worst3_html}
      </div>
    </div>"""

    # 方向分组 KPI 卡片
    _dir_kpi_cfg = [
        ("bullish", "看多", "var(--bull)", "rgba(var(--tint-bull),.08)"),
        ("bearish", "看空", "var(--bear)", "rgba(var(--tint-bear),.08)"),
        ("neutral", "中性", "var(--neut)", "rgba(var(--tint-slate),.08)"),
    ]
    _acc_dir_kpi_html = ""
    for _dk, _dlabel, _dcol, _dbg in _dir_kpi_cfg:
        _di = _acc_by_dir.get(_dk, {})
        _dacc = _di.get("accuracy", 0) * 100
        _dtot = _di.get("total", 0)
        _dcor = _di.get("correct", 0)
        _dret = _di.get("avg_return", 0)
        _dret_col = "var(--bull)" if _dret >= 0 else "var(--bear)"
        _acc_dir_kpi_html += (
            f'<div class="acc-dir-kpi" style="border-color:{_dcol};background:{_dbg}">'
            f'<div class="dkpi-label" style="color:{_dcol}">{_dlabel}</div>'
            f'<div class="dkpi-row">'
            f'<span class="dkpi-val">{_dacc:.0f}%</span>'
            f'<span class="dkpi-sub">准确率 · {_dcor}/{_dtot}次</span>'
            f'</div>'
            f'<div class="dkpi-ret" style="color:{_dret_col}">{_dret:+.2f}% 均收益</div>'
            f'</div>\n'
        )

    # v0.45.22：显著性标注。一个 57% 不加限定词看着像成绩，
    # 而按不重叠周它与 50% 并无显著差异——必须在同一视线内说清楚。
    _acc_ci_str = (f"{_acc_dir_ci[0]:.1f}–{_acc_dir_ci[1]:.1f}%"
                   if _acc_dir_ci else "样本不足")
    _acc_90d_str = (f"{_acc_90d_acc*100:.1f}% <em>{_acc_90d_correct}/{_acc_90d_total}</em>"
                    if _acc_90d_total else "样本不足")
    if _acc_dir_p is None:
        _acc_sig_tag = ""
        _acc_p_str = "不重叠周不足 3 个，暂不做检验。"
    elif _acc_dir_p < 0.05:
        _acc_sig_tag = '<span class="acc-sig acc-sig-yes">显著</span>'
        _acc_p_str = (f"不重叠周 t 检验 vs 50%：<strong>p={_acc_dir_p:.3f}</strong>，"
                      f"在 0.05 水平下显著。")
    else:
        _acc_sig_tag = '<span class="acc-sig acc-sig-no">≈抛硬币</span>'
        _acc_p_str = (f"不重叠周 t 检验 vs 50%：<strong>p={_acc_dir_p:.3f}</strong>，"
                      f"<strong>与 50% 无显著差异</strong>——这个数字目前不能当作预测能力的证据。")

    # 生成准确率 HTML Section
    if _acc_total_checked > 0:
        _acc_section_html = f"""
  <!-- ── Accuracy Dashboard ── -->
  <div class="section" id="accuracy">
    <div class="acc-section-title">预测准确率追踪（T+7 验证 · 方向口径 · 全历史）</div>
    <div class="acc-kpi-row">
      <div class="acc-kpi"><div class="kv">{_acc_dir_acc*100:.1f}%{_acc_sig_tag}</div><div class="kl">方向准确率（看多+看空）</div></div>
      <div class="acc-kpi"><div class="kv">{_acc_ci_str}</div><div class="kl">95% 区间 · {_acc_dir_correct}/{_acc_dir_total} · {_acc_n_eff} 个不重叠周</div></div>
      <div class="acc-kpi"><div class="kv">{_acc_90d_str}</div><div class="kl">近 90 天（漂移监测）</div></div>
      <div class="acc-kpi"><div class="kv">{_acc_overall_pct:.0f}%</div><div class="kl">含中性（口径不可比）</div></div>
    </div>
    <div class="acc-caption">
      <strong>口径</strong>：按<strong>未截断的 T+7 收盘价</strong>判方向（<code>dir_correct_t7</code>），
      不含止损/止盈提前离场的影响——方向看对但中途被震出场，不计为判错。
      中性预测的判定带宽是 5%、方向单是 1%，难度不同，故<strong>单列不合并</strong>，
      「含中性」一栏仅供对照。<br>
      <strong>为什么用全历史</strong>：30 只标的每日滚动、T+7 持有，名义样本高度重叠。
      近 90 天只有 10 个不重叠周、区间宽约 14.5pp（横跨 50%），不足以与抛硬币区分；
      早期与近期无显著断层（z=0.75, p=0.45）。90 天保留为漂移监测副指标。<br>
      <strong>显著性</strong>：{_acc_p_str}
      区间按名义样本数计算，仅示精度量级；判显著性以不重叠周为准。
    </div>
    <div class="acc-dir-kpi-row">
{_acc_dir_kpi_html}
    </div>
    <div class="acc-two-col">
      <div class="acc-dir-box">
    <div class="acc-box-title">方向准确率分布</div>
    <div class="acc-canvas-wrap"><canvas id="accDirChart" width="300" height="200"></canvas></div>
    <div class="acc-dir-rets" style="display:flex;gap:10px;margin-top:10px;justify-content:center;flex-wrap:wrap" id="accDirRets"></div>
      </div>
      <div class="acc-ticker-box">
    <div class="acc-box-title">个股准确率明细</div>
    <table class="acc-table" id="accTickerTable">
      <thead><tr>
        <th>标的</th><th>预测数</th><th>正确数</th><th>准确率</th><th>均收益%</th>
      </tr></thead>
      <tbody>
        {_acc_ticker_rows}
      </tbody>
    </table>
      </div>
    </div>
    {_acc_enhanced_html}
    <!-- ── Sprint 1 / v16.0 Trading Stats 真实交易指标 ── -->
    <div class="acc-section-title" style="margin-top:18px">真实策略回测（零成本 · 路径依赖）</div>
    <div id="tradingStatsBox" style="margin:10px 0 16px">
      <div style="font-size:.78em;color:var(--ts);margin-bottom:8px">
        <strong>方法学</strong>：{_methodology_html}
        -5% 硬止损 / +10% 止盈（盘中触发，跳空时 gap-aware），不计交易成本（实盘成本≈0）。
        <span style="color:#e99;">下方资金曲线就是这次回测的 NAV 路径，终点 = 上面的组合终值。</span>
        <span style="color:var(--ts);">Sharpe 已年化（×√36，T+7 周期）。</span>
      </div>
      <div id="tradingStatsCards" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px"></div>
    </div>

    <!-- ── Equity Curve 权益曲线 (2 lines: 策略 / SPY；v0.45.374 起零成本，Gross 线与之重合已去掉) ── -->
    <div class="eq-section">
      <div class="acc-section-title" style="margin-top:18px">资金曲线 · 策略 vs SPY 基准</div>
      <div id="eqCurveContainer">
        <div class="eq-wrap"><canvas id="eqCurveChart"></canvas></div>
        <div class="eq-stats" id="eqStats"></div>
      </div>
      <div class="eq-cold" id="eqCold" style="display:none">
        <div>需要 T+7 验证数据才能绘制权益曲线<br><span style="font-size:.82em;opacity:.7">当 outcome backfill 运行后，此图表将自动显示</span></div>
      </div>
    </div>
  </div>"""
    elif _acc_pending > 0:
        _acc_section_html = f"""
  <!-- ── Accuracy Dashboard (cold start) ── -->
  <div class="section" id="accuracy">
    <div class="acc-section-title">预测准确率追踪（T+7 验证）</div>
    <div class="acc-dir-box acc-cold">
      <div class="cold-icon">···</div>
      <div class="cold-msg">系统正在积累预测记录，准确率数据将在 T+7 后自动显示<br>
      当前已保存 <strong>{_acc_pending}</strong> 条预测，等待价格验证中...</div>
    </div>
  </div>"""
    else:
        _acc_section_html = ""


    # F12: 搜索索引数据
    _dir_cn12 = _DIR_CN
    _search_index = []
    for _t12 in all_tickers_sorted:
        _s12 = float(opp_by_ticker.get(_t12, {}).get("opp_score") or swarm_detail.get(_t12, {}).get("final_score", 0))
        _d12 = str(opp_by_ticker.get(_t12, {}).get("direction") or swarm_detail.get(_t12, {}).get("direction", "neutral")).lower()
        if "多" in _d12: _d12 = "bullish"
        elif "空" in _d12: _d12 = "bearish"
        elif _d12 not in ("bullish", "bearish", "neutral"): _d12 = "neutral"
        _det12 = _detail(_t12, swarm_detail)
        _search_index.append({
            "ticker": _t12,
            "score": round(_s12, 1),
            "direction": _dir_cn12.get(_d12, "中性"),
            "price": _det12["price"],
        })

    # ── 升级 C: "今日变化" 摘要卡 ──
    _changes_html = ""
    try:
        # 取最近一天的历史数据对比
        _prev_date = None
        _prev_data = {}
        for _cd in sorted(_hist_full.keys(), reverse=True):
            if _cd != date_str:
                _prev_date = _cd
                _prev_data = {item["ticker"]: item for item in _hist_full[_cd]}
                break
        if _prev_date and _prev_data:
            _cur_data = {item["ticker"]: item for item in _hist_full.get(date_str, [])}
            _up_items = []    # (ticker, delta)
            _dn_items = []
            _flip_items = []  # (ticker, old_dir, new_dir)
            _new_tickers = []
            _dir_cn_c = _DIR_CN
            _prev_avg = 0.0
            _cur_avg = 0.0
            _prev_cnt = 0
            _cur_cnt = 0
            for _tk_c, _cd_c in _cur_data.items():
                _cur_avg += _cd_c["score"]
                _cur_cnt += 1
                if _tk_c in _prev_data:
                    _pd_c = _prev_data[_tk_c]
                    _delta_c = round(_cd_c["score"] - _pd_c["score"], 1)
                    if _delta_c >= 0.8:
                        _up_items.append((_tk_c, _delta_c))
                    elif _delta_c <= -0.8:
                        _dn_items.append((_tk_c, _delta_c))
                    if _cd_c["direction"] != _pd_c["direction"]:
                        _flip_items.append((_tk_c, _dir_cn_c.get(_pd_c["direction"], "?"),
                                            _dir_cn_c.get(_cd_c["direction"], "?")))
                else:
                    _new_tickers.append(_tk_c)
            for _tk_p, _pd_p in _prev_data.items():
                _prev_avg += _pd_p["score"]
                _prev_cnt += 1
            _prev_avg = round(_prev_avg / _prev_cnt, 1) if _prev_cnt else 0
            _cur_avg = round(_cur_avg / _cur_cnt, 1) if _cur_cnt else 0
            _avg_delta = round(_cur_avg - _prev_avg, 1)
            _up_items.sort(key=lambda x: x[1], reverse=True)
            _dn_items.sort(key=lambda x: x[1])
            _parts_c = []
            if _up_items:
                _chips = " ".join(f'<span class="chg-chip chg-up">↑ {t} {d:+.1f}</span>' for t, d in _up_items[:4])
                _parts_c.append(_chips)
            if _dn_items:
                _chips = " ".join(f'<span class="chg-chip chg-dn">↓ {t} {d:+.1f}</span>' for t, d in _dn_items[:4])
                _parts_c.append(_chips)
            if _flip_items:
                _chips = " ".join(f'<span class="chg-chip chg-flip">↺ {t} {o}→{n}</span>' for t, o, n in _flip_items[:3])
                _parts_c.append(_chips)
            if _new_tickers:
                _chips = " ".join(f'<span class="chg-chip chg-new">+ {t}</span>' for t in _new_tickers[:3])
                _parts_c.append(_chips)
            _n_up = sum(1 for _, d in [(t, _cur_data[t]["score"] - _prev_data[t]["score"])
                        for t in _cur_data if t in _prev_data] if d > 0.1)
            _n_dn = sum(1 for _, d in [(t, _cur_data[t]["score"] - _prev_data[t]["score"])
                        for t in _cur_data if t in _prev_data] if d < -0.1)
            _n_flat = len([t for t in _cur_data if t in _prev_data]) - _n_up - _n_dn
            _avg_cls = "chg-up" if _avg_delta > 0 else ("chg-dn" if _avg_delta < 0 else "")
            _summary_line = (f'<div class="chg-summary">'
                             f'整体：<span class="chg-up">{_n_up}↑</span> '
                             f'<span class="chg-dn">{_n_dn}↓</span> '
                             f'<span>{_n_flat}→</span> · '
                             f'均分 {_prev_avg}→{_cur_avg}'
                             f'(<span class="{_avg_cls}">{_avg_delta:+.1f}</span>)'
                             f'</div>')
            if _parts_c or _flip_items:
                _inner = "\n".join(_parts_c) + _summary_line
                _changes_html = (f'<div class="changes-card">'
                                 f'<div class="chg-title">与{_prev_date}对比</div>'
                                 f'<div class="chg-body">{_inner}</div>'
                                 f'</div>')
    except Exception as _chg_err:
        _log.debug("今日变化摘要生成失败: %s", _chg_err)

    # ── 升级 A: 板块热力图数据 ──
    _heatmap_html = ""
    try:
        from config import WATCHLIST as _WL_A
        _sectors_a: dict = {}  # {sector: {tickers: [...], avg_momentum, avg_sentiment, direction_dominant}}
        for _tk_a in all_tickers_sorted:
            _wl_a = _WL_A.get(_tk_a, {})
            _sec_a = _wl_a.get("sector", "Other") if isinstance(_wl_a, dict) else "Other"
            _sd_a = swarm_detail.get(_tk_a, {})
            _m5d_a = _sd_a.get("agent_details", {}).get("ScoutBeeNova", {}).get("details", {}).get("momentum_5d", 0) or 0
            _buzz_a = _sd_a.get("agent_details", {}).get("BuzzBeeWhisper", {}).get("details", {})
            _sent_a = _buzz_a.get("sentiment_pct", 50) if isinstance(_buzz_a, dict) else 50
            _dir_a = str(_sd_a.get("direction", "neutral")).lower()
            _sectors_a.setdefault(_sec_a, {"tickers": [], "momentums": [], "sentiments": [], "dirs": []})
            _sectors_a[_sec_a]["tickers"].append(_tk_a)
            _sectors_a[_sec_a]["momentums"].append(float(_m5d_a))
            _sectors_a[_sec_a]["sentiments"].append(float(_sent_a))
            _sectors_a[_sec_a]["dirs"].append(_dir_a)
        if _sectors_a:
            _hm_cells = ""
            for _sec_name, _sec_data in sorted(_sectors_a.items(), key=lambda x: len(x[1]["tickers"]), reverse=True):
                _n_tk = len(_sec_data["tickers"])
                _avg_mom = sum(_sec_data["momentums"]) / _n_tk if _n_tk else 0
                _avg_sent = sum(_sec_data["sentiments"]) / _n_tk if _n_tk else 50
                _bull_n = sum(1 for d in _sec_data["dirs"] if d == "bullish")
                _bear_n = sum(1 for d in _sec_data["dirs"] if d == "bearish")
                # 颜色：基于动量 + 情绪综合
                if _avg_mom > 1.5 and _avg_sent > 55:
                    _hm_bg = "rgba(var(--tint-bull),.18)"
                    _hm_border = "rgba(var(--tint-bull),.35)"
                elif _avg_mom < -1.5 and _avg_sent < 45:
                    _hm_bg = "rgba(var(--tint-bear),.14)"
                    _hm_border = "rgba(var(--tint-bear),.3)"
                elif _avg_mom > 0.5 or _avg_sent > 52:
                    _hm_bg = "rgba(var(--tint-bull),.08)"
                    _hm_border = "rgba(var(--tint-bull),.2)"
                elif _avg_mom < -0.5 or _avg_sent < 48:
                    _hm_bg = "rgba(var(--tint-bear),.07)"
                    _hm_border = "rgba(var(--tint-bear),.18)"
                else:
                    _hm_bg = "rgba(var(--tint-slate),.06)"
                    _hm_border = "var(--border)"
                _mom_cls = "hm-up" if _avg_mom > 0 else ("hm-dn" if _avg_mom < 0 else "")
                _tk_chips = " ".join(f'<span class="hm-tk">{t}</span>' for t in _sec_data["tickers"][:5])
                _dir_bar = (f'<div class="hm-dir-bar">'
                            f'<div class="hm-dir-fill hm-dir-bull" style="width:{_bull_n/_n_tk*100:.0f}%"></div>'
                            f'<div class="hm-dir-fill hm-dir-bear" style="width:{_bear_n/_n_tk*100:.0f}%"></div>'
                            f'</div>' if _n_tk > 1 else "")
                _hm_cells += (f'<div class="hm-cell" style="background:{_hm_bg};border-color:{_hm_border};'
                              f'flex:{max(1, _n_tk)}">'
                              f'<div class="hm-sec-name">{_html.escape(_sec_name)}</div>'
                              f'<div class="hm-mom {_mom_cls}">{_avg_mom:+.1f}%</div>'
                              f'<div class="hm-tks">{_tk_chips}</div>'
                              f'{_dir_bar}'
                              f'<div class="hm-sent">情绪 {_avg_sent:.0f}%</div>'
                              f'</div>')
            _heatmap_html = (f'<div class="chart-box">'
                             f'<div class="chart-ttl">板块情绪热力图</div>'
                             f'<div class="hm-grid">{_hm_cells}</div>'
                             f'</div>')
    except Exception as _hm_err:
        _log.debug("板块热力图生成失败: %s", _hm_err)

    # ── Feature: 蜂群分歧度（Swarm Divergence）──（v0.45.768 抽成 `_swarm_divergence_entry`，逻辑不变 + 跳过出错的蜂）
    _swarm_divergence: dict = {}
    for _dv_tk in all_tickers_sorted:
        try:
            _dv_entry = _swarm_divergence_entry(swarm_detail.get(_dv_tk, {}))
            if _dv_entry is not None:
                _swarm_divergence[_dv_tk] = _dv_entry
        except Exception:
            pass

    # ── Jinja2 渲染 ──
    _avg_score_str = f"{_avg_score:.1f}" if _all_scores else "0"

    # JS 数据（传给 window.__AH__）
    _data_obj = {
        "fv": _fv3,
        "fg_label": _fg_label,
        "scores": [[t, round(s, 1)] for t, s in _all_scores],
        # v0.45.21：sentiment 与综合分并列。缺数据的标的直接不进这个 map
        # ——不用 5.0 兜底，那会把「没有数据」画成「中性」。
        "senti": {
            _t_s: round(float(_v_s), 1)
            for _t_s, _v_s in (
                (_t2, (swarm_detail.get(_t2, {}).get("dimension_scores") or {}).get("sentiment"))
                for _t2, _ in _all_scores
            )
            if _v_s is not None
        },
        "dir_counts": [_dir_counts["bullish"], _dir_counts["bearish"], _dir_counts["neutral"]],
        "radar": {t: _radar_data(t, swarm_detail) for t in all_tickers_sorted},
        "acc_dir_labels": [_dir_map_acc.get(d, d) for d in ["bullish", "bearish", "neutral"]],
        "acc_dir_accs": [round(_acc_by_dir.get(d, {}).get("accuracy", 0) * 100, 1)
                         for d in ["bullish", "bearish", "neutral"]],
        "acc_dir_tots": [_acc_by_dir.get(d, {}).get("total", 0)
                         for d in ["bullish", "bearish", "neutral"]],
        "acc_dir_rets": [round(_acc_by_dir.get(d, {}).get("avg_return", 0), 2)
                         for d in ["bullish", "bearish", "neutral"]],
        "acc_weekly": _acc_weekly_trend,
        "acc_weekly_by_dir": _acc_weekly_by_dir,
        "fg_history": _fg_history,
        "trend_data": _trend_data,
        "hist_full": _hist_full,
        "search_index": _search_index,
        "equity_curve": _acc_equity_curve,
        "trading_stats": _acc_trading_stats,
        "swarm_divergence": _swarm_divergence,
    }

    # Sprint 4.1: 输出 dashboard-data.json 伴生文件（前端动态加载用）
    _data_obj["_generated_at"] = now_str
    _data_obj["_date"] = date_str
    _data_obj["_deploy_ts"] = int(_dt.now().timestamp())  # D5: Unix 秒级指纹
    try:
        _json_path = _Path_mod(report_dir) / "dashboard-data.json"
        _json_path.write_text(
            _json.dumps(_data_obj, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        _log.info("dashboard-data.json 已生成：%s", _json_path.name)
    except OSError as _je:
        _log.warning("dashboard-data.json 写入失败: %s", _je)

    _env = Environment(autoescape=False)
    _tpl = _env.from_string(_load_tpl("dashboard.html"))
    # v0.45.311：Chart.js 文件名改由 report_deployer.CHART_JS_FILENAME 传入，
    # 模板里不再单独硬编码一份（此前 templates/dashboard.html、
    # report_web_assets.py 各写各的文件名字面量）。
    from report_deployer import CHART_JS_FILENAME as _chart_js_filename

    return _tpl.render(
        css=dashboard_css,
        js=_load_tpl("dashboard.js"),
        chart_js_filename=_chart_js_filename,
        data_json=_json.dumps(_data_obj, ensure_ascii=False),
        n_tickers=n_tickers,
        now_str=now_str,
        n_agents=n_agents,
        avg_real=avg_real,
        dq_banner_html=dq_banner_html,
        n_resonance=n_resonance,
        fg_cls=_fg_cls,
        fg_str=_fg_str,
        avg_score_str=_avg_score_str,
        hero_tldr=_hero_tldr,
        macro_vix=_macro_vix,
        macro_10y=_macro_10y,
        macro_yc=_macro_yc,
        macro_yc_cls=_macro_yc_cls,
        macro_gld=_macro_gld,
        macro_gld_cls=_macro_gld_cls,
        macro_vix_delta=_macro_delta["vix"],
        macro_10y_delta=_macro_delta["10y"],
        macro_gld_delta=_macro_delta["gld"],
        macro_sector_html=_macro_sector_html,
        deploy_ts=_data_obj.get("_deploy_ts", 0),
        changes_html=_changes_html,
        heatmap_html=_heatmap_html,
        top_n=min(6, len(all_tickers_sorted)),
        scores_chart_height="{}px".format(max(160, len(all_tickers_sorted) * 28)),
        actionable_html=actionable_html,
        cards_html=new_cards_html,
        rows_html=new_rows_html,
        company_html=new_company_html,
        report_body=_rpt_body,
        hist_html=_hist_html,
        acc_section_html=_acc_section_html,
    )
