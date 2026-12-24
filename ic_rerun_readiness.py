#!/usr/bin/env python3
"""
🐝 Alpha Hive — IC 重跑就绪度 (v0.44.4)
========================================
回答一个问题：**v0.44.1~0.44.3 那批修复之后，攒够样本可以重跑 IC 了吗？**

为什么需要它
------------
v0.44.1~0.44.3 修了 ML 预期收益的结构性看多偏斜、并把 RivalBee 的三个硬编码特征
接上真实数据。**接线正确性已验证（单测 + 隔离环境 E2E），但方向是否变准没有验证**
—— 那需要新样本。

问题是"等攒够"这件事**没有承载物**：它不在任何测试里（测试跑的是当下），
不在任何告警里（没有异常），全靠人记着。而按 `experiments/ic_power_report.md`
的实测，攒够要 **~25 个不重叠周**（30 只标的、|IC|=0.090、80% 功效），
折算日历时间约半年 —— **半年后没人会记得这件事。**

本工具就是那个承载物。挂在每周的只读诊断任务上（见
`~/.claude/scheduled-tasks/alpha-hive-weekly-optimizer/SKILL.md`），
每周报一次"还差多少"，够了就明说该跑什么。

为什么不用定时任务/提醒
----------------------
"到期提醒"要求事先知道日期，而这里的到期条件是**数据条件**（攒够不重叠周），
它取决于扫描连续性 —— 而扫描覆盖率实测只有 36.7%，日历时间和样本进度根本不成比例。
所以判据必须读库算，不能拍一个日期。

⚠️ 世代边界（`_COHORT_HISTORY`）是本工具的核心前提：
**任何再次改动 `expected_returns` / `predict_probability` / RivalBee 特征来源的
改动，都必须往 `_COHORT_HISTORY` 追加一条**，否则新旧口径样本会被混算，
而这种混算是静默的 —— 数字照出，只是没有意义。

用法
----
    /usr/local/bin/python3 ic_rerun_readiness.py
    /usr/local/bin/python3 ic_rerun_readiness.py --json
    /usr/local/bin/python3 ic_rerun_readiness.py --target-ic 0.135   # 只想检出更强的信号

退出码
------
    0 = 已就绪（该重跑 IC 了）
    1 = 未就绪（正常状态，继续攒）
    3 = 无法判定（找不到库等）**或本工具自己崩了**（v0.45.355：入口经 `step_contract.run_tool`，
        未捕获异常不再落成 Python 默认的 1——那会被编排器记成「未就绪（正常）」；`step_contract` 本身
        导入失败也是 3，此时不写 `--out`）。⚠️ **本模块其余的导入期失败仍是 1**（`run_tool` 兜不到 import，
        见其 docstring；要等编排器改走 `orchestrator_steps.py` 才与「未就绪」分得开）
        ⚠️ 3 而非 2：编排器 `run_step()` 把 2 保留给"脚本不存在"。

`--json` / `--out` 的输出契约（v0.45.355，`step_contract`）
---------------------------------------------------------
原有的键**原样留在顶层**（编排器 Step 11 的内联解析照常读），外加外壳六键：
`schema_version / tool / date / generated_at / status / attention`。
    · `date` = 这次运行服务的业务日（`--today`，缺省 `step_contract.business_today()` = 洛杉矶当日）——
      消费方拿它与自己的 DATE_STR 比新鲜度，所以**要显式传 `--today`**：编排器的 DATE_STR 取本机时区，
      2026-11-01 起冬令时每天有一小时与洛杉矶日差一天（见 `business_today` 的 docstring）；
    · `status` 是「要不要人看」，与退出码**分开**：`ok` / `attention` / `undetermined`（找不到库，退出码 3）/
      `error`（崩溃，退出码 3，由 `run_tool` 写）；
    · `attention` 由本工具从**结构化数据**逐条列出（就绪、池漂移、世代边界报警、三个前瞻检验的
      无法判定 / 陈旧 / 已到检视点、维度 IC 协议 H1 锚点的截止日 …），**不从 `--quiet` 那行的图标反推**——
      H1 锚点「须早于 2026-10-12」那种写在 ⏳ 段里的截止日，按图标读永远报不出来。
`--quiet` 那一行的格式与退出码 0/1/3 **不因外壳改变**。

F&G 子状态的时间预算与检查点（v0.45.392）
-----------------------------------------
编排器 Step 11 在 `run_step --timeout 60` 下跑本工具；`--out` 原先只在最后写一次，而 F&G 敞口门前瞻检验
（`fg_exposure_gate_forward_status`，逐日真实重放、要打 yfinance）在 09-30 拖到 >60s ⇒ 进程被杀、**整份**
就绪度 JSON 没写出来，连与 F&G 无关的世代边界核对也一起丢了。v0.45.391 把健康路径压到约 12s，但整段取数
被拒时退回逐次直连（实测约 56s），限流日仍会超时。于是：
  · F&G 子状态放进**子进程**、开跑时就起（与其余各项并行），带截止时刻 `--budget-seconds`（从 `main()`
    开始计；0 = 不限时）。缺省 `FG_BUDGET_SECONDS_DEFAULT` 自 v0.45.446 起是 0：预算由**有看门狗的调用方**给
    （编排器 Step 11 显式传 45，v0.45.437），每周任务 / 手动运行没有看门狗、不该被截断。到点 ⇒ TERM → 宽限 → KILL 子进程，
    F&G 段渲染成 `cannot_judge` + 专属 attention `ic_rerun.fg_exposure_gate_forward.budget_exceeded`；
    子进程自己崩 / 输出不合约定 / 起不来 ⇒ `….child_failed`。都**看得见**，不吞。
    为什么不用 SIGALRM / 协作式截止：会在 `paper_portfolio.run_replay` 的 finally（`CONFIG.clear()` 与
    `update()` 之间）里抛出、把本进程的 CONFIG 弄成空的，也打断不了 C 层的 curl 卡顿；子进程里坏了就坏了。
  · 其余各项（`assess` / 共振 / 维度 IC / 世代边界）先算完，`--out` **先写一次检查点**——F&G 段是显式占位
    `cannot_judge`「进程在 F&G 重放结束前终止」（attention `….interrupted`）。进程之后被杀，编排器（先删文件、
    再按 `--run-start` 核新鲜度）读到的就是这份检查点：边界核对与 IC 摘要照常可用。正常结束时被完整结果原子覆盖。
  · `__main__` 装 SIGTERM → `SystemExit(143)`：编排器只 TERM 本进程（不是进程组），子进程收不到——由 `main()`
    的 `with` 退出时连带终止它、再删它的私有临时目录。143 原样保留，编排器照旧把它记成超时（124）。子进程自己
    **不**装这个处理器（异常会被 curl_cffi 的 C 回调吞掉，实测），TERM 即死。父进程被 KILL 时子进程靠自己的
    看门狗（父进程没了 / 超过自身时限）退出。
JSON 形状不变：键与键序同 v0.45.391，F&G 段仍是 `{status, line}`。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Set

ALPHAHIVE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ALPHAHIVE_DIR))

# 编排器工具输出契约（v0.45.355），仓内同目录模块，需先插 sys.path。
# 它本身导入失败（缺文件 / 语法错 …）⇒ 置哨兵，`__main__` 入口见哨兵退出码 3——不让它落成 Python 默认的 1
# （= 本工具的「未就绪（正常，继续攒）」）。⚠️ 只兜这一个 import：本模块其余的导入期失败仍是 1。
try:
    import step_contract  # noqa: E402
    _STEP_CONTRACT_IMPORT_ERROR: Optional[str] = None
except Exception as _e:  # noqa: BLE001 —— 连语法错也要兜：哨兵只记下原因，入口据此退出码 3
    step_contract = None
    _STEP_CONTRACT_IMPORT_ERROR = f"{type(_e).__name__}: {_e}"

# v0.45.260（数据根迁移阶段 2）：DB_PATH 此前是从 ALPHAHIVE_DIR（`__file__`
# 派生）算出的模块级常量——完全不读 `ALPHA_HIVE_HOME`。改为覆盖钩子 +
# 调用时求值，与 `signal_archive.py` 等模块同一模式；`ALPHAHIVE_DIR` 本身
# 保留 —— 它只喂上面的 `sys.path.insert`，用途合规。
DB_PATH = None


def _db_path() -> Path:
    """`pheromone.db` 路径，**调用时求值**。"""
    if DB_PATH is not None:
        return Path(DB_PATH)
    from hive_logger import PATHS
    return Path(PATHS.db)

# ── 样本世代边界 ────────────────────────────────────────────────────────────
# 每条 = (首个受影响的业务日, 版本, 改了什么)。**只追加，不改写**（审计轨迹）。
# 判据取最后一条：它之前的样本与现在的口径不可比。
#
# ⚠️ 再次改动 expected_returns / predict_probability / RivalBee 特征来源时
# **必须追加一条**。漏了会让新旧口径样本被混算，而混算是静默的。
#
# ⚠️ v0.45.265：追加时**同步**在 `signal_archive.COHORT_SIGNAL_SCOPE` 声明这条边界
# **直接**改了哪些归档信号（只动 final_score 就写空元组；下游由依赖边自动推出）。
# `signal_archive.analyze()` 靠它给每个信号切世代 —— 漏了测试红，运行时按全部信号切。
#
# ⚠️ v0.45.334：**只挪日期的更正条目怎么追加**（例：推送晚于边界日，要把边界顺延一天）——
#   ① 新开一个 version 标签（`tests/test_signal_archive_generations.py::test_boundary_versions_are_unique`
#      要求标签唯一），reason 以「更正」开头、写明更正的是哪条；
#   ② 在下方 `_CORRECTS` 登记 `新标签 → 被更正的标签` ⇒ `cohort_boundary_evidence` 沿用被更正
#      条目的归档印记（不登记 ⇒ 它如实回 `no_marker`，边界从此核不了）；
#   ③ `signal_archive.COHORT_SIGNAL_SCOPE` 照被更正条目的范围抄一份（不抄测试红）。
# 更正不是新改动，只挪「同一改动的首个受影响业务日」；`assess()` 照旧取末条，自动用新日期。
_COHORT_HISTORY = [
    # v0.45.275（P1 补登）：以下两条真实发生在**表的第一条之前**——本表 2026-08-17
    # 才开张，此前的系统逻辑改动从未登记（见本文件与 signal_archive.py 顶部的
    # 「已知盲区」说明）。补登不是替历史挑错，是把当时已经真实发生、
    # 且按本表判据（哨兵语义/来源/算法改变）本就该记的两条边界找出来、按实际
    # 部署日期插入。两条都只影响各自单一信号，未在任何下游依赖边里出现，
    # 插入不改变任何已注册边界的 `cohort_start()`（取列表最后一条不变）。
    # v0.45.472（补登，早于表的第一条，按实际部署日期插入，理由同上方 v0.45.275 那段）：
    # ⚠️ v0.45.479 二次检查：下面 reason 里「06-29 当天的快照已由更早的扫描写下、首个完整 CBOE 日是 06-30」不对——
    #   06-29 的 11 份快照都写于 c738c567 进 main 之后，归档那次运行（.swarm_results_2026-06-29.json）10 只里 9 只是 CBOE
    #   （唯一的 AMZN 是 Yahoo 空链、已隔离）。严格说边界该是 06-29。没有改：本表必须按日期升序，而判据取「列表里最后一条」，
    #   往**前**挪日期的更正条目放不进去（历来的更正都是往后顺延）；代价是 06-29 那 9 行 CBOE 口径的 GEX 落在旧世代。
    #   reason 原文有摘要钉（只追加不改写），故更正写在这里与 CHANGELOG v0.45.479。另：「只影响这一个信号」严格说 v0.45.349
    #   之前 GEX 还经 gex_signal / Bear gex<0 下限进过 Oracle 分与 bear.options_bear——那两个已在更晚的边界换代，结果不变。
    ("2026-06-30", "v0.34.0",
     "期权链主源由 yfinance 翻成 CBOE（c738c567，06-29 12:28 PDT 进 main；06-29 当天的快照已由更早的扫描写下，"
     "首个完整 CBOE 日是 06-30）。`options.gamma_exposure` 因此换了量：yfinance 主源时代（BS gamma 自 03-16 起注入）"
     "gamma 用 Black-Scholes 补、S 取「OI>50 的看涨行权价中位数」（analyze 调 fetch_options_chain 从不传价，"
     "v0.45.468 才改用真实价）；CBOE 时代 gamma 来自 CBOE 本身（缺失才按真实价补）。两段不可混算。"
     "只影响这一个信号（P/C、总 OI、IV 不依赖 gamma 的 S）；CBOE 时代里退到 yfinance 备用链的已知日子另走 QUARANTINE。"),
    ("2026-08-15", "v0.43.24",
     "GuardBeeSentinel 的 VIX 取数改走 CBOE 优先（脱离 yfinance 限流）。Step 1"
     "（同版更早提交）把「宏观数据整体降级」时的 vix/yield_curve/gold_trend 一律"
     "改判 None，不冒充观测值——**该步验证过不改评分**（base 常量 20.0/\"unknown\"/"
     "\"stable\" 本就不触发任何 regime_vote 分支，故不登记）。Step 2 才动了口径："
     "新增 `vix_source` 逐字段判定，宏观整体降级但 CBOE 仍供得上真实 VIX 的那些天，"
     "VIX 由「跟着整体一起丢弃」变成「按真实值参与 regime_votes」，直接改变"
     "`_calc_macro_adjustment` 的 `score_adj` → `guard.macro_adj` → GuardBee 分。"
     "`guard.macro_adj` 是叶子信号（不读系统输出），此前从未被 `COHORT_SIGNAL_SCOPE`"
     "点名，全史里悄悄跨这条边界池化。未重放验证具体翻转率，按代码出边保守登记。"),
    ("2026-08-15", "v0.43.25",
     "ScoutBeeNova 的 `momentum_5d` 缺失哨兵由 `float(stock[\"momentum_5d\"] or 0.0)`"
     "（伪造「持平」）改为诚实 `None`。原提交实测：该伪造值让 `sentiment.py` 的情绪"
     "背离检测在近 28 个扫描日的 395 次判定里**全部** severity=0——0.0 永远够不到"
     "阈值，背离检测结构性失灵。`price.momentum_5d` 直接抓 "
     "`agent_details.ScoutBeeNova.details.momentum_5d`，是叶子信号，此前从未被"
     "`COHORT_SIGNAL_SCOPE` 点名，全史里悄悄跨这条边界池化。"),
    ("2026-08-17", "v0.44.1~0.44.3",
     "expected_returns 去偏 + probability 居中 + RivalBee 三特征接真实数据"),
    ("2026-08-26", "v0.45.2~0.45.15",
     "v0.45.275（P1 补登）：同一批「静默降级六处」修复里两处真正改了评分输入的"
     "（其余如 ticker 正则、gh-pages、标的丢失重试、ML 特征插补属报告/管道层，"
     "不动本条）。① BuzzBeeWhisper 的情绪-价格背离检测：此前 momentum 为 None 时"
     "仍传 `0.0` 给检测器（注释写「跳过」，代码却当「持平」），检测器里"
     "`divergence_type=\"unavailable\"` 那条分支因此永远不可达；改为直传 None 让"
     "它生效。② 同版 `data_pipeline.py` 把 `volatility_20d` 的缺失伪造默认值由 "
     "`0.0` 改为 `None`（原判据：σ=0 在风险引擎里等于「零风险」，比崩溃更危险），"
     "BuzzBeeWhisper 的波动率信号分支同步改为 None→中性 50、不再被 0.0 误判"
     "「低波动/稳定」。两项均改变 `agent.BuzzBeeWhisper.score`（背离分与波动率信号"
     "都是 sentiment_composite 的加项），`price.volatility_20d` 是 Buzz details 对"
     "该量的直接透传，随源头改哨兵语义。均为叶子信号，此前从未被 "
     "`COHORT_SIGNAL_SCOPE` 点名。⚠️ `price.volume_ratio` 同批也改了 dataclass "
     "默认值，但排查发现至少一条取值路径（`CBOESource`）当时仍硬编码 `or 1.0`"
     "未清，是否可达未验证，本条不认领——留在 `NEVER_SLICED_TODAY`。"),
    ("2026-08-26", "v0.45.30",
     "拥挤度口径变更：删除 polymarket_volatility（原 15% 权重，实测 76% 为常数 20、"
     "其余变化来自 |momentum_5d|*0.8 的动量伪装，属常数稀释+暗中双计），"
     "其余五项按原比例重归一化；缺失分量改为在现存分量间重归一化而非按 0 计。"
     "拥挤度 → ScoutBee signal 维度 → final_score，故为世代边界"),
    ("2026-08-26", "v0.45.31",
     "v0.45.275（P1 补登）：ChronosBeeHorizon 的催化剂来源抓取失败时，此前 except "
     "只打 warning 就继续，「抓取失败」与「确实没催化剂」产出同形（都是 "
     "score=4.0/discovery=\"无近期催化剂\"）。原提交实测 90 个扫描日里 9 天（10%）"
     "出现该值 >75% 标的集体塌缩、最重单日 26/27 只。改为来源全不可得时返回 "
     "`make_error_result`，走 `queen_distiller` 的缺失维度通道（动态填充 + 覆盖度"
     "压缩），不再冒充「查过、确实没有」。`_cat_count` 等三个抽取器的代码注释里"
     "已经点名过这次改动（\"自 v0.45.31 起 ChronosBee 返回 error\"），但当时没人把"
     "这份认知写进 `COHORT_SIGNAL_SCOPE`——`agent.ChronosBeeHorizon.*` 与 "
     "`catalyst.*` 三个抽取器全是叶子信号，全史里悄悄跨这条边界池化。"),
    ("2026-08-26", "v0.45.32",
     "v0.45.275（P1 补登）：紧接上一条同日——移除 ChronosBeeHorizon 两条人工维护的"
     "前瞻催化剂来源（`catalysts.json` 与硬编码 `create_nvda/vktx_catalysts`），"
     "催化剂来源自此只剩自动可核实的 yfinance 财报日历。原提交实测两条旧来源均已"
     "腐烂或有错（`catalysts.json` 实测仅 6/30 只标的、窗口内 0 事件；VKTX 硬编码"
     "曾有两条内容错误的 critical 级条目，把二期试验当三期、把 2027 年指引写成 "
     "2026-08-15）。这直接改变 `catalysts_found` 这个列表本身（不只是失败时的"
     "语义），进而改变 `agent.ChronosBeeHorizon.score/direction` 与 "
     "`catalyst.count/nearest_days/max_weight` 四个下游抽取器的取值——与上一条"
     "（v0.45.31，改的是「抓取失败时怎么办」）是两次独立的定义变更，各自登记。"
     "取「最后一条适用的边界」语义下，这四个信号的当前世代实际起点由本条决定"
     "（在列表里晚于 v0.45.31）。"),
    ("2026-08-27", "v0.45.50",
     "Phase 1 静默降级批量修复（**一次性合并**，避免分批各消耗一次世代边界）："
     "① 拥挤度全分量不可得时返回 None 而非 0.0 —— 旧行为 score=20.59 →「低拥挤」"
     "→ adjustment_factor **1.2 加分**，即数据缺失被当成利好；三只消费蜂改走中性。"
     "② 训练集剔除维度缺失样本（此前补 5.0 派生出整行自洽的假样本；实测损失 3.1%）。"
     "③ σ / 0DTE 两处守卫解除上游架空：risk_engine 不再 `or 30.0`，"
     "advanced_analyzer 与 options_analyzer 不再把真实 0DTE 用 `or 30` 改写成 30 天"
     "（T 差 60 倍，恰在 gamma 最大的到期日）。"
     "④ STRONG BUY / BUY 评级闸不再因 rr 缺失而通过（旧默认值 2.0/1.5 恰好等于两档阈值）。"
     "⑤ 论点失效闸 schema 迁移 —— 此前配置全是人读散文、求值器要机器可比字段，"
     "**从未触发过一次**；按全历史 1191 观测的分位重新校准后触发率 6.35%。"
     "⑥ paper_portfolio alpha 不再等于组合收益本身；信息素坏值由 1.0 最大值改 0.5 中位。"
     "以上均改变 final_score / dimension_scores / 训练样本，故为世代边界"),
    ("2026-09-05", "v0.45.128",
     "① Oracle 期限结构 / 25Δ skew 的 IV 来源由 yfinance 期权链换为 OptionsAgent 的 CBOE 结果"
     "（档位与分值不变，只换源）。2026-09-04 全量核对：yfinance 近月 ATM IV 中位 15.6%、"
     "9/29 只 <8%（NVDA 4.44% vs CBOE 33.4%），skew 系统性偏高（~1.2 vs ~1.0）→ "
     "options_score Δ 中位 +0.30、范围 [-0.5, +1.7]、21/30 非零。"
     "② Bear 估值项 P/E 复活：fast_info.pe_ratio 在 yfinance 1.2.0 恒 None，该项自 v0.45.54 "
     "起 496 条零命中；改读 .info trailingPE，档位 35/50/80 不变，09-05 实测 6/30 只命中。"
     "两项均改变 options_score / Bear 分 → final_score，故为世代边界。"
     "边界取部署日 2026-09-05（下一次定时扫描 2026-09-08，09-07 Labor Day 休市）：任何自此起的扫描"
     "都是新口径，含手动补跑——边界若写成 09-08，中间手动跑出的样本会混进旧世代"),
    ("2026-09-07", "v0.45.151",
     "RivalBee 的 catalyst_quality 来源修复，两处："
     "① `PheromoneBoard` 新增不受 MAX_ENTRIES 溢出淘汰影响的定点索引，`_read_peer` 改走它——"
     "旧行为下 `_entries` 溢出按 `nlargest(80, key=(self_score,...))` 截断、**先扔分最低的**，"
     "而 MAX_ENTRIES=80 是按注释里「9 只标的」的年代定的、watchlist 现为 30 只（一轮约 210 条），"
     "于是 ChronosBee「无近期催化剂」恒落的 4.0 在 RivalBee（Phase-1.4）读到之前就被挤出去了。"
     "② 真读不到时 `catalyst_quality` 由众数哨兵 \"B\" 改为 `None`（→ `_encode_catalyst` → NaN）。"
     "实测（当前世代 188 份生产 JSON，用 `expected_returns` 闭式反解出实际用过的等级）："
     "真值≠\"B\" 的 39 份里 27 份被记成 \"B\"，流向**全部**是 C→B，即 magnitude 0.7 当成 0.9。"
     "改前/改后全量对照 n=173：**probability 变化 0/173 ⇒ final_score / ml_adjustment 位移恒为 0**，"
     "`expected_30d` 变化 24/173、最大 |Δ| 6.13 百分点。"
     "⚠️ 之所以 final_score 位移为 0 仍登记边界：`ml.expected_7d` / `ml.expected_30d` 进 "
     "`signal_archive`（本工具收尾推荐的 `signal_archive.py --analyze` 正是分析它们），"
     "且 Δ=0 是**当前 HGB 模型**的性质（catalyst 置换重要度 0.0、B/C 落同一叶）而非定义性质——"
     "降级链上的 SimpleMLModel 给 catalyst 0.25 权重，同一改动在它上面 Δ≠0。定义变了就登记。"
     "边界取部署日 2026-09-07（上一条边界 09-05 至今 `predictions` 内 0 条样本，"
     "下一次定时扫描 09-08）⇒ 本次追加**不作废任何已累积样本**"),
    ("2026-09-07", "v0.45.156",
     "`PheromoneBoard.detect_resonance` 改读不受 MAX_ENTRIES 溢出淘汰影响的定点视图"
     "（`_live_agent_entries`，复用 v0.45.151 的 `_latest_by_agent`）。"
     "旧行为：共振直读 `_entries`，而它溢出时按 `nlargest(80, key=(self_score,...))` "
     "截断、**先扔分最低的**；MAX_ENTRIES=80 是按「9 只标的」的年代定的，"
     "watchlist 现 30 只、一轮满编 9 条/标的 ≈ 270 条。"
     "实测（生产 `pheromone_compact` 即共振同一次 distill 内的板快照，"
     "712/725 = 98.21% 逐字段复现生产 `resonance`，另有两条独立自证）："
     "当前世代 191 份丢 628/1719 = 36.53% 条目，且**缺失与方向强相关**——"
     "bearish 丢 50.7% vs bullish 丢 12.6%（4.0×）⇒ "
     "共振方向翻转 **29/191 = 15.2%**，`resonance_detected` 翻转 **40/191 = 20.9%**"
     "（生产判共振 81 次、真值 61 次），`consistency` 被高估 59.2%（均值 +0.301），"
     "其中 **39/191 = 20.4%** 被记成 1.0「完全一致」而那轮其实有条目被挤掉。"
     "共振同时驱动两处 `final_score`：① GuardBeeSentinel 的 risk_adj 维分"
     "（`7.0 + consistency*2.0` vs `avg_score*0.8`，其自身那次共振判定实测翻转 13.1%）、"
     "② QueenDistiller 的 `confidence_boost`（`rule_score = adjusted_score*(1+boost/100)`）。"
     "**MAX_ENTRIES 的值未动**（改它会一次性改变每个板消费方）；"
     "`get_top_signals` / `snapshot` / `compact_snapshot` 仍受截断，待独立测量"
     "（其中 GuardBee 那条通道已由下一条边界 v0.45.163 量测并处理）。"
     "边界取部署日 2026-09-07：上一条边界（同日 v0.45.151）至今 `predictions` 内 "
     "**0 条样本**（`ic_rerun_readiness` 输出「世代内还没有扫描产出」），"
     "下一次定时扫描 09-08 ⇒ 本次追加**不作废任何已累积样本**，"
     "且不新开空分区（与 v0.45.151 同日，**扩展**该标签而非另起）"),
    ("2026-09-07", "v0.45.163",
     "GuardBeeSentinel 的 risk_adj 维分改走**普查**读法 `PheromoneBoard.get_live_signals`，"
     "不再用 `get_top_signals(ticker, n=5)`。旧行为把**排行榜**当**普查**用："
     "`avg_score`（窗口均分）与 `consistency`（`max(bull,bear)/total`）两个量都从那个 n=5 "
     "窗口导出，而它们决定 risk_adj（共振时 `7.0+consistency*2.0`，否则 `avg_score*0.8*adj_factor`）；"
     "`dimension_scores.risk_adj == agent_details.GuardBeeSentinel.score` 实测 193/193 逐份相等，"
     "risk_adj 权重实测 ≈0.20 ⇒ 直接进 `final_score`。"
     "两个缺陷叠加：① `_entries` 溢出按 `nlargest(80, key=(self_score,...))` **先扔分最低的** "
     "⇒ 幸存者均值按构造偏高；② `n=5` 本身——`alpha_hive_daily_report.py:442` 的顺序契约让 "
     "Guard 之前恒有 6 只蜂发布，窗口 **191/191 = 100%** 装不下。"
     "仪器：`details.top_signals_count` 是生产自己写的直接观测量（`guard_bee.py:214`），"
     "用它 + consistency + adjustment_factor + 落盘的全部下游修正逐份重算 GuardBee.score，"
     "**191/191 命中**；第二条自证 `agent_details[蜂].score` vs `pheromone_compact.s` "
     "780 对上 / 16 对不上，16 条**全部**是 CodeExec 占位顶掉真实结论的同一形状 ⇒ 0 条无法解释。"
     "实测（当前世代 191 份）：窗口取不满 5 条 **91/191 = 47.6%**（旧世代 ≤16 只标的时 1.8%）；"
     "按窗口条数分层 Δrisk_adj 单调 —— n=1 **−1.480** / n=2 −1.090 / n=3 −0.804 / n=4 −0.565 / "
     "n=5 −0.124（填满仍 70/100 偏高）；合计 risk_adj **185/191 = 96.9%** 与真值不同，"
     "Δ 均值 **−0.485**（生产偏高 160 / 偏低 25），|Δ|≥1.0 有 27 份、≥2.0 有 3 份；"
     "GuardBee 方向 **50/191 = 26.2%** 不一致，bearish 32→**63**；"
     "`consistency` 被高估 67.5%（均值 +0.116），生产记成 1.0「完全一致」的 35 份**无一为真**。"
     "传导到 final_score（Δrisk_adj × risk_adj 权重）：|Δ| 均值 0.089，67/191 ≥0.1，6 份 ≥0.3，最大 0.404。"
     "同源子通道一并修好（无需另改）：`guard_bee.py:52` 把窗口里的 `bull` 覆盖进 "
     "`real_metrics[\"bullish_agents\"]`，而 `crowding_detector.py:84` 算 `bullish_agents/6*100` —— "
     "分母写死 6、分子被窗口截断，改普查后分子回到真值（测试实测变异前后 1 → 2）。"
     "⚠️ `details.top_signals_count` 的**语义**在本边界改变（排行榜窗口条数 ≤5 → 本轮发布过的蜂数），"
     "键名保留（`details.top_signals_count` 不改名），新增相邻的 `details.census_source` "
     "（`live_agent_view` / `top_signals_fallback` / `unavailable`）供机读区分两段口径。"
     "⚠️ **v0.45.182 更正**：本条当初写的「键名保留以免断掉 `signal_archive` 的时间序列，"
     "口径由 `census_source` 机读区分」——**后半句在归档里不成立**。`signal_archive` 只抽 "
     "`guard.top_signals_count`，从不抽 `census_source`（实测归档里 0 行），而 `analyze()` "
     "既不按日期也不按本表切片 ⇒ 两段定义被池化，时间序列不是「保住了」而是被**静默重新定义**了"
     "（逐扫描日实测 count 3.43~4.33 → 恒 6.00、consistency 0.50~0.72 → 0.47~0.49）。"
     "v0.45.182 改为**改名**：`guard.consistency` → `guard.consistency_census`，"
     "`guard.top_signals_count` 摘除并改挂分布不变式。判据：判别器要放在做聚合的那一层，"
     "不是产生数据的那一层。"
     "⚠️ **v0.45.256 再更正**：改名只管住了**新写入**。`signal_archive.backfill()` 用当前抽取器"
     "重写全部历史，而新名字的抽取器当时仍无条件取 `consistency` ⇒ 一次全量回填就把旧口径"
     "写回新名字（生产库副本 dry-run：1,394 行）。现已按 `census_source == \"live_agent_view\"` 取值，"
     "见 `signal_archive._guard_census_consistency`。"
     "**MAX_ENTRIES 的值仍未动**；`get_top_signals` 的排行榜语义未动（另 3 个调用方各自待测）；"
     "`snapshot` / `compact_snapshot` 仍受截断——其中 `alpha_hive_daily_report.py:1171` 的 "
     "`agent_votes` 实测当前世代 300 份**只有 1 份**凑齐 8 只蜂（中位 3 只，BearBee 缺席 97.3%），"
     "但它只进逐蜂归因（weekly_optimizer / self_analyst / feedback_loop）**不进 final_score**，"
     "且成因里混着 3600s 墙钟过期未分离，故不在本边界内、另行处理。"
     "边界取部署日 2026-09-07：上两条边界（同日 v0.45.151 / v0.45.156）至今 `predictions` 内 "
     "**0 条样本**（本次改动前实跑 `ic_rerun_readiness.py` 确认「世代内还没有扫描产出」），"
     "下一次定时扫描 09-08 ⇒ 本次追加**不作废任何已累积样本**，且不新开空分区"
     "（与前两条同日，**扩展**该标签而非另起）"),
    ("2026-09-09", "v0.45.172",
     "`config.EVALUATION_WEIGHTS` 改写（用户明确决策，非 weekly_optimizer 自动写入）："
     "signal / risk_adj 两维归零，catalyst/sentiment/odds 按原比例重归一化 "
     "（0.1878/0.1838/0.1940 → 0.3320/0.3250/0.3430）。依据 "
     "`experiments/final_score_dilution_report.md`：干净口径下这两维 IC 为负"
     "（-0.088 / -0.084）且合计占旧权重 43.4%，抵消掉唯一方向一致的 sentiment"
     "（IC +0.168）；采用的是报告里已实测过的「仅剔除负向维度」反事实（IC +0.106，"
     "t=+1.23, p=0.219），不是另发明未测过的分配。"
     "⚠️ 证据强度如实记录：sentiment 的 p=0.012 未过 Bonferroni 校正（5 维校正后 "
     "p≈0.06），两反向维自身负 IC 也不显著（p=0.29 / 0.11）；报告第 6 节原文标题"
     "是「不建议现在改权重」，本次是用户在看过完整证据后的主动覆盖，不代表已达到"
     "项目一贯要求的显著性门槛。"
     "权重是纯聚合层改动（不改任何维度自身怎么算），可用 `replay_scoring.py` 对"
     "已累积样本离线验证，无需再等前向累积。"
     "⚠️ 边界代价：`predictions` 内 2026-09-08 已有 **30 条**样本在旧权重下产生"
     "（v0.45.163 世代内唯一一天的扫描产出），本次边界作废它们——与此前几条"
     "「0 条样本、不作废」不同，这次是真实成本，如实记录不美化。"
     "边界取部署日 2026-09-09（下一次定时扫描同日 14:00）⇒ 此刻起的任何扫描"
     "（含手动补跑）均为新权重口径"),
    ("2026-09-10", "v0.45.176",
     "⚠️ **上一条（09-09 / v0.45.172）的最后一句不成立，权重改动实际落在今天。** "
     "本条不改写上一条（审计轨迹只追加），在此如实记录：09-09 那天的 30 条样本"
     "**不是**用 config 权重打的分。原因是 `Backtester.adapt_weights()` 这条"
     "此前未被任何文档记录的通道 —— 它按 `smoothed = 0.2×config + 0.8×学习值` "
     "混合后整体顶掉 config，再经 ML 反馈乘法与政体调整逐标的改写。"
     "09-09 实测生效权重（`.swarm_results` 的 `dimension_weights`，30 只全带）"
     "signal≈0.207 / risk_adj≈0.198，config 里这两维明明已归零；"
     "落库的 `adapted_weights` 行是 0.141/0.182（config 只兑现了 **20%**），"
     "生产实际比它还高是因为 ML 反馈层又把 signal 乘了回去。"
     "v0.45.176 断开该通道（`adapt_weights` 降级为只读诊断，照 v0.44.0 处置 "
     "`weekly_optimizer` 的先例），并修掉 `gex_regime.RegimeWeightAdjuster` 的 "
     "`max(0.02, ·)` 地板（相对偏移下 w=0 恒不动，但地板把零复活成 2%，"
     "即哪怕修好上游、决策也只能兑现 ~94%）。"
     "⚠️ 边界代价：作废 09-09 的 **30 条**样本（本代唯一一天的产出）。"
     "为什么仍要加 —— 世代边界看的是**数据**不是意图：09-09 的分是 signal≈0.207 打的、"
     "09-10 起是 0，两者不可比。**不要**把本条读成「上一条白加了」："
     "09-09 权重确实变了（signal 0.28→0.207，那是 20% 兑现的部分），只是没变成它声称的值。"
     "⚠️ 同版另修 `replay_scoring.py::evaluate` 的池化口径 —— 它此前把跨日期的行"
     "摊平成一个大 Spearman，把 risk_adj 算成 **+0.047**（横截面口径是 −0.060，符号相反）。"
     "本表上一条的依据之一正是 risk_adj 的负 IC，故**用 v0.45.176 之前的 "
     "`replay_scoring` 复核过的任何聚合层结论都需要重跑**。"),
    ("2026-09-10", "v0.45.191",
     "CodeExecutorAgent 兜底分支去掉方向票。`analyze()` 第 6 步「技术分析不可用」的兜底"
     "原本是 `if price and market_cap: score=6.0; direction=bullish` ——「价格与市值都拿到了」"
     "⇒「看多」是范畴错误，数据可用性不含方向信息。`agent_memory` 台账（2026-04-06~09-10，"
     "18,120 行）：`code_executor_data` 共 870 条，**870 条（100%）是 6.0/bullish**，"
     "else 支五个月一次没走过 ⇒ 是一张恒定看多票，不是观测。现改为方向恒 neutral、"
     "分数落量表中性点 5.0，并加 data_quality={technical: fallback} 机读标记"
     "（值取 PROXY_SOURCES 既有档位，否则 DQ 汇总按 0 质量计，等于把降级升格成数据全废）。"
     "同版删掉 execute_and_analyze 等五个零调用点方法（AST 零调用 + 台账五个月零执行）。 "
     "**为什么算世代边界**：`_compute_direction_vote`（queen_distiller.py:567/595）的 "
     "bullish_count / bullish_w 遍历**全部** valid_results、不看维度 —— CodeExecutorAgent "
     "虽是 technical 维（不进五维加权），方向票照样算，直通 rule_direction → final_score；"
     "新增的 data_quality 键同样进 `_apply_triple_penalty` 的 data_real_pct → quality_factor。"
     "两条都是实读源码逐条出边走出来的，不是照抄清单（判据一）。 "
     "**幅度如实读**：兜底触发率现为 1.2%（2026-09 共 3/243 条结论条目），"
     "其余 98.8% 的行改动前后逐位相同。⚠️ **未能干净测出这一票是否 pivotal**："
     "台账里的兜底行与同日 analysis JSON 无法可靠配对（同日重扫会产生多行，"
     "如 MU 2026-09-09 两行、且当天无对应 JSON）⇒ 只给结构性判定，不给翻转率。 "
     "**边界日期取 2026-09-10（与 v0.45.176 同日、扩展同一标签，不新开空分区）**："
     "实测 2026-09-10 起兜底触发 **0 次** ⇒ 本代已有的 30 条样本改动前后逐位相同、"
     "确实可比，**作废 0 条**。同 v0.45.163 对 09-07 那三条的处置。"),
    ("2026-09-11", "v0.45.197",
     "Dealer GEX 换取数视图：由与 IV/skew/期限结构共用的截断主链"
     "（`cboe_options._select_expiries`，DTE≥7 的前 4 个到期日，且那个 DTE 因 "
     "`today` 带时分秒而恒少一天 ⇒ 实为「≥8 个日历日」）改为同一份 CBOE payload 的"
     "**全到期日视图**（`fetch_cboe_chain_for_gex`，日历口径、未到期全要、上限 24）。"
     "⚠️ 这是**换数据源**不是聚合层改动 —— 历史上没存过近月合约的 gamma/OI，"
     "`replay_scoring` 离线重放**做不到**，只能前向累积。"
     "依据：26 只标的实测「取最近 K 个到期日捕获的 net GEX 占全链百分比」"
     "K=4 → 中位 63.9%/最低 **−73.3%**（22/26 只 <90%）；K=8 → 73.6%/−29.8%；"
     "K=12 → 96.3%/20.6%；K=16 → 100%/72.3%；K=24 → 100%/99.4%。"
     "负百分比 = 部分和与全链**符号相反** ⇒ `total_gex` 只有在全链上才良定义，"
     "旧口径不是「偏小」而是**符号不可靠**。2026-09-11 端到端实测 27 只可比标的"
     "符号翻转 2 只（CRM neg→pos、NEE pos→neg），量级 NVDA 11.52→535.90。"
     "⚠️ 影响面：GEX 只经 `gex_regime.RegimeWeightAdjuster` 的三值 `regime` 进评分，"
     "249 条归档反事实测得翻转一次的 `|Δfinal_score|` 中位 0.050 / 最大 0.127、"
     "跨决策阈值 2/249 —— **不要把本条读成「评分会变好」**，它修的是「这个数等于"
     "它声称的东西」。代价：CBOE 当日陈旧的标的 GEX 变为不可得（不回退截断链，"
     "照 v0.45.188 `_calc_max_pain` 的先例），`regime=\"unknown\"` ⇒ 不做权重偏移，"
     "是安全降级；频次见 `scan_timing.counters().gex_view`。"
     "⚠️ **本条日期是写入时的预判，不是已核实的事实。** 写入时生产 checkout "
     "（`~/Desktop/Alpha Hive`）尚未合入本次改动，而它不自动 pull ⇒ 首个真正受影响的"
     "业务日可能晚于 2026-09-11。本表只追加不改写，若实测更晚**请追加一条更正**"
     "（先例：v0.45.176 就是这么更正 v0.45.172 的）。"
     "判别方法已做成可执行的：`cohort_boundary_evidence()` 读 `analysis-*-ml-*.json` 的 "
     "`advanced_analysis.dealer_gex.chain_view`，报出首次出现 `cboe_full_expiries` 的日期，"
     "CLI 每次都会印一行。加这个是因为本仓记过同一处栽跟头 —— 此前几条边界"
     "「核过了」其实零判别力：世代内 0 条样本时，日期写对写错的输出一模一样。"
"⚠️ 与同日落地的 v0.45.191（边界 2026-09-10）的交互：那条为了不新开空分区刻意与 v0.45.176 同日、并据实测记「作废 0 条」。本条比它晚一天，**按只取最后一条的判据，09-10 那 30 条样本会被本条作废** —— 不是它算错了，是本条改的是数据源、09-10 的分确实是用旧 GEX 口径打的。记在这里免得下一个人以为两条矛盾。"),
    ("2026-09-11", "v0.45.201",
     "OracleBeeEcho 方向去掉「在中文摘要里数关键词」那层投票。方向原为三级级联，"
     "分数带（唯一有中性区的那条）排最后。闭式反解 agent_memory 1789 行"
     "（2026-04-06~09-10；`discovery` 原样存着 signal_summary，无需插桩）："
     "关键词分支决定 **982 行（55.0%）且 982 行全部判 bullish，五个月零次 bearish**；"
     "分数带只决定 141 行（7.9%）。成因是词表在本语料里单边 —— 五个看多词只有「看涨」"
     "出现过（1542 行，永远来自同一句 `检测到 N 个看涨异动`，options_analyzer.py:1397 在 "
     "`bullish_unusual > 0` 时无条件拼上，而 `bearish_unusual` 全仓不存在），"
     "五个看空词**一次都没出现过** ⇒ `_bear_count` 恒 0 ⇒ 看空半边结构上不可达"
     "（同 ChronosBee v0.43.0、CodeExecutor v0.45.191 的同族错误）。"
     "更糟的是这 982 行的 `unusual_direction` **全部**是 neutral/absent —— 专职方向"
     "探测器说「无方向」，被一个子串计数改判成看多；其中能看到 Call/Put 明细的 467 行里"
     "有 **127 行（27.2%）实际 Put > Call**。而真正有方向含义的 `做多气氛浓厚（P/C低）`"
     "（811 行）不匹配任何关键词、从不投票。 "
     "**为什么算世代边界**：Oracle 方向经 `_compute_direction_vote` 的 bullish_count / "
     "bullish_w（遍历全部 valid_results）直通 rule_direction → final_score。 "
     "**幅度**（用修复后的真实函数重放台账，与离线模型逐数一致）：bullish 88.0%→69.9%、"
     "neutral 6.3%→23.7%，迁移 bullish→neutral 311 行 + bullish→bearish 13 行，"
     "**81.9% 的行逐字节不变**。下游 `BULLISH_GATE_CONFIG(min_agents=3)` 吸收掉大部分："
     "1028 个过门格子里 76 个（7.4%）会跌破门槛。⚠️ `min_weight_pct=0.50` 需要 confidence，"
     "agent_memory 不存该列 ⇒ 无法反解，故**不报加权门槛的翻转率**。 "
     "**作废 30 条**（2026-09-10 当日全部 predictions；其中 7 行 Oracle 方向会改判）。"
     "代价按实际算：这 30 条 `checked_t7` 全为 0，尚未成熟为可用证据，"
     "损失是一个扫描日的累积量，不是已实现的回测结果。"),
    ("2026-09-11", "v0.45.209",
     "GuardBeeSentinel 的 `data_quality[\"crowding\"]` 由硬编码 \"real\" 改为按实际可得性上报。"
     "v0.45.50 给拥挤度加了降级路径（全分量不可得 ⇒ `get_adjustment_factor(None)` 返回 1.0 "
     "中性），但 DQ 标记没跟着改 ⇒ 降级行照样以 `REAL_SOURCES` 满分计入 "
     "`_apply_triple_penalty` 的 `data_real_pct` → `quality_factor` → `rule_score`。"
     "**1.0 在正常三档（1.2/0.95/0.70）里不存在**，是降级的精确指纹：台账 1710 行里 "
     "**40 行（2.3%）** adj_factor == 1.00，全部上报 \"real\"。降级值取 \"unavailable\""
     "（`PROXY_SOURCES`，0.7 档）而非新字面量 —— 按契约未分类算 0.0 分，"
     "等于把「这一项降级」升格成「这一项全废」（同 v0.45.191 选 \"fallback\" 的理由）。 "
     "**边界日期取 2026-09-11、与 v0.45.201/197 同日扩展同一标签，不新开空分区**："
     "实测 2026-09-10 起降级触发 **0 次**（40 行分布在 05-17~09-01），"
     "本代样本改动前后逐位相同，**作废 0 条**。 "
     "⚠️ 同版**未动** GuardBee 的方向票（实测它 100% 复述其余六只的多数，"
     "去掉它会让 17.5% 的过门格子跌破 min_agents=3）—— 那是设计决定，留给用户。"),
    ("2026-09-13", "v0.45.212",
     "BearBeeContrarian 与 GuardBeeSentinel 退出 QueenDistiller 的方向**计票**（`NON_VOTING_AGENTS`）。"
     "它的方向经门槛、票重、S4.5 仲裁、S5 冲突再投票决定 `rule_direction`，"
     "S5 冲突折扣与 GEX 政体调整又随方向改 `final_score` ⇒ 两者口径都变。"
     "理由是结构性的：623 条有 T+7 超额收益的记录里它 90.5% 看空、命中 50.5%（19 周 p=0.63），"
     "confidence 含「读到几个 real 源」这一可得性项、conf≥0.95 的看空命中 49.9%，"
     "且 `contrarian` 不在 ml_adjustments 表里而豁免了核心维度 0.5–0.6 的票重缩放。"
     "⚠️ **结果证据是零效应不是改善**：预注册比较（历史原样 / 现行规则重演 × 三种指标）p 全在 0.12–0.59。"
     "Guard 的方向票是其余六只多数的复述（v0.45.209：90/90），此前的「用处」只是抵消 BearBee；"
     "BearBee 退出后再摘它，预注册比较 p 0.38–0.99。原 `dissent_agents` 两名成员都不再投票 ⇒ 置空。"
     "逐位重放 793 份 JSON：新代码 ≡ 旧代码摘掉两者（方向/票重/冲突级别/分数/仲裁五项全等），"
     "方向改变 **30.3%**（摘 BearBee 32.8%，再摘 Guard 相对前者又改 9.3%）；"
     "方向分布看多 383→507、看空 236→134、中性 174→152 —— **整体明显偏多**。 "
     "**新开分区、不与 09-11 同日扩展**：09-11 那 30 条预测是旧计票产出的，"
     "与新口径不可比 ⇒ **作废 30 条**（其中已到期 0 条）。"
     "BearBee 的其它通道（bear_cap、BullVeto、contrarian 视角、报告展示）未动；"
     "Guard 的风险关门、宏观政体、共振维度（另一条复述通道，未测未动）未动；"
     "`agent_breakdown` 展示口径仍是全体，计票口径另见 `voting_counts` / `vote_excluded_agents`。"),
    ("2026-09-13", "v0.45.228",
     "投票里没有 ML 乘数的蜂（RivalBee 的 `ml_auxiliary` 不在 `ml_adjustments` 表里、CodeExec 没有维度）"
     "由乘 1.0 改为乘**当期所有乘数的均值**。乘数被下限 0.5 主导（793 份 JSON 中位 0.500，"
     "odds 82.8%/catalyst 75.2%/signal 67.2% 的时候恰为 0.5），「1.0 = 平均」不成立 ⇒ 两只豁免蜂"
     "拿到 1.5–2.0 倍相对票重；它们恰是 85.9%/85.3% 看多、扣 SPY 命中 48.2%/52.0% 的蜂。"
     "方向与 S5 冲突折扣、GEX 政体调整随之变 ⇒ `rule_direction` 与 `final_score` 口径都变。"
     "维度权重那个消费者乘完归一化、水平不起作用，未动。"
     "逐位重放 793 份 JSON：新代码 ≡ 评估变体（历史原样 / 现行规则重演两语料 793/793），"
     "方向改变 28.6% / 13.4%，几乎全是看多→中性（看多 507→299 / 264→191）。"
     "⚠️ **结果证据零效应、点估计略微不利于本修复**：预注册三指标 p 0.45–0.87、池化均值全为负；"
     "被拿掉的看多跑赢 SPY 55.2%/60.9%，同日全池基准 53.7%/54.5%，匹配抽样 p≈0.13（事后加的对照）。 "
     "**与 v0.45.212 共用 2026-09-13 标签、不新开分区**：该边界之后到本版落地 predictions 0 条、"
     "无扫描进程 ⇒ **作废 0 条**。"),
    ("2026-09-13", "v0.45.235",
     "GuardBeeSentinel 退出 `PheromoneBoard.detect_resonance`（`RESONANCE_EXCLUDED_AGENTS`）。"
     "共振要「多源独立印证」，Guard 的方向是其余六只多数的复述，复述时给同向方凭空多一个 `risk_adj` 维度"
     "并抬高 consistency ⇒ Queen 的 `confidence_boost` → `rule_score` → 惩罚 → 冲突折扣 → `final_score` 口径变。"
     "方向不变（共振不进计票）。逐位重放 681 份 JSON：新代码 ≡ 评估变体（两语料 681/681），"
     "分数改变 36.4% / 11.3%（中位 −0.32 / −0.30）；final_score 逐日 IC 变化 p 0.89 / 0.77，"
     "现行规则下纸面组合入场 0 变化 ⇒ **对收益无可测影响，只是在抬分数**。"
     "Guard 读同伴的普查视图 `get_live_signals` 未动；BearBee 在看空共振里的计入未动（另一个设计决定）。 "
     "**与 v0.45.212 / v0.45.228 共用 2026-09-13 标签**：该边界之后到本版落地 predictions 0 条、无扫描进程 ⇒ **作废 0 条**。"),
    ("2026-09-14", "v0.45.234",
     "CBOE CDN 收盘后发来**当天盘中生成**的 payload 时，`close` 是那一刻的成交价而非官方收盘，"
     "旧 vintage 校验只比日期、official_price 只看本机钟，两道都放行 ⇒ 被当官方收盘进入数据管道。"
     "现改为 `last_trade_time` 离该场收盘 >60s 即标 `cboe_stale_intraday`，数据管道拒收、改取后续源"
     "（yfinance 日线收盘）。受影响标的的 `price`（ScoutBee 等）与 OracleBee 传给 OptionsAgent 的 "
     "`stock_price`（GEX / 异动 / ATM IV 窗口 → options_score）随之变 ⇒ `final_score` 输入口径变。"
     "量级：08-27~09-11 下午快照 185 份里 33 份偏离官方收盘 >0.05%、12 份 >0.5%（最大 1.25%），"
     "即每天约 3~8/30 只、偏差多在 1% 内。`price_at_predict` 同源，旧行 T+7 收益起点带同样偏差（未改写历史）。"
     "边界时点 2026-09-14 那天 predictions 0 条 ⇒ 若本版在当日扫描前进生产，**作废 0 条**；"
     "否则 09-14 那 30 条是旧口径，应顺延本条日期。"),
    ("2026-09-14", "v0.45.238",
     "期权快照槽位由太平洋墙钟日期 `pdt_today()` 改为**数据所属的 ET 交易会话**（09:30 ET 前算上一交易日），"
     "命中校验同步改为比会话、不再 `_snapshot_timestamp.startswith(pdt_today())`。"
     "旧判据与槽位名是同一个墙钟 ⇒ 跨午夜（或盘前）写入的前一会话数据自证通过，次日正式扫描一进门命中、"
     "从不取自己的链 ⇒ OracleBee 的 IV/P/C/GEX/OI/Max Pain/异动 → `options_score` → `final_score` 整体晚一个会话。"
     "普查 cache/ 1309 份常规快照：**171 份（11 个槽位日）装的是前一会话**；日志实证 09-03 命中 42 次、"
     "09-09 命中 45 次（`_snapshot_stock_price` 分别 24/30、26/30 等于上一交易日官方收盘）。"
     "坏槽位还有盘前（08-14 02:13）与午夜后起跑（07-23/24）两种来源，故按会话而非「扫描开始时钉日期」修。"
     "**历史快照与台账未改写**。 "
     "收盘后跑的生产扫描里会话日期 == 太平洋日期，文件名与评分输入不变（快照多两个键），只有跨午夜/盘前的日子会不同。 "
     "**与 v0.45.234 共用 2026-09-14 标签、不新开分区**：2026-09-13 起到本版落地 predictions 0 条（只读核对），若本版在 09-14 定时扫描前进生产 ⇒ **作废 0 条**；否则同 v0.45.234 顺延。"),
    ("2026-09-14", "v0.45.243",
     "补跑（`--date`）的 yfinance 缺目标日收盘时，兜底由「直接取云端快照 `price_at_fetch`」改为 "
     "`cloud_snapshot_loader.load_official_close`：按 `last_trade_time_et` + 抓取时刻判是不是官方收盘"
     "（与 v0.45.234 同一判据），不是则取其后第一份快照的 `prev_day_close`（归属自证），再不行标不可用。"
     "受影响标的的 `price` 与传给 OptionsAgent 的 `stock_price` 变 ⇒ `final_score` 输入口径变。"
     "量级（云端 290 份全量重放，对 yfinance 官方收盘）：旧兜底 64 份错价（>0.05%）；新兜底 278 份对、0 份错、"
     "12 份标不可用。实例：08-28 DE 入库 624.85 → 630.33。 "
     "**与 v0.45.234 共用 2026-09-14 标签、作废 0 条**：只影响**补跑**且只在 yfinance 缺该日收盘时触发；"
     "补跑本世代日期（≥09-14）的行此前一条都没有（09-14 predictions 0 条），"
     "补跑更早日期落进的是已被本表排除的旧世代 ⇒ 不存在新旧口径混算。"
     "同版 `close_correction` 的 CBOE 交叉印证改按 last_trade 归属——只动 `price_at_predict` 校正的"
     "拒改/印证判定，且须人工 `--apply`，不是评分输入，不另立边界。"),
    ("2026-09-18", "v0.45.279",
     "ScoutBee `crowding.comp.consensus_strength` 的数据来源 "
     "`real_data_sources.get_bullish_agents_count` 改用不受 `MAX_ENTRIES` 溢出淘汰"
     "影响的 `board.get_live_signals`（此前用 `get_top_signals(ticker, n=10)`——"
     "v0.45.151/156/163 三次分别为 Rival/共振/Guard 修过的同一个「排行榜当普查用」"
     "缺陷，v0.45.163 就点名过这处未迁，一直没人接手），并按身份精确过滤到 4 个"
     "真正的 Phase-1 同伴（Oracle/Buzz/Chronos/CodeExecutor，排除 Scout 自己）。"
     "同时把 `board is None` / 读取异常的哨兵值由硬编码 `3`（「6 个里 3 个看多」，"
     "从不产生 None）改为诚实 `None`，交给 `crowding_detector` 早在 v0.45.50 就"
     "建好、但对这个分量从未生效过的缺失分量重归一化通路处理。"
     "算法/来源/哨兵语义三者都变了，按本表判据是世代边界。"
     "量测局限：这是 race-condition 依赖的读取，没有历史快照能重建 Scout 读板"
     "那一刻的真实板面（`pheromone_compact` 拍得太晚），故本次只能证明机制存在"
     "（合成板复现：洪水后排行榜漏计、普查不受影响），不给生产翻转率——那个数字"
     "不存在，不编，见 `tests/test_bullish_agents_census_eviction.py` 模块 docstring。"
     "⚠️ 边界代价：作废当前世代（09-14 起）已积累的 **120 条**样本"
     "（4 个扫描日 × 30 只，`predictions` 实测）——`composite.final_score` 是 "
     "`ALWAYS_SLICED`，任何新条目无论 `COHORT_SIGNAL_SCOPE` 怎么写范围都会"
     "无条件牵动它，无法只切窄。这是本表近期唯一一条真实作废非零样本的记录"
     "（相邻几条都是「0 条」或历史回填）；120/25 周所需的 175 天 ≈ 2.3%，"
     "量级与 v0.45.172（30 条）/v0.45.212（30 条）相当，用户已知情并主动接受。"
     "同时如实记录：`config.EVALUATION_WEIGHTS` 里 `signal`/`risk_adj` 两维现为"
     "0，本次修复对 `final_score` **当前**无可测影响——受益的是 `crowding.score`/"
     "`ml.expected_7d`/`30d`（RivalBee 特征，走独立于 final_score 的消费路径）"
     "的数据质量，以及这两维未来被重新启用时的可信度。"
     "⚠️ `SIGNAL_UPSTREAM` 里 `crowding.comp.consensus_strength` 依赖 phase1 方向"
     "的那条边**未动**——结构上是对的（这个数字的含义确实随同伴的方向定义改变"
     "而改变，与 `ml.*` 依赖同一组方向同理），原问题「要不要留」不是这次的重点。"
     "同批加了口径标记（`ScoutBeeNova.details.consensus_census`：读板那一刻实际"
     "数到的同伴 agent_id 列表），不是替代这条依赖边，是给以后重估它的成本收益"
     "留一个可核查的观测量。"
     "已知不做：`bear_bee.py:39/512` 另有两处 `get_top_signals(n=20)` 未迁，"
     "各自独立，不搭本版的车。"),
    ("2026-09-18", "v0.45.288",
     "BearBee 读同伴条目的方式由 `_read_board_entry`（`board.get_top_signals(ticker, "
     "n=20)` + 前缀匹配）改为 `BeeAgent._read_peer`（v0.45.151 为 Rival 修的、不受 "
     "`MAX_ENTRIES` 溢出淘汰影响的定点索引，六个读点各传精确 agent_id），LLM 论点里的"
     "看多信号列表改用 `board.get_live_signals`。这是 v0.45.151/156/163/279 同一个"
     "「排行榜当普查/按身份取用」缺陷的第 5、6 处——上一条（v0.45.279）就把它记成"
     "「已知不做」。"
     "生产实测（`.swarm_results_*.json`）：全期（03-10 起 1634 行）Bear 读板 miss 在"
     "满名单（≥25 只）日子 options 19% / ml 24% / guard 30% / catalyst 45%，9~16 只标的的"
     "日子仅 0.7~3.1%，是容量效应而非上游没发布；限定到 08-24 起满名单日 18 天共 540 行"
     "（以下数字的口径）则是 21.7% / 18.0% / 32.6% / 38.0%。偏向因蜂而异：Oracle/Guard 反相关"
     "（方向 bearish 的 Oracle 有 65%（34/52）必然没被读到，且回落路径不看 iv_skew/gex/"
     "Oracle 方向、只能少算——读丢行读板值更高 63 例、更低 0 例，均差 +5.67），Catalyst "
     "反向无害（读丢的是本就贡献 0 的「无催化剂」），ML 无偏。汇总 22.4% 的行 "
     "`bear_score` 被低估（均值 +0.27、最大 +3.50），现行阈值下方向翻转 14/540（2.6%）"
     "且全部翻向看空。重放 baseline 与记录的 `rule_bear_score` 吻合 99.4%。"
     "与 v0.45.279 不同，这处**可量**：Bear 自记录了 `details.data_sources`，修复后按"
     "当日标的数分层的 miss 率应降到 ≈0（`experiments/bear_read_miss_audit.py`）。"
     "直接点名 `bear.score` / `bear.options_bear` / `bear.insider_bear`，下游"
     "（`agent.BearBeeContrarian.*`、`composite.swarm_agreement` 等）由 "
     "`_scope_closure` 带出。Bear 不计票、不进 `final_score`（无 5 维映射），所以对 "
     "`composite.final_score` **无直接影响**——但它是 `ALWAYS_SLICED`，任何新条目"
     "都无条件牵动它，无法只切窄。"
     "边界代价：**0 条**——v0.45.279 是当天（09-18）才立的，当前世代 `predictions` "
     "样本数实测为 0（`assess()` 的 `n_all_samples=0`），本条与之同日。"
     "⚠️ 前提是赶在 09-18 14:00（PDT）launchd 扫描开始前推到 `origin/main`"
     "（扫描前的 `production_sync` 会快进）；否则当天样本会混两种口径，要么把边界改到 "
     "09-19、作废约 30 条。"
     "已知不做：不改 `MAX_ENTRIES` / 淘汰逻辑；不加新口径字段（`data_sources` 已是"
     "自记录标记）；Scout/Buzz 按设计的回落（Scout 无内幕金额时本来就走 SEC）不动。"),
    ("2026-09-18", "v0.45.314",
     "`QueenDistiller` 的 data_quality 源分类补登 4 个此前未分类（按契约记 0 分）的标签："
     "成功标签 `peer_read`（RivalBee 读到 ChronosBee 真实分数，v0.45.151 引入）与 "
     "`quiet`（BuzzBee：ApeWisdom 正常返回、不在前 100 = 真实低热度）进 `REAL_SOURCES`；"
     "降级标签 `unreadable`（RivalBee）与 `failed`（ChronosBee 日历查询失败）进 "
     "`PROXY_SOURCES`（同 v0.45.191/209 判据：未分类记 0 = 把降级升格成全废）。"
     "改的是 `_apply_triple_penalty` 的 `data_real_pct` → `quality_factor` → `rule_score` "
     "这条函数 ⇒ 按本表判据登记。 "
     "**幅度如实读**：用 `.swarm_results_*.json` 全史 1696 行重放（重放器先对 977 行"
     "不含已退役 `finviz_api` 标签的行复现存档 `data_real_pct`，逐位吻合），修前最低值 "
     "84.2%，**没有任何一行低于 80% 的压缩线** ⇒ `quality_factor` 恒为 1.0，"
     "`rule_score` 全史逐位不变。可见变化只在 `data_real_pct` 本身（09-22 均值 "
     "91.4% → 96.7%，网站 hero「数据真实度」）。`unreadable`/`failed` 全史出现 0 次。 "
     "**边界日期取 2026-09-18、与 v0.45.279/288 同日扩展同一标签，不新开空分区，"
     "作废 0 条**（同 v0.45.191/209 对「改动前后逐位相同」的处置）。"
     "未来影响：数据差的日子里，此前白扣的 ~5.3pp 不再把标的推过 80% 压缩线。"),
    ("2026-09-18", "v0.45.315",
     "删除全部 Polymarket 代码（用户已停用）。OracleBee 的「无 Polymarket」分支原样成为唯一"
     "路径——生产自 v0.45.30 起只走这条（台账最后一次 `polymarket=real` 是 2026-08-25，此后 "
     "1627 行全是 `unavailable`）。**融合分逐位不变**：config 刻意保留 0.55/0.10 原值"
     "（改成同比例的 11/13、2/13 数学等价但浮点不等，1e6 组随机输入 483 组 round 后翻位），"
     "改后实测 1e6 组 0 差异；confidence 删掉的是恒 False 的加法项。"
     "唯一口径变化：OracleBee 的 `data_quality` 少了恒为 0.7 的 `polymarket` 通道 ⇒ "
     "`data_real_pct` 变化——从均值中去掉一个 0.7 项，均值 >70% 时只升不降；全史最低 84.2%，"
     "故只升、不会新触发 80% 压缩线 ⇒ `rule_score` 不变。"
     "**边界日期取 2026-09-18、与 v0.45.314 同日扩展同一标签，作废 0 条。**"),
    ("2026-09-28", "v0.45.334",
     "断开 `GexRegimeModifier` 对 rule_score 的直接加减分（上限 ±0.8，在方向投票之后施加）。"
     "`queen_distiller` 步骤 4.5 仍计算并落盘，`gex_regime_mod.gex_adjustment` 保留原名原值、"
     "语义改为「算了但没施加」，由新增的 `applied: False` 标明。"
     "**本版只断开这一条，GEX 仍经两条通道进评分**：`RegimeWeightAdjuster` 的三值 regime 权重偏移；"
     "OracleBee `options_score` 里的 `gex_signal`（`options_analyzer.py`：主链 `gamma_exposure < -0.001` "
     "得 2.0、否则 1.0，None 也按 1.0；经 `oracle_bee` 融合进 odds 维）。后者本版未动（改它是评分口径"
     "变更，须用户决定）。其幅度（评审只读重放 09-11~09-22）：去掉那 +1，210 行里 47 行 final_score 变，"
     "中位 0.31、最大 0.38 —— 47/210 已只读复核（Oracle `gamma_exposure < -0.001` 恰 47 行），"
     "Δ 幅度为评审实测、未复算；它同样挂着数据可得性：09-24/25 两天 Oracle `gamma_exposure` "
     "60/60 为 None（只读复核），负 gamma 标的因此少了那 +1。本条初稿写「自此只剩 RegimeWeightAdjuster "
     "一条通道」，评审指出后改正（本条未进 main 前）。"
     "⚠️ **更正 v0.45.197 条目**（不改写原文，照 v0.45.176 更正 v0.45.172 的先例）：那条写"
     "「GEX 只经 `gex_regime.RegimeWeightAdjuster` 的三值 `regime` 进评分」——**不成立**。"
     "GEX 一直经**三条**通道进评分：① RegimeWeightAdjuster（该条实测的 |Δfinal_score| "
     "中位 0.050 / 最大 0.127、跨阈值 2/249 只量了这一支）；② GexRegimeModifier 直接加减分；"
     "③ 上述 Oracle `gex_signal`。②③ 该条都没有提到。"
     "同段「`regime=\"unknown\"` ⇒ 不做权重偏移，是安全降级」对②也不成立："
     "取不到 GEX 的日子没有这笔（多数为负的）调整，全池分数系统性偏高约 0.11"
     "（例：09-17 全天 30/30 unknown）。"
     "**幅度**（生产 `.swarm_results_*.json` 只读逐行反推；全部为 rule_engine 模式，"
     "09-11 起 210 行全部可精确反推）：09-11~09-22 共 210 行里 **133 行（63.3%）调整非零**，"
     "非零 |Δ| 中位 **0.15**、最大 **0.60**，断开后均值 +0.107；**方向变化 0 条**（该步在方向投票"
     "之后）；跨 6.0 共 **14 条**（上穿 13 / 下穿 1）、跨 7.5 共 **1 条**（上穿）；同日新旧分 "
     "Spearman 中位 0.969、最小 0.920；非零里 89/133（67%）来自「正 GEX 且距 flip<2%」分支"
     "（那个 flip 是逐行权价看净 GEX 变号，结构上贴着现价）。纸面组合入场资格失去 3 笔（全是看空）。"
     "**边界代价：作废当前世代 120 条**（09-18、09-22、09-24、09-25 各 30；09-23 没有 `predictions` 行、"
     "也没有 `.swarm_results_2026-09-23.json`——虽有 12 份 `analysis-*-ml-2026-09-23.json`"
     "（15:11–15:16 写出），它们不进样本计数；"
     "2026-09-26 迁移后的 `~/alpha-hive-data/pheromone.db` 只读实测），其中**已到期 0 条**、"
     "当前世代 0/25 个不重叠周 ⇒ 损失的是四个扫描日的累积量，不是已实现的证据。"
     "（09-24 / 09-25 两天 GEX 全员 unknown——09-25 的扫描时刻本机 DNS 解析失败——这笔调整恰好为 0，"
     "那 60 条的分数在新旧口径下相同；但边界按「首个跑新代码的业务日」划，不按「恰好没被触发」划，"
     "否则判别印记 `applied is False` 在那两天不存在、边界无从核验。）"
     "`composite.final_score` 是 `ALWAYS_SLICED`，"
     "无法切窄（`COHORT_SIGNAL_SCOPE[\"v0.45.334\"] = ()`，各蜂自身输出不变）。"
     "**新开分区、不与 09-18 同日扩展**：09-18 / 09-22 的分确实含这笔调整，与新口径不可比。"
     "⚠️ **本条日期是前提，不是已核实的事实**：原定 2026-09-24，本版未能在那次扫描前推送 ⇒ "
     "改为 2026-09-28（周一），前提是本版在 **2026-09-28 14:00 PT 那次定时扫描之前推到 `origin/main`**"
     "（扫描前的 `production_sync` 会快进）。推送若晚于此，09-28 的样本仍是旧口径 ⇒ 须**追加**一条更正、把边界顺延到"
     "首个真正跑新代码的业务日（照 v0.45.176 的先例，不改写本条；追加方法见表头「只挪日期的更正条目」"
     "——新标签 + `_CORRECTS` 登记，否则判别器回 `no_marker`）。判别印记已做成可执行的："
     "`gex_regime_mod.applied is False` 的首见日期，`cohort_boundary_evidence()` 按版本查表比对"
     "（同版修掉它此前拿 v0.45.197 的印记去比表中最后一条、在 09-18 边界上误报 boundary_too_late 的 bug）。"
     "判别结果恒进 `--json` / `--out` 的 `cohort_boundary_evidence` 键；日期与印记不符（含「边界日"
     "之后已有归档、却一份印记都没有」——推送晚了但新代码还没跑起来的那几天）或判别器抛异常时，"
     "`--quiet` 摘要行追加第五段、以 🚨 开头 —— 此前只有人读模式调用它，而编排器 Step 11"
     "（`--quiet --out`）与周度任务（`--quiet`）都走不到，边界写错时没人会红。退出码不因它改变。"
     "同版连带：共振加成前瞻检验的 replay 按记录里的 `applied` 标记复现生产链（事后修订 1，"
     "盲化期内、0/10 合格周、0 条已到期）；`probability_scorecard._ML_ESTIMATOR_GENERATIONS` "
     "同日登记（ML 报告模型把 final_score 当特征）。"),
    ("2026-09-28", "v0.45.340",
     "BuzzBee 情绪动量调整改按**扫描业务日期**回看**归档**（维度 IC 协议修订 1 的 buzz_v1 锚点，§13.2）。"
     "此前 `_get_sentiment_momentum` 用 SQLite `date('now')`（墙上时钟、且是 UTC，写基线却用本地日期）"
     "回看 `sentiment_baseline.db`（任何一次 Buzz 运行都会写它）⇒ 同一业务日重跑取到另一段历史、不可复现。"
     "现在：as_of = `_target_date`（报告 date_str），历史 = `signal_archive` 的 `sentiment.pct` 取「≤ as_of−N」"
     "的最近一行，且参照不得早于 as_of−N−4 天（否则按无历史）。改的是产生 `agent.BuzzBeeWhisper.score` "
     "的函数（调整层）⇒ 按本表判据登记；方向由合成值决定、在调整之前，不变。"
     "**幅度如实读**：用新函数本身（生产库只读）对 `.swarm_results_*.json` 全史 1688 行重算，"
     "动量调整值改变 250 行（14.8%；其中上限生效新增 36 行），与独立核算脚本逐行一致（差集为空）；"
     "分数变化多为 ±0.2（197 行）、最大 +0.7（clamp 前）。"
     "同版把 7 个通道 `details.components` 改为全精度（原 5 个 round(…,1)）——只是记录精度，量没变，"
     "按 `signal_archive` 判据**不换代** `buzz.comp.*`。"
     "边界代价：与 v0.45.334 同日（09-28）⇒ `assess()` 的世代切点不变，额外代价 0；"
     "`signal_archive` 里 `agent.BuzzBeeWhisper.score` 及其下游自 09-28 新开世代。"
     "原定 2026-09-25，阶段 1 未在那次扫描前推送（9-24/9-25 均跑旧代码）⇒ 本条未进 main 前改为 09-28，"
     "不属「只挪日期的更正条目」。⚠️ **日期是前提**：须在 2026-09-28 14:00 PT 扫描之前推到 `origin/main`"
     "（扫描前 `production_sync` 快进）；再晚则照表头追加更正条目（须早于 2026-10-12，否则 H1 回退，协议 §13.4）。"
     "判别印记：`BuzzBeeWhisper.details.sentiment_momentum.as_of_source` 存在（此前 899/899 条归档均无此键），"
     "登记在 `_BOUNDARY_MARKERS`。"),
    ("2026-09-28", "v0.45.349",
     "中性化读 OracleBee 主链 `gamma_exposure` 的两条进分通道（用户决定，同版落地）："
     "① `options_analyzer` 的 `gex_signal`（`gamma_exposure < -0.001` 得 2.0、否则 1.0）改为恒 1.0——"
     "取的是原 None 分支本来就给的值，`options_score` 标度不变；经 `oracle_bee` 融合进 Oracle 分（odds 维），"
     "方向由分数带定（v0.45.201）⇒ 分与方向都变。"
     "② BearBee `_assess_options_puts` 的 `gex < 0 ⇒ options_bear ≥ 5.0` 下限及看空信号「GEX 负值」删除"
     "（Bear 不计票、无维度，但分数进 Queen 步骤 3 看空上限 bear_cap、方向进看空共振；BullVeto 当前 config 停用）。"
     "自此在**规则引擎模式**（生产扫描 `--no-llm`）下 GEX 进评分**只剩** `gex_regime.RegimeWeightAdjuster`"
     "（全链视图三值 regime 路由权重）；`GexRegimeModifier.confidence_modifier` 仍缩放 band_width，那是展示量、不进分。"
     "**LLM 模式本版未动（用户决定）**：OracleBee 仍把含 `gamma_exposure` 的期权结果整份交给 "
     "`llm_service.interpret_options_flow`（`smart_money_score` 以 0.6 融合进 Oracle 分，且可改写 Oracle 方向）；"
     "BearBee 仍把 `options_data[\"gex\"]` 放进 LLM 看空论点（`generate_bear_thesis`，按 0.45 融合进 bear 分）。"
     "**依据（2026-09-27 调查实测，只读）**：这个「GEX」是截断主链（≤4 个到期日、≥8 个日历日、前 40 个行权价）上的 "
     "(Σcall − Σput)·S·100·Γ·OI·dte_weight/1e6，符号是朴素的 call−put 约定，−0.001 阈值实际等于看符号；"
     "同日横截面与 P/C 相关 +0.47。2026-03-10~09-11（close_t7、同日横截面、t 分布）：被标记标的 −2.85pp"
     "（n=31 日，p=0.009），但加标的控制 −0.43pp（p=0.67）、只取不重叠日期（n=9，p=0.41）、去掉标记最多的 5 只"
     "（p=0.47）、标的内置换（CBOE 时代 p=0.78）全部消失 ⇒ 携带的是**标的身份**、不是时点；也无幅度效应"
     "（|fwd7| 标记组−其余 −0.41pp，p=0.56）。"
     "标记率（`gamma_exposure < -0.001`）在 2026-06-30 换 CBOE 源时跳升约 5–8 倍，倍数随口径而异、跳升本身稳健："
     "调查口径＝全程在池的 10 只（NVDA/TSLA/MSFT/META/QCOM/VKTX/BILI/AMZN/CRCL/RKLB），06-30 之前 "
     "15/639 = 2.3%、之后 58/318 = 18.2%（这两个分母 09-27 复核未能逐位复现，待验证）；复核的其它口径"
     "（同 10 只全部行 / 限已有 close_t7 / 全池，截至 09-11 或 09-22，`.swarm_results` 只读）为约 2.5–2.9% → 15–17%。"
     "09-24/25 两天 Oracle `gamma_exposure` 60/60 为 None（这两天两条通道恰好都没触发）。"
     "**来历**（`git log -S` 实查）：① `gex_signal` 随 2026-02-24 批量提交 2b4314b2 加入（146 个文件，"
     "`options_analyzer.py` 整文件新建）；② Bear 下限**不是**同一批：2026-03-06 的日报提交 2d757b09"
     "（46 个文件，注释「E2: 消费 OracleBee 已发布的 iv_skew / gex」）才加入——同一提交把 OracleBee 发布的 "
     "`_pub_details[\"gex\"]` 从 `result.get(\"gex\")` 改成读 `gamma_exposure`，此前结果里没有 `gex` 键、"
     "板上发布的 gex 恒为 None ⇒ 下限自加入起即生效。两处提交都没有附任何检验证据。"
     "**幅度**（同一调查）：① 那 +1 折到 Oracle 分是 +0.846；09-11~09-22 负 GEX 的 47 行里去掉它，"
     "7 行 Oracle 方向翻转、final_score 直接 Δ 中位约 0.26（n=47；v0.45.334 条引的评审值「中位 0.31」未复算，"
     "以本条为准）。② Bear 下限（窗口：`.swarm_results_*.json` 全史 2026-03-10~09-25 共 1761 行；09-24/25 的 "
     "60 行 `gamma_exposure` 全为 None，故与 03-10~09-22 的 1701 行同数）：Oracle `gamma_exposure < 0` 共 178 行，"
     "其中 157 行分支实际执行（Bear 看空信号里有「GEX 负值」）；下限**真正抬高** options_bear 的至多 84 行"
     "（178 行里记录值恰为 5.0 的行数），按记录的 P/C / IV Rank / skew 重放为 79 行（该重放对 157 行的"
     "记录值 0 差异；评审给的 81 未复现）——其中 60 行 GEX 是唯一的期权看空来源（去掉后 0）、19 行原为 4.0。"
     "删除的连带效应：被下限抬高、且 Oracle 方向看空的行 options_bear 由 5.0 变 **5.5**（其后的 5.5 下限判 "
     "`< 5.0`，原先被 5.0 挡住；按记录的 Oracle 方向只 1 行，但 ① 同版会改 Oracle 方向）；看空信号少一条 ⇒ "
     "Bear confidence（0.3+0.1·信号数，加板源数后封顶 1.0；不入档）的信号项在 157 行里都少 0.1，按记录重放至多 "
     "45 行实际下降、其余已封顶；5 行「GEX 负值」是唯一的看空信号 ⇒ 落入无信号分支（rule_bear_score 取该分支的"
     "固定值，缺省 3.0 / 2.0）。"
     "分数与方向的这些变化都在本条已声明的闭包内（`bear.options_bear` → `bear.score` → `agent.BearBeeContrarian.*`），"
     "世代账不受影响。"
     "⚠️ **更正 v0.45.334 条目**（不改写原文，照 v0.45.176 更正 v0.45.172 的先例）：那条写「本版只断开这一条，"
     "GEX 仍经两条通道进评分」（RegimeWeightAdjuster + Oracle `gex_signal`）——**不全**，实为**三条**：还有上述 "
     "BearBee `gex < 0` 下限。它在更正 v0.45.197 时列的「一直经三条通道」同样漏了这条（v0.45.334 之前实为四条；"
     "以上均指规则引擎模式，且 Bear 那条自 2026-03-06 起）。"
     "v0.45.349 之后规则引擎模式下只剩 RegimeWeightAdjuster 一条（LLM 模式见上）。"
     "**边界代价**：与 v0.45.334/340 同日 ⇒ `assess()` 的世代切点不变；2026-09-27 用本模块 `assess()` 对 "
     "`~/alpha-hive-data/pheromone.db` 只读实测当前世代 `n_all_samples=0`（predictions 最新业务日 09-25）"
     "⇒ **作废 0 条** final_score 样本。`signal_archive`（`COHORT_SIGNAL_SCOPE[\"v0.45.349\"]` 经 "
     "`_scope_closure`；同版补上 Bear 两个子分读同伴方向的依赖边——补边本身经前后对比不挪任何已有起点）："
     "用 `generation_boundaries` 前后对比（生产库副本只读）。挂到 09-28/v0.45.349 的信号数有两种计数口径，"
     "真正后移的 17 个在两种口径下相同："
     "**闭包口径**＝`_scope_closure(COHORT_SIGNAL_SCOPE[\"v0.45.349\"])` 的 23 个 + `composite.final_score`"
     "（ALWAYS_SLICED）= 24 个，其中 7 个本就被 v0.45.334/340 切在 09-28、只换标签；"
     "**归档口径**＝对 `signal_archive` 表里实有的 70 个信号名跑 `generation_boundaries` 得 26 个，其中 9 个只换标签"
     "——多出的 2 个是退役名 `guard.consistency` / `guard.top_signals_count`：不在抽取器里，按保守规则受**每一条**"
     "边界约束。17 个真正后移：Oracle 分 09-05→09-28（360 行）、"
     "Oracle 方向 09-11→09-28（270 行），其余 15 个（Scout / Rival 的分与方向、crowding.* 四个、ml.* 三个、"
     "`guard.adj_factor`、`guard.consistency_census`、`bear.insider_bear`、`bear.options_bear`）09-18→09-28"
     "（各 120 行），合计 **2430 行**不再进当前世代；其中已成熟（`load_panel` 口径）**150 条**"
     "（Oracle 分 09-08~09-11 共 120、方向 09-11 共 30；09-14 起的 predictions 尚无 checked_t7）。"
     "⚠️ **本条日期是前提**：须在 2026-09-28 **首次**编排器运行之前推到 `origin/main`，**且**生产 checkout "
     "已快进到新代码（开机补跑闸最早 13:30 PT 就可能起跑，早于 14:00 的定时扫描）；否则 09-28 的样本是旧口径 ⇒ "
     "照表头**追加**更正条目（新标签 + `_CORRECTS`，不改写本条）。判别印记：OracleBee "
     "`details.gex_signal_in_score is False`（成功与 error 兜底两条路径都写；推送前生产归档 902/902 份均无此键），"
     "登记在 `_BOUNDARY_MARKERS`；同日三条边界由 `boundary_evidence_status` 一并核对（同版改为按最差判定填顶层字段，"
     "逐条结果在 `per_version`）。"
     "**前瞻检验**：维度 IC 协议——本条早于 FORWARD_START 2026-10-12 ⇒ H1/H2 均不截断"
     "（`dim_ic_forward_test.truncation_point` 内存实测为 None）；H2 读 `agent.OracleBeeEcho.score`，"
     "若更正把日期顺延到 10-12 或之后则 H2 截断（H1 的信号不在本条闭包里）。共振加成前瞻检验（窗口自 09-15）"
     "——replay 从记录的 agent_details 起算（Oracle / Bear 的分与方向都是记录值），无需修订 replay；"
     "但检验期中途评分链变了（09-28 起记录里的 Oracle / Bear 不含 GEX 项），周序列不是严格同分布，"
     "同 v0.45.334 修订 1 的已知代价；该检验输出的 `cohort_boundaries_during_test` 会列出本条。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 同日登记（odds_score 是 ML 特征；该表要求日期唯一，"
     "09-28 那条按 v0.45.146+147 先例改为合并标签 `v0.45.334+v0.45.340+v0.45.349`，顺带补登当时漏登的 v0.45.340）。"),
    ("2026-09-28", "v0.45.357",
     "日报 VIX 改当日收盘 + 陈旧 VIX 不计 Guard 宏观票（用户 2026-09-28 决定，同版落地）。"
     "① `fred_macro` 的 VIX 改走 `cboe_vix.get_vix_observation`：收盘后先取 CBOE 延迟报价 "
     "`delayed_quotes/quotes/_VIX.json`，**只在**钟已过 VIX 停算（交易所收盘 +15min）且报价 `last_trade_time` "
     "落在 [收盘, 收盘+30min]、日期是当天时采用，否则退回 `VIX_History.csv` 最后一行；采用过的报价次日拿 CSV 官方收盘"
     "自动核对（不符 ⇒ WARNING + 14 天内停用报价），同场还拿报价 `prev_day_close` 比 CSV 上一场收盘。"
     "② GuardBee `_calc_macro_adjustment`：`vix_stale is True`（观测日早于扫描日的前一交易日）时 VIX 不投票，同兜底常量。"
     "**依据（2026-09-28 实测，只读）**：CSV 当日行约 20:30 ET 才追加（09-25 那行 `Last-Modified` 20:30:54 ET），"
     "扫描 17:00 ET ⇒ 19 份 `vix_source=cboe` 日报里 12 份落后一场、09-24/25 两份落后两三场"
     "（下载失败读过期缓存，日志只有 INFO）、5 份当日（深夜补跑 / 次日补跑 3+1，另 09-02 一份原因待验证——日志已轮转）；"
     "v0.43.24 之前走 yfinance 时可匹配的 65/65 份都是当日 ⇒ **滞后是 v0.43.24 改 CBOE 优先时引入的**。"
     "`vix_change_pct` 来自 yfinance 腿、是当日变动，与 `vix` 错位一天（同版改为同一对观测，只进展示用的逆风文案，不进分）。"
     "**幅度**：按归档的 `macro_regime_votes` 重放（逐行先复现记录的 regime、全部一致），把 VIX 票换成当日收盘："
     "293 行 Guard 里 38 行宏观政体会不同（5/21 天：09-01 10/24 risk_on→neutral、09-03 3/12 risk_off→neutral、"
     "09-18 9/12 neutral→risk_on、09-23 4/12 与 09-24 12/12 risk_on→neutral）。②单独重放（09-24/25 两天断网、"
     "新代码下报价与 CSV 都拿不到 ⇒ 陈旧 ⇒ 不投票）：09-24 12/12、09-25 12/12 risk_on→neutral"
     "（票面只剩这一张，如 AMC 09-25 `{'risk_on': 1}`）。"
     "政体经 `RegimeWeightAdjuster` 改 catalyst / sentiment 权重、`macro_adj` 直接加进 Guard 分（risk_adj 维，config 权重 0）。"
     "**边界代价**：与 v0.45.334/340/349 同日 ⇒ `assess()` 切点不变；2026-09-28 用本模块 `assess()` 对生产 "
     "`pheromone.db` 副本只读实测 `n_all_samples=0` ⇒ **作废 0 条** final_score 样本。`signal_archive`"
     "（`COHORT_SIGNAL_SCOPE[\"v0.45.357\"]` = `guard.macro_adj` + `agent.GuardBeeSentinel.*`）：`generation_boundaries` "
     "对归档实有 70 个信号名前后对比，挂到本条的 10 个里 9 个本就切在 09-28（Guard / Bear 分与方向、bear.score、"
     "composite.*、两个退役名）只换标签；**唯一后移的是 `guard.macro_adj`**（SIGNAL_LEAVES，此前只受 v0.43.24 约束）"
     "08-15→09-28，661 行（08-16~09-25）不再进当前世代，其中已成熟（`load_panel` t7 口径）420 条（08-24~09-11，14 个日期）。"
     "⚠️ **本条日期是前提**（同 v0.45.349）：须在 2026-09-28 首次编排器运行之前推到 `origin/main` 且生产 checkout 已快进；"
     "否则追加更正条目（新标签 + `_CORRECTS`）。判别印记：Guard 宏观细节（归档键名 `vix_term_structure`）带 `vix_feed` 键"
     "（推送前生产归档 959/959 份均无），登记在 `_BOUNDARY_MARKERS`。"
     "⚠️ 报价路径本身待首跑验证：若 09-28 日报 `macro_context.vix_feed_note` 是 `quote_vintage_mismatch`（VIX 报价的 "
     "`last_trade_time` 不落在收盘窗口），报价会一直被拒、VIX 仍是 CSV 上一场收盘 —— 那时本条①等于未生效，②照常生效，"
     "边界仍成立（Guard 票的口径已由②改变）。"
     "**前瞻检验**：维度 IC 协议 H1（buzz_v1）/ H2（Oracle 分）都不在本条闭包里，且早于 FORWARD_START 2026-10-12 ⇒ 不截断。"
     "共振加成前瞻检验从记录的 agent_details 起算（Guard 的政体是记录值），无需修订 replay。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 同日登记（risk_adj_score / volatility / final_score 是 ML 特征），"
     "09-28 那条合并标签扩为 `v0.45.334+v0.45.340+v0.45.349+v0.45.357`。"),
    ("2026-09-28", "v0.45.366",
     "补跑（`--date D`，云端快照模式）的 GuardBee 宏观票对齐到目标日（用户 2026-09-28 决定：修法 (a)、VIX 计票、"
     "同形泄漏同版修）。**只改补跑路径，实时扫描逐票不变。** "
     "① `fred_macro` 补跑 VIX 改取 CBOE `VIX_History.csv` 里 **D 那一行**（`cboe_vix.get_vix_observation_asof`，"
     "绝不取最后一行），标 `vix_source=cboe` / `vix_feed=history_csv_asof`、`vix_stale=False` ⇒ Guard 照实时口径计票；"
     "CSV 缺 D 行（强制重下一次仍缺）才退回快照 `vix_spot`、标 `cloud_snapshot_cboe`（不计票，同旧）。"
     "旧口径：补跑一律用快照值且 **不计票**（`cloud_snapshot_cboe` 不在 Guard 的 `(\"cboe\",\"yfinance\")` 白名单里）。"
     "② Guard 的 VIX 期限结构（backwardation ⇒ risk_off +2）补跑改读快照 `market.json` 的 `cboe.vix_term.term_structure`"
     "（旧：实时 `get_vix_term_structure()` = 运行当天的曲线）；快照缺该段 ⇒ 不投票、不回落实时。"
     "③ FOMC 临近（≤3 天 ⇒ risk_off +1）补跑按 D 数（旧：按运行当天）。"
     "④ 板块轮动（`fred_macro._fetch_sector_rotation`）补跑按 `_asof_history` 对齐 D、末根须为 D、不读写单 ETF 缓存"
     "（旧：`period=\"5d\"` 恒取最近 5 天）。"
     "另：`steep_contango` 分支删除（上游从不产出该值，死分支，不改分）；快照模式绝不回落实时 VIX"
     "（旧：`load_market` 剔除兜底段或 market.json 缺失时，运行当天的 VIX 被贴到 D 上、标 `cboe`、`vix_stale=False` ⇒ "
     "会计票——离线复现，历史 0 次触发）；部分降级路径的 VIX 标签不再写死 `cboe`（同，0 次触发）。"
     "**依据（2026-09-28 只读实测，真值 = 新拉的 CSV，交易日按 `is_trading_day` 数）**：`cloud_snapshot_cboe` 日报 3 份"
     "（08-27/28/31）全部落后一场；`market.json` 08-26~09-11 12 份全部落后一场（09-08 那份 = CSV 的 09-07 劳动节行 15.30），"
     "09-14~09-25 9 份为当日（同刻 SKEW CSV 仍是上一场 ⇒ 不是 CSV 来的，疑 yfinance，待验证；快照不记观测日，事前无从分辨）。"
     "`default_fallback` 的 15.0 从未进过快照（21/21 份 `vx_futures`）。"
     "**幅度**：按归档 `macro_regime_votes` 重放三天补跑（先复现记录的 regime，58/58 一致；其中 08-31 有 4 行是当天实时"
     "残留、已带 VIX 票，不计），给 54 行补跑 Guard 加一张 D 官方收盘的 VIX 票（14.51 / 14.43 / 14.92，均 <15 ⇒ risk_on）："
     "**14/54 行 neutral→risk_on**（08-27 10/30、08-28 1/12、08-31 3/12）。②③④未单独重放（归档里 Guard 的期限结构"
     "是运行当天值，D 当天的票面无记录可对）。政体经 `RegimeWeightAdjuster` 改 catalyst / sentiment 权重、"
     "`macro_adj` 直接加进 Guard 分。"
     "**边界代价**：与 v0.45.334/340/349/357 同日 ⇒ `assess()` 切点不变；生产 `pheromone.db` 备份副本只读实测 "
     "`n_all_samples=0`（predictions 最新 09-25）⇒ **作废 0 条**。补跑行按目标日 D 落盘：D < 09-28 的补跑本就在旧世代外，"
     "D ≥ 09-28 的补跑只可能在本版部署之后发生 ⇒ 09-28 这个日期对补跑样本恰好切得开。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.366\"]` = `guard.macro_adj` + `agent.GuardBeeSentinel.*`"
     "（与 v0.45.357 同集合、同日；`generation_boundaries` 对归档实有 70 个信号名前后对比：**0 个后移**，"
     "10 个只换标签——Guard / Bear 分与方向、bear.score、composite.*、两个退役名）。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.366\"]`：Guard 宏观细节（归档键名 `vix_term_structure`）带 `macro_as_of_mode` 键 ——"
     "**实时与补跑两种口径都写**：本条只改补跑，若印记只出现在补跑行，每一份实时归档都会被判「边界之后无印记」⇒ "
     "恒报 boundary_too_early，而补跑行按 D 落盘还会在 D < 边界时报 boundary_too_late；两头都是误报。"
     "所以印记证明的是「新代码自边界日起在生产跑」——对只改补跑的本条，这是充分条件。"
     "⚠️ **日期前提**（同 v0.45.349/357）：须在 2026-09-28 14:00 PT 扫描前推到 `origin/main` 且生产 checkout 已快进；"
     "否则 09-28 实时归档无印记 ⇒ boundary_too_early —— 那时**不要**顺延日期（实时样本本就未变，顺延只会白切 09-28），"
     "改为追加更正条目说明并撤掉本条印记。"
     "**前瞻检验**：维度 IC 协议 H1 / H2 均不在本条闭包里、早于 FORWARD_START 2026-10-12 ⇒ 不截断；"
     "共振加成前瞻检验从记录的 agent_details 起算（Guard 政体是记录值），无需修订 replay。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 09-28 合并标签再扩一段（risk_adj_score / volatility / "
     "final_score 是 ML 特征；只在补跑行变）。"),
    ("2026-09-28", "v0.45.369",
     "OracleBee 期权数据「可用」改按 OptionsAgent 自己的 `data_quality` 判（用户 2026-09-28 决定另登边界，"
     "09-29 决定「09-28 期权链完整、数据就用」⇒ 并入 09-28 这一代）。旧判据是 `bool(result)`：真实链取不到时 "
     "OptionsAgent 走「样本链早退」，返回**非空** dict（`data_quality: \"unavailable\"`、`options_score` 5.0、指标全 None）"
     "⇒ Oracle 把固定的 5.0 分标成 `data_quality.options=\"real\"`、置信度照加 0.3（规则模式 0.4→0.7）。"
     "新：该情形标 `\"unavailable\"`（与 \"fallback\" 同在 Queen 的 `PROXY_SOURCES`，权 0.7；\"real\" 权 1.0）、"
     "置信度不加那 0.3。Oracle 分与方向**不变**；变的是 Queen 层 `data_real_pct`（→ `quality_factor`）与 Oracle 的"
     "投票权重（方向计票按 confidence 加权）。`\"degraded\"`（链在、IV 缺）新旧都算取到，本版不动。"
     "**依据（2026-09-28 只读实测，生产 `.swarm_results_*.json`）**：03-10~09-25 共 112 个扫描日里 26 天有这种行、"
     "被标 real 的比例 100%；扩到 30 只之后只有 09-24、09-25（各 30/30）。**幅度（重放，现行代码 + 记录输入，外部依赖钉成记录值；对照先复现存档：09-24/25 60/60 行 final_score / 方向 / data_real_pct / quality_factor 逐位一致，另一代理独立复核一致）**：final_score 58/60 行变（09-24 |Δ| 中位 0.10、最大 0.25；09-25 中位 0.075、最大 0.19；有符号均值 +0.02），**方向 0 翻转**，data_real_pct 每行 −1.2pp（25 个 DQ 通道里一项 1.0→0.7，约 89→88，仍高于 80 ⇒ quality_factor 不变）；变动来自 odds 维（Oracle 恒 5.0）的有效权重 `max(0.3, conf^1.5)` 从 0.586 落到地板 0.3、中性票权 −0.15。更早 24 天（03-31~07-02，59 行）对照复现不了（v0.45.212 起 Guard/Bear 退出计票等现行代码改动），**不给数**。"
     "**为什么日期写 09-28 而新代码 09-29 才上线**：本版改动只在「Oracle details 的 data_quality 是 unavailable」"
     "那一种输入上改变输出；09-28 扫描 30/30 只取到了链（同日只读核对）⇒ 09-28 的记录在新旧代码下**评分与标签逐项相同**（新代码只多写一个印记键），"
     "并进 09-28 不混算任何口径 ⇒ **作废 0 条** final_score 样本（另登 09-29 会作废 09-28 的 30 条）。"
     "这个论证由数据核对、不靠推理：新增 `_BOUNDARY_EQUIVALENCE`（只对登记了的边界生效）——印记首见之前的旧代码记录"
     "逐只标的读 `.swarm_results_<日期>.json` 核等价，**不等价**（旧代码又碰上断链）照报 boundary_too_early；"
     "读不出的文件记为不等价（举证责任在放宽一侧）。印记 `_BOUNDARY_MARKERS[\"v0.45.369\"]`："
     "Oracle details 带字面量 `options_dq_from_agent: True`（成功 / 异常兜底 / 无效 ticker / 日报合成回退都写）。"
     "预期判定：新代码首跑之前 `no_evidence_yet`（09-28 等价、无印记）；首跑后 `matches`（其前 1 个扫描日为等价旧记录）。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.369\"]` = `()`：Oracle 分与方向不变、没有归档信号读 confidence 或"
     "data_quality（同 v0.45.314 / 315，只动 Queen 层）⇒ 只有 `composite.final_score`（ALWAYS_SLICED）。"
     "**前瞻检验**：维度 IC 协议 H2（加权合成）会随 final_score 变，但本条早于 FORWARD_START 2026-10-12 ⇒ 不截断；"
     "H1（buzz_v1）不在闭包里。共振加成前瞻检验从记录的 agent_details 起算，无需修订 replay。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 09-28 合并标签再扩一段（`final_score` 是 ML 特征，只在断链行变）。"
     "LLM 模式本版未动：`llm_service.interpret_options_flow` 仍在 `result` 非空时调用（样本链结果也会送进去），"
     "那是 LLM 模式的另一件事。"),
    ("2026-09-28", "v0.45.383",
     "日线完整性校验（用户 2026-09-29 决定：阶段 1 直接做、缺口降级为「置空」、边界照 v0.45.369 先例登记 09-28 不作废样本）。"
     "`options_analyzer.fetch_historical_hv` 对 yfinance 的 1y 日线校验交易日连续性（`bars_integrity.find_gaps`，交易日历复用 "
     "`is_trading_day` + 一张临时休市表）：缺口落在**最后 21 根内** ⇒ 重取一次，仍缺 ⇒ 该标的 `iv_rank` / `iv_percentile` 置 None"
     "（`iv_rank_source` 仍是 `hv_proxy`——`signal_archive` 把非 hv_proxy 一律当真实 IV，不能新增取值），结果带 `hv_gap`（缺的日期）；"
     "Oracle 期权分的 `iv_signal` 走既有的「None ⇒ 中性 2.0」分支。缺口序列不写缓存（缓存键 v4→v5）。"
     "**起因**：2026-09-23 yfinance 的 1y 日线缺了 09-22 一根，当天 8/22 只标的 iv_rank 静默错位（DE 存 43.26、正确 33.45；"
     "BRK-B 的 rv_30d 14.52、正确 12.55）——旧代码返回的 HV 列表不带日期，少一根让 20 日窗口后移一天，没有任何告警。"
     "**改变输出的输入**：只有「最后 21 根内缺交易日」的标的；其余逐位不变（真实 yfinance 数据上 BRK-B/XOM/NVDA 与旧公式逐位相等）。"
     "`iv_signal` 是阶梯函数（<20 → 1.0，<40 → 2.0，40–70 → 3.0，≤85 → 2.0，其余 1.0），置空变 2.0 的幅度取决于原来落哪一档。"
     "**为什么日期写 09-28 而新代码 09-29 才上线**：09-28 那天新旧代码输出逐项相同的前提是 30 只标的当天都没有缺口。旧代码不记日期，"
     "归档里没有字段能直接说「当时缺没缺」，所以是**用外部数据重放**证明的（`experiments/hv_gap_equivalence_audit.py`，"
     "证据冻结在 `experiments/hv_gap_equivalence_20260928.json`）：拿 09-28 归档的 (iv_rank, iv_percentile)，看完整序列能否精确复现"
     "（容差 0.011），并看「删掉最后 21 根里任一根」能否同样复现。**29/30 只唯一证明为完整序列**；"
     "**VKTX 一只只能按天推断**——它的 HV 是全年最高（rank=100 / percentile=99.57），删哪根输出都不变，单看这只分辨不出；"
     "同日 29 只被唯一证明无缺口、0 只不一致，缺口按天发生（09-23 一天 8/22 只），故判其无缺口。"
     "⚠️ 这一只是**概率推断，不是直接证明**，证据文件里单独标 `day_level_inference`，此处如实记。"
     "⇒ **作废 0 条** final_score 样本（另登 09-29 会作废 09-28 的 30 条）。判定机制：`_BOUNDARY_EQUIVALENCE[\"v0.45.383\"]` 读该证据文件，"
     "**逐（日期，标的）**判；证据里没有 ⇒ 不等价（举证责任在放宽一侧），`_equivalence_scan` 为此把日期与标的传给判据。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.383\"]`：Oracle details 带字面量 `hv_gap_checked: True`（成功 / 异常兜底 / 无效 ticker / 日报合成回退都写）。"
     "预期判定：新代码首跑之前 `no_evidence_yet`（09-28 等价、无印记）；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.383\"]` = `agent.OracleBeeEcho.*` + `bear.options_bear`（同 v0.45.349：Oracle 分与方向、"
     "Bear 读同伴方向）；`composite.final_score` 是 ALWAYS_SLICED。前瞻检验：维度 IC 协议 H2 会随 final_score 变，但本条早于 "
     "FORWARD_START 2026-10-12 ⇒ 不截断（同 v0.45.369）。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 09-28 合并标签再扩一段"
     "（`odds_score` / `agent_agreement` / `final_score` 是 ML 特征，只在缺口日变）。"
     "**关于 2026-09-23 的说明（更正，同日、部署前）**：本条最初写「另行重放 09-23 那 8 只当天分数、改已落库的 predictions 行」，前提是错的——"
     "09-23 整轮扫描失败（status=failed，无扫描产出），`predictions` 无该日行、无 `.swarm_results`，8 只标的当天**没有落库的分数**；"
     "只留下 12 只 ML 归档，8 只里仅 BILI（iv_rank 存 44.94、正确 45.58，未跨任何档位）与 CVX（当天期权链 TLS 失败走样本早退，归档里 iv_rank 本就是 None）在其中。"
     "错的 iv_rank 没有进入任何落库的评分，故无需重放；详见 CHANGELOG v0.45.383「更正」。"),
    ("2026-09-28", "v0.45.423",
     "twelve_data 当日那根改按交易所收盘判（用户 2026-10-08 决定：从根因修、登边界 + 逐标的等价举证、照 v0.45.369 / 383 先例"
     "登记 09-28 不作废样本；10-08 扫描前上线）。`twelve_data._drop_forming_bar` 规则 ① 此前只比日期——收盘后同一个美东日里"
     "已经收完的当日那根照丢，生产扫描（17:10 ET 起）所有「截至今天」的 Twelve Data 窗口止于前一交易日。现在收盘 + 30 分钟后照收。"
     "**正常日一个分都不变**：rv_30d / iv_rv_* 天天换量但不进分（展示 + VRP / 财报跨式账本）；进分的只有两条 Twelve Data **兜底**路径——"
     "① yfinance 日线抛错时 `data_pipeline._fill_volume_from_twelvedata` 补 volume_ratio（Buzz volume_signal、拥挤度代理、Bear "
     "momentum_bear；Rival 的 crowding 特征）；② `options_analyzer._fill_gaps_from_second_source`（下一根恰是当日那根的缺口从补不上"
     "变成补得上 ⇒ iv_rank）。两条在兜底那几天都是从「比 yfinance 主路径少一根」对齐成一样，口径不变。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.423\"]`（`_equiv_td_session_bar`）：BuzzBee `details.volatility_20d` 是有限数"
     "（四处赋值都在 yfinance `hist` 同一块、与 volume_ratio 同源 ⇒ 没走成交量回落）且 Oracle `hv_gap` ⊆ `hv_gap_filled`"
     "（383 首跑前的记录读 383 冻结证据）。2026-10-08 生产实测：09-28~10-07 共 8 天 × 30 只 = 240 对**全部等价** ⇒ **作废 0 条**。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.423\"]`：Oracle details 字面量 `td_session_aware: True`（成功 / 异常兜底 / 无效 ticker / "
     "日报合成回退都写）。预期判定：新代码首跑（10-08）之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.423\"]` = `agent.BuzzBeeWhisper.*` + `crowding.score` + `bear.score` + "
     "`agent.OracleBeeEcho.*` + `bear.options_bear`（原始观测 volume_ratio / volume_signal / google_trends / iv_rank 不点名，"
     "同 383，理由见该条注释）；"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 09-28 合并标签再扩一段。前瞻检验：本条登记日早于维度 IC 协议 FORWARD_START "
     "2026-10-12、上线日（10-08）也早于它 ⇒ 不截断。"),
    ("2026-09-28", "v0.45.438",
     "更正 v0.45.423 条目（⚠️ 边界日期不动、作废仍 0 条；原条目不改写）。v0.45.423 的前提「收盘后的当日那根已经收完、被误丢」"
     "**不成立**：2026-10-08 16:38 ET（收盘 38 分钟后）实测 Twelve Data 当日那根是临时值——SPY close 773.86、成交量只有窗口中位数的 "
     "3.4%（官方 773.93 / 3,710 万，CBOE last_trade 校验与 yfinance 一致；AAPL、JNJ 同形）；17:15 ET 生产扫描取数时成交量已涨过 30%"
     "（量闸只拦下 VKTX / RKLB / ENPH 三只），收盘价仍不是官方值。v0.45.438 把规则 ① 恢复为按美东日期丢（与 v0.45.423 之前相同），"
     "所以原条目里「现在收盘 + 30 分钟后照收」「两条兜底路径从少一根对齐成一样」**都不再成立**：两条兜底路径回到 v0.45.423 之前的口径。"
     "生产上跑过 v0.45.423 规则的只有 2026-10-08 一轮扫描；该日 30 只用 `_equiv_td_session_bar` 逐只核：**全部等价**"
     "（Buzz `volatility_20d` 全为有限数 = 成交量全来自 yfinance；Oracle `hv_gap_filled` 全空 = 没有缺口用第二源补；"
     "`close_correction` 当日未走 Twelve Data 兜底）⇒ 进评分的量与「按日期丢」逐字相同，本代样本无需切分。"
     "边界与印记沿用（`_CORRECTS[\"v0.45.438\"] = \"v0.45.423\"`）：印记 `td_session_aware: True` 的字面量名是历史名，"
     "现在只表示「v0.45.423 及之后这一代代码」，**不**表示 Twelve Data 按收盘判。`signal_archive.COHORT_SIGNAL_SCOPE` 照抄 423 的范围。"
     "不进评分的账本另记（CHANGELOG v0.45.438）：VRP 10-08 结算的 27 行（基准日 09-09、窗口止于 10-08）用的是临时收盘。"),
    ("2026-10-09", "v0.45.441",
     "Scout 拥挤度去掉 `consensus_strength`（看多同伴数）这一项（用户 2026-10-09 决定：从根因去掉、不推迟读板；10-09 14:00 PT 扫描前上线）。"
     "根因：Scout 与同伴蜂 Phase-1 **并行**，读板那一刻同伴多半还没发布——2026-10-08 实测 Oracle / Chronos 读到 0/30，Buzz 23/30，"
     "CodeExecutor 30/30 但只是 `code_executor_agent.py:75` 那条 5.0/中性占位（最终看多 16 只、读板时看多只有 3 只）⇒ 该项 27/30 恒为 0；"
     "09-28~10-08 共 270 行：0.0 占 235、16.7 占 31、33.3 占 4。完整普查（等四只同伴都发完再数）10-08 的看多同伴数分布是 0/1/2/3 个 = 4/13/12/1 只。"
     "v0.45.279 / 304 修的是淘汰偏差与身份过滤，没碰这个时机问题。现在：缺失分量由 `calculate_crowding_score` 在其余四项间重归一化"
     "（权重 0.7059）；`data_quality` 不再带 `bullish_agents` 键（没有被测量，不是降级）；Scout 的 `details.consensus_census` 删除，"
     "换成世代印记 `consensus_in_score: False`。完整普查仍在 GuardBee（自己数）与 RivalBee（Phase-1.4，读 Phase-1 之后的板）。"
     "**非等价**：crowding_score 对每一行都变（270 行平均 +5.67、最大 +18.92）；Scout 分平均 −0.34（最大 1.14）；confidence −0.02"
     "（`real` 标签少一个）。重放（`.swarm_results` 09-28~10-08 共 270 行 / ml 报告 111 份，B0 自证 111/111）：规则层 Scout 方向翻 17/270"
     "（neutral→bearish 14、bullish→neutral 3）；Queen 重放最终方向翻 3/111、final_score 变 2 行（最大 0.94）。"
     "判别：`_BOUNDARY_MARKERS[\"v0.45.441\"]` = Scout details 字面量 `consensus_in_score: False`（成功 / 无效 ticker / 异常兜底都经 `analyze` 外壳写，"
     "日报合成回退另写）。无等价判据（每行都变）⇒ 09-28~10-08 的样本在本条口径下全部归旧世代。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.441\"]` = `crowding.comp.consensus_strength` + `agent.ScoutBeeNova.*`（经 SIGNAL_UPSTREAM 闭包带出 "
     "crowding.* / ml.* / Rival / Guard / bear.*——Rival / Guard 自己数的拥挤度没变，是依赖边按「同一个 CrowdingDetector 公式」代表换代，宁多切不少切）；"
     "`composite.final_score` 是 ALWAYS_SLICED。前瞻检验：维度 IC 协议 FORWARD_START 2026-10-12——本条上线日 10-09 早于它 ⇒ H1 / H2 均不截断；"
     "共振加成前瞻检验：重放读记录自己的 Scout 输出、自证不受影响，检验期内边界条数 +1（附带项）。"),
    ("2026-10-09", "v0.45.445",
     "新闻主源 Alpha Vantage → Massive（原 Polygon.io；用户 2026-10-08 决定「替换掉一直失败的 AV」）。"
     "BuzzBee news 通道 = `sentiment_score × 10`，`sentiment_score = 1 + 9 × 看多文章占比`；本版只换**逐文章标签从哪来**："
     "AV 是逐文章模型分 ±0.15、Massive 是 `insights` 逐票 positive/negative/neutral，降级仍去 Yahoo（关键词打标）。"
     "**为什么必须登记**：换分类器 = 换 news_signal 量纲 ⇒ sentiment 维（权重 0.325）⇒ final_score。"
     "**起因**：AV 免费 25 次/天 < 30 只，固定 5 只（TMUS/ENPH/NFLX/NEE/SNOW）每天走 Yahoo；10-05 重跑之后连续三轮服务端全拒"
     "（10-06、10-07：0/30 走 AV），news 通道整片换成 Yahoo 量纲——那是**未登记的数据降级**，不是代码边界。"
     "**校准**（2026-10-08 08:00 PDT，30 只同一时刻，只读）：Massive 29/30 可用（NFLX 一次 SSLError）；"
     "Massive 同票对 09-28~10-02 的 AV 均值 平均 +1.5 / 中位 −1.0（13 低 12 高），Yahoo 同票 −27.1（23/24 更低），"
     "同时刻 Massive − Yahoo +28.8（25/28 更高）⇒ Massive 的水平与 AV 相当、Yahoo 系统性偏低。"
     "⚠️ 横截面排序没有证据（今天的快照对两周前的均值，秩相关 −0.41，n=25，新闻本身会变），不据此说「两源等价」。"
     "**边界代价**：与 v0.45.441 同日（2026-10-09）⇒ `assess()` 切点不变——世代起点只取最新一组边界的日期，同日两条登记切点相同；"
     "10-09 之前的样本在 441 登记时已全部归旧世代，本条**边际作废 0 条**（2026-10-09 清晨（PT）对生产库备份副本只读实测最新一组 "
     "441 + 445：`n_all_samples=0`、`n_ripe_samples=0`，生产库 predictions 最新 10-08，此刻无 10-09 行）。"
     "若单独在 10-08 登记，当时同法实测当前世代（09-28 / v0.45.383 起）`n_all_samples=240`、`n_ripe_samples=30`、已攒 1 个不重叠周，"
     "即会作废 240 条（其中 30 条已到期）——这个代价被 441 的同日切换吸收了，不是本条凭空免掉的。不等价、不登 `_BOUNDARY_EQUIVALENCE`："
     "旧代码记录没有 Massive 标签可重放。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.445\"]`：Buzz details 带 `news_primary == \"massive\"`（新代码每次都写，主源失败降级时也写）。"
     "预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.445\"]` = `buzz.comp.news_signal` + `agent.BuzzBeeWhisper.*`（协议 §6 按层声明：改通道"
     "必连带点名分）；`composite.final_score` 是 ALWAYS_SLICED。"
     "前瞻检验：维度 IC 协议 H1（buzz_v1，通道是输入层）与 H2 都会随之变，但本条早于 FORWARD_START 2026-10-12 ⇒ 不截断；"
     "窗口开始后再换主源 = 终止 H1。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 同日登一代（`final_score` 是 ML 特征）。"
     "⚠️ 10-05 重跑 / 10-06 / 10-07 三轮的 news 是 Yahoo 量纲（数据降级，不在任何代码边界内），已在本世代之前，不另隔离。"),    ("2026-10-19", "v0.45.537",
     "关掉 QueenDistiller 的 ML 反馈两个消费者（用户 2026-10-19 选方案 A）：① 用每日重训 HGB 的特征重要性乘蜂后**基准维度权重**再归一化；"
     "② 用同一组乘数缩放每只蜂的**方向票重**。两处都没有 OOS 闸（Rival 那一项有 `_ml_oos_trust_factor`）。"
     "乘数照算、落盘 `ml_weight_adjustments_shadow`；`ml_feedback_enabled` 恒 False、`ml_weight_adjustments` 恒 {}（如实记录没施加）。"
     "**依据**（09-10 → 10-16，25 个扫描日 × 30 只，只读 `.swarm_results_*.json` + `ml_model_history/manifest.jsonl`）："
     "场内模型 OOS 均值 51.5%、8 天 < 50%（测试集约 124 条、SE≈4.5pp）；基准权重 14/25 天偏离 config，最大 09-18 sentiment 0.549"
     "（config 0.325，当天 OOS 46.3%）；signal 乘数 24/25 天高于下限、常 1.5–2.0 ⇒ 分数权重已归零的 Scout 一票顶 Chronos/Oracle 四票。"
     "重要性是训练集上的 permutation importance，按维度取均值 ⇒ odds 25/25 天压在 0.5 下限（结构上只抬得动 sentiment / signal）。"
     "**口径变化**（离线重放 750 行，`resonance_boost_forward_test` 的 rebase / replay）：加权分 750/750 复现；去掉 ML 后基础分"
     "|Δ| 日均最大 0.46（09-18，单只最大 0.86）、当日排名 Spearman 最低 0.84；方向改变约 71/750（9.5%，重放复现率 92% ⇒ 近似值）；"
     "最终分 |Δ| 均值 0.086、最大 1.0 ⇒ `rule_direction` 与 `final_score` 口径都变。"
     "**边界代价**：本世代（2026-10-09 / v0.45.441+445 起）至今 180 条 predictions（10-09、10-12~16 各 30）、已到期 0 条，全部归旧世代"
     "（2026-10-19 清晨对生产库 `read_only_connect` 只读实测）。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.537\"]`：蒸馏结果带 `ml_weight_adjustments_shadow` 键。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.537\"]` = `()`：蜂后层改动，不改任何归档蜂信号（先例 v0.45.176 / 212 / 228 / 334）；"
     "`composite.final_score` 是 ALWAYS_SLICED。前瞻检验：维度 IC 协议 H1 不动；H2 的对象是蜂后调整**之前**的 Σ冻结权重×维度分、"
     "截断信号只有三只蜂的 score 与 `EVALUATION_WEIGHTS` 字面量（本版没动）⇒ **不截断**。共振加成前瞻检验：重放按记录的"
     "`ml_feedback_enabled` / `ml_weight_adjustments` 复现投票 ⇒ 新旧记录都能复现、自证不受影响（`config.ML_FEEDBACK_CONFIG` 的 enable_* "
     "**刻意保持 True**，翻了旧记录就复现不出），检验期内边界条数 +1（附带项）。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 同日登一代（`final_score` 是 ML 特征）。"),
    ("2026-10-19", "v0.45.538",
     "RivalBee 的 ML 不再进分（用户 2026-10-19 选「根因修复」）：① `QueenDistiller._compute_weighted_score` 拿掉 "
     "`ml_adjustment = (rival_score − 5)·0.1·conf·OOS 信任系数`，`_ml_oos_trust_factor` 与 config 的 `oos_trust_*` 一起删；"
     "② `ml_predictor_extended`（`HistoricalDataBuilder` 30 条 2023 年硬编码样本 + 每只标的重训一次 HGB、写生产 `ml_model.json`）整体退役，"
     "Rival 改为直接调 `ml_predictor.expected_returns`（动量 × 催化剂档）——方向、expected_3d/7d/30d、confidence（0.8/0.3）逐位不变，"
     "分数从 `prob·10 + 0.5·tech` 变成 `5.0 + 0.5·tech`（原概率被小样本校准压在 0.54–0.58，相当于平移约 −0.4~−0.8）；"
     "Rival 不再发布 `probability` / `ml_probability`，Bear 读它的 `< 0.45` 分支（03-27 后从未触发）随之删。"
     "**依据**：概率出自合成样本训的模型，而信任闸读的是 `ml_model_cache.json` 真模型的 OOS ⇒ 闸门放行与否和被放行的东西无关；"
     "生产记录里 `ml_adjustment` 恒 ≥0（只向上抬分），逐日随真模型 OOS 在 1 / 0.5 / 0 之间跳。"
     "**口径变化**（离线重放：`resonance_boost_forward_test.replay`，B0 = 记录的 base，CF = base − ml_adjustment；"
     "09-15 起 `.swarm_results_*.json` 全部 30 只 630 行、自证 613）：Δfinal 均值 −0.034、最小 −0.110、从不为正；"
     "|Δ|>0.05 共 180 行；跨 6.0 决策线 7 行、7.5 线 1 行；按方向判的纸面入场变 3 笔（09-16 TMO 多头失去资格、09-22 DELL / 10-02 BRK-B "
     "空头获得资格）；当日 Spearman(B0, CF) 最小 0.9983；21 天里 10 天当日排序有变。10-12 起 120 行：均值 −0.009、0 行跨线。"
     "未计入的二阶项：Guard 无共振时 `avg_score` 含 Rival 分，Guard<4 才扣分（斜率 0.2/分），估计 ≤ 0.02。"
     "**边界代价**：本世代（2026-10-09 / v0.45.441+445 起）至今 180 条 predictions（10-09、10-12~16 各 30）、已到期 0 条，全部归旧世代"
     "（2026-10-19 清晨对生产库 `read_only_connect` 只读实测）；与 v0.45.537 同日且那条先落地（7d234c6d）⇒ 本条边际作废 0 条（同 441 + 445 的同日先例）。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.538\"]`：蒸馏结果有 `final_score` 却**没有** `ml_adjustment` 键（此前每份完整蒸馏结果都有），且是实时行。"
     "预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。⚠️ 若推送赶不上 10-19 的扫描，本条日期须改成首个跑新代码的扫描日。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.538\"]` = `agent.RivalBeeVanguard.score`（闭包带出 Guard / Bear / swarm_agreement）；"
     "**刻意不点名 `ml.*`**：`ml.expected_7d/30d` 输入与公式都没变、逐位相同，点名会白切它们的序列；`ml.probability` 抽取器已摘除、不再写新行。"
     "`composite.final_score` 是 ALWAYS_SLICED。前瞻检验：维度 IC 协议 H1 不动；H2 的对象是蜂后调整**之前**的 Σ冻结权重×维度分、"
     "截断信号只有 Chronos / Buzz / Oracle 的 score 与 `EVALUATION_WEIGHTS` 字面量（都没动；三只是 Phase-1，在 Rival 之前跑完）⇒ **不截断**。"
     "共振加成前瞻检验：重放从记录的 `base_score_before_resonance` 起步，不重算 ml_adjustment ⇒ 新旧记录都能复现、自证不受影响。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 与 v0.45.537 合并为同一代 `v0.45.537+v0.45.538`（该表日期须唯一）。"),
    ("2026-10-19", "v0.45.559",
     "BuzzBee 的 `data_quality[\"volatility\"]` 由硬编码 \"real\" 改为按 `volatility_20d` 是否为 None 上报（缺 ⇒ \"unavailable\"，"
     "`PROXY_SOURCES` 0.7 档，与同组 momentum / volume 一致）。用户 2026-10-20 选「边界、日期 10-19」。"
     "缺失时通道早已回中性 50（v0.45.3），标签却照报满分——同 v0.45.209 GuardBee crowding 的形状。"
     "Buzz 自身分 / 方向 / 置信度 / 七通道逐项不变（`tests/test_buzz_volatility_dq_label.py` 截住构造把标签换回旧值重跑核对）；"
     "改动写在合成之后的 `return` 里 ⇒ `signal_code_fingerprints` 六个单元指纹全部不变、不需要 ACK。"
     "**口径变化只在蜂后层**：① `_apply_triple_penalty` 的 `data_real_pct` → `quality_factor` → `rule_score`（< 80 才压缩）；"
     "② S5 重度冲突的 DQ 票重（只数 `REAL_SOURCES`）→ `rule_direction`（存档方向，不进 `final_score`）；③ `dim_data_quality`（展示）。"
     "**幅度**（只读重放 `.swarm_results_*.json` 全史 2228 行，其中 153 行 `volatility_20d` 为 None 且标 real："
     "08-26 一只、08-28 / 09-17 / 09-24 / 09-25 / 10-14 各 30/30、09-15 两只）：`data_real_pct` 每行 −1.2~−1.3pp，最低值按现行标签集 "
     "89.2 → 88.0、按当日存档值 85.4 → 84.3（09-17 NEE；09-18 前 `quiet` / `peer_read` 未登记 ⇒ 47 行存档值低于现行重放），"
     "两种口径 **0 行跌破 80** ⇒ `rule_score` 全史不变；S5：现行代码（Bear/Guard 不计票）重放 21 行重度冲突、其中 14 行 Buzz 投方向，"
     "**0 行跨 0.55**；按当日标签集，09-17 ENPH / TMUS / VZ 的看多占比 0.549 → 0.570 会由 neutral 变 bullish ⇒ 机制真实、只在贴线时生效。"
     "**为什么日期写 10-19 而新代码 10-20 才上线**（同 v0.45.369 的处置）：10-19 的 30 只 `volatility_20d` 全部有值 ⇒ 本版在那天是空操作，"
     "与 v0.45.537 / 538 同日扩展同一标签、不新开空分区，**边际作废 0 条**。等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.559\"]`"
     "（Buzz `volatility_20d` 不是 None，或 Buzz 没有 details）：实测 10-19 30/30、10-16 30/30 等价，负对照 10-14 0/30。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.559\"]`：Buzz `details.volatility_dq_from_value` 字面量 True（成功路径 + 日报合成回退），实时行。"
     "预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。⚠️ 若首跑前出现 `volatility_20d` 为 None 的旧代码扫描日 ⇒ `boundary_too_early`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.559\"]` = `()`：只动蜂后层，不改任何归档蜂信号（先例 v0.45.209 / 314 / 315 / 369）；"
     "`composite.final_score` 是 ALWAYS_SLICED。前瞻检验：维度 IC 协议 H1 的输入层（`buzz.comp.*` / `price.*` / `market.fear_greed`）"
     "与冻结层（`agent.BuzzBeeWhisper.score` / `sentiment.pct`）都不读该标签；H2 的对象是蜂后调整**之前**的 Σ冻结权重×维度分 ⇒ "
     "**都不截断**（实测 `dim_ic_forward_test.truncation_point` 对空范围边界返回 None）。共振加成前瞻检验：重放读记录的 data_quality ⇒ "
     "新旧记录都能复现，检验期内边界条数 +1（附带项）。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签"
     "（`final_score` / `direction_encoded` / `agent_agreement` 特征只在缺波动率行可能变）。"),
    ("2026-10-19", "v0.45.639",
     "BearBee 的 `data_quality[\"options\"]` 改为照抄 OracleBee 发到信息素板的判定（用户 2026-10-24 选「边界 10-19 + 等价判据」）。"
     "此前 Oracle 的板上条目不带自己的期权数据质量判定，Bear 读到条目就一律记 \"real\"——Oracle 走样本链早退（自己标 unavailable）"
     "或 OptionsAgent 抛异常（fallback）时，同一条记录里两只蜂对同一份期权数据一个说降级、一个说真实；Bear 回落分支也是 `if result:` "
     "⇒ \"options_api\"，判不出样本链早退的非空 dict（Oracle 在 v0.45.369 修掉的同一形状）。现在 Oracle 在板上带 `options_dq`"
     "（与它的 data_quality.options 同一个变量），Bear 照抄（认不出 ⇒ unavailable），回落分支改用 `oracle_bee._options_data_usable`。"
     "**口径变化只在蜂后层**：Bear 不计票（v0.45.212）、不在 5 个评分维度里、分与方向不变；它的标签进 `_apply_triple_penalty` 的 "
     "`data_real_pct`（< 80 才压缩 rule_score）、它的 confidence 含「real 源数」项（confidence 不进任何维度 / 票重 / 归档信号）。"
     "**幅度**（只读重放 `.swarm_results_*.json` 全史 2354 行带 Bear options 标签）：Oracle 降级而 Bear 标 real 的只有 10-14 一行，"
     "data_real_pct 92.5 → 91.2（−1.2pp），0 行跌破 80 ⇒ rule_score 全史不变；另 170 行走 Bear 回落分支（options_api）而同日 Oracle 为 real，"
     "按判据不变。（09-24 / 25 那 60 行在 v0.45.369 之前 Oracle 自己也标 real，存档两边都是 real。）"
     "**为什么日期写 10-19 而新代码 10-26 才上线**（同 v0.45.369 / 559 的处置）：10-19 ~ 10-23 五个扫描日 150 行等价判据全部成立"
     "（只读实测；负对照 10-14 为 29/30），与 v0.45.537 / 538 / 559 同日扩展同一标签、不新开空分区，**边际作废 0 条**。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.639\"]`（Oracle data_quality.options 是 real，或 Bear 带 error / 不在本行——认 error 而非"
     "「没有 details」，v0.45.567 的教训）。印记 `_BOUNDARY_MARKERS[\"v0.45.639\"]`：Bear `details.options_dq_from_oracle` 字面量 True"
     "（成功路径 + 日报合成回退），实时行。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.639\"]` = `()`（同 v0.45.209 / 314 / 315 / 369 / 559）：不改任何归档蜂信号——"
     "`bear.*` 与 `agent.BearBeeContrarian.*` 读的是分数 / 方向，没变。前瞻检验：维度 IC 协议 H1 / H2 都不读 Bear ⇒ 不截断。"
     "⚠️ 同版另有一项**不在本边界内**：`price_metrics` 收拢行情三字段公式（data_pipeline 三份 + cache.py 旧回落），按 `measurement_fix` 登记在 "
     "`signal_code_fingerprints.ACKS`（主路径 1900 次对拍逐位不变，值只在旧回落上变）。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-10-19", "v0.45.652",
     "行情三字段以外的 yfinance 日线读者收进唯一取数入口 `yf_daily`（取到即去掉「公司行动空行」：开高低收全空、量 0、分红 / 拆股非零；"
     "用户 2026-10-25 定「按根因修、边界 10-19 + 等价判据」）。v0.45.645 只修了 H1 三字段的四条路径，其余十几个调用点各自直调 "
     "`Ticker.history()`，吃不吃得到全凭写法；守卫 `tests/test_yf_daily.py::TestSingleEntry` 钉住「别处不许直调」。"
     "**进评分的只有两条，都只在出现空行的日子才变**：① 板块轮动（`fred_macro._fetch_sector_rotation`，`period=\"5d\"`、"
     "`Close.iloc[0]` 当起点）：首行空行让那只 ETF 被丢——11 只 SPDR 同一天除息（最近 2025-12-22 / 2026-03-23 / 06-22 / 09-21，"
     "10-25 逐只核过）⇒ 一漏就是整表空 ⇒ Guard 宏观票少一票 ⇒ `macro_regime` 经 `RegimeWeightAdjuster` 改维度权重 ⇒ final_score。"
     "新代码把被丢的 ETF 加回来；② Rival 直连回退（预取包缺票时）：首行空行逐位不变，末行空行（最近那根缺了）改成返回空表、"
     "Rival 回中性（此前 MACD 多衰减一步、BB 回 0.5）——要事件日期晚于末根 K 线，14:00 PDT 收盘后的生产扫描碰不到。"
     "HV（Oracle → H2 输入）首行 / 末行都逐位不变（差分测试），不在本边界内。宏观报价（449）/ 补跑 `_asof_history` 的末行空行"
     "此前也落到「没取到」（NaN 收盘），结局相同。"
     "**为什么日期写 10-19 而新代码 10-27 才推送**（同 v0.45.369 / 559 / 639 的处置）：10-19 ~ 10-26 六个旧代码扫描日 180 行等价判据全部成立"
     "（冻结证据 `experiments/macro_rotation_equivalence_20261019.json`：10-19 ~ 10-23 每天轮动表 11 只齐全、预取包 35/35；10-26 是 yfinance 限流"
     "故障日（day_health source_outage），整轮 `yf_gate` calls=5 全部 429、冷却挡下 781 次 ⇒ 一份日线都没到手、不可能有空行，"
     "状态 `equivalent_no_yfinance_data`——`scan_timing.json` 每天被覆盖，10-27 扫描前冻结），与 537 / 538 / 559 / 639 "
     "同日扩展同一标签，**边际作废 0 条**。等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.652\"]`；印记 `_BOUNDARY_MARKERS[\"v0.45.652\"]`："
     "Guard `details.macro_event_rows_checked` 字面量 True（成功路径无条件写），实时行。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.652\"]` = `agent.GuardBeeSentinel.*`（本来就从 10-19 起 ⇒ 0 个信号后移）。"
     "**`guard.macro_adj` 与 Rival 刻意不点名**（同 v0.45.256「实测没换 ⇒ 照证据不列」）：点名会把 `guard.macro_adj` 的当代起点从 09-28 "
     "后移到 10-19、Rival 方向从 09-07 后移，而 09-28 ~ 10-26 归档里没有一天受空行影响——证据文件里 17 天 equivalent、10-26 无 yfinance 数据；不是的三天："
     "10-05 轮动表 9 只（部分缺失，同日除息的空行只会 11 只一起丢）、10-14 0 只（数据源故障日，5 日窗口边界日 10-07 不是除息日）、"
     "10-12 预取包 0/35（Rival 走了直连，首行空行逐位不变、14:18 PDT 收盘后碰不到末行）。唯一一次 5 日窗口边界正好落在除息日的扫描"
     "（09-28，边界 09-21）11 只照样齐全。前瞻检验：维度 IC 协议 H1（buzz_v1 输入层 + 冻结层）/ H2（Chronos / Buzz / Oracle 分 + 冻结权重，"
     "Queen 调整之前）都不读 Guard 宏观票与 Rival ⇒ 不截断。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签"
     "（final_score 是 ML 特征，只在空行日变）。"),
    ("2026-10-19", "v0.45.654",
     "补跑宏观报价核对「末根正是 D」+ 收益率曲线只用观测到的 10Y（用户 2026-10-27 选「并进 10-19 同日标签 + 等价判据」，同 v0.45.652）。"
     "① `fred_macro._fetch_macro_data` 补跑分支（`--date D`）：^TNX / ^FVX / DX-Y.NYB / ^GSPC / TLT / GLD（CBOE CSV 与快照都给不出 VIX 时还有 ^VIX）"
     "末根不是 D ⇒ 当没取到、点名进 `not_on_as_of`（同 v0.45.366 板块轮动那支）。旧代码拿更早一场收盘冒充 D——`_asof_history` 只截到「D 为止」，"
     "Yahoo 整根缺 D 又没有事件（不产生空行）时照样返回止于前一场的日线——经黄金趋势 / 曲线进 Guard 宏观票。"
     "② **两种口径**：缺 TNX 时不再拿兜底常量 4.5 减真 2Y 算曲线（10-12 量级 10Y 5.24、2Y 4.75：+49bp normal 会变 −25bp inverted ⇒ Guard risk_off +2）；"
     "① 会把缺 D 的 ^TNX 变成「没取到」，不配 ② 就成了放大器。2Y 照记，利差 / 曲线留 None / unknown。"
     "**只在两种日子才变**：补跑且 Yahoo 缺 D 那根 / 宏观没整份降级而 10Y 缺。**历史 0 次**：补跑只有 08-27 / 28 / 31 与 10-12 四天，"
     "10-27 逐个重取 4 天 × 7 个符号 28/28 末根是 D、记录值对得上 D 的收盘；135 份日报里 10Y 落兜底 4.5 只在 15 个整份降级日（Guard 本不看曲线）；"
     "09-28 起 21 个扫描日 10Y 都是观测值（20 天财政部、10-12 是 ^TNX 的 D 那根）。"
     "**为什么日期写 10-19**（同 369 / 559 / 639 / 652）：10-19 ~ 10-26 六个旧代码扫描日 180 行等价判据全部成立（全是实时行、宏观来源含财政部），"
     "与 537 / 538 / 559 / 639 / 652 同日扩展同一标签，**边际作废 0 条**。等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.654\"]` 逐行判、不需要冻结证据"
     "（宏观来源与口径都在 Guard 的归档细节里）；印记 `_BOUNDARY_MARKERS[\"v0.45.654\"]`：Guard `details.macro_quote_dates_checked` 字面量 True"
     "（成功路径无条件写；与 652 的 `macro_event_rows_checked` 分开——10-27 那轮已带 652 的），实时行。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "推送若晚于某个扫描日，那天的旧代码行由同一判据核：财政部那天没供上就证不出 ⇒ `boundary_too_early`，届时追加更正条目。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.654\"]` = `agent.GuardBeeSentinel.*`（本来就从 10-19 起 ⇒ 0 个信号后移）；"
     "`guard.macro_adj` 刻意不点名（同 652「实测没换 ⇒ 照证据不列」：09-28 起归档里没有一行受影响，见上）。"
     "前瞻检验：维度 IC 协议 H1 / H2 都不读 Guard 宏观票 ⇒ 不截断。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-10-19", "v0.45.657",
     "补跑时 FRED 序列按 D 的时点取（用户 2026-10-27 选「同 654：并进 10-19 同日标签 + 等价判据」）。"
     "`fred_macro._fetch_fred_series(key, vintage=D)`：补跑（`--date D`）每条请求带 `realtime_start=realtime_end=D`（ALFRED 时点数据）。"
     "旧代码补跑也取**运行当天的最新值**：财政部缺 D 行（债市假日 / 取数失败）时进曲线的 FRED 2Y ⇒ Guard 宏观票（→ `RegimeWeightAdjuster` 权重 ⇒ "
     "`final_score`）是补跑那天的、不是 D 那天的；CPI / 失业率 / 联邦基金利率 / HY 利差只进展示（`macro_score` / 顺逆风文案），同样改。"
     "**只在补跑行变**，实时口径请求逐字不变（`vintage=None` ⇒ 不带时点参数；`fred_extras` 只纯新增 `treasury_2y_date` / `fed_funds_rate_date`，Guard 不读）。"
     "**历史 0 次**：补跑只有 08-27 / 28 / 31 与 10-12 四天，其中 2Y 走 FRED 进曲线的是 08-27（4.19@08-26）与 10-12（4.75@10-08，哥伦布日债市休市）；"
     "10-27 实拉时点数据逐项重取：四天的 2Y / CPI / 失业率 / 联邦基金利率 4/4 与记录相同（补跑都跑得及时，「最新值」恰好就是 D 那天的样子），"
     "只有 HY 利差 3 天不同（旧值早于 D、新值是 D 当天的），档位都没变（< 300 仍 +0.3、300 ~ 400 仍 −0.3），且只进展示。"
     "**为什么日期写 10-19**（同 654）：10-19 ~ 10-26 六个旧代码扫描日全是实时行 ⇒ 等价判据全部成立，与同日标签一起扩展，**边际作废 0 条**。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.657\"]` 逐行判（实时行 ⇒ 空操作；补跑行记录里没有 FRED 取数时刻 ⇒ 证不出）；"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.657\"]`：Guard `details.macro_fred_vintage_checked` 字面量 True（成功路径无条件写；与 652 / 654 的键分开），实时行。"
     "预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.657\"]` = `agent.GuardBeeSentinel.*`（0 个信号后移）；`guard.macro_adj` 不点名（同 654：归档里没有一行受影响）。"
     "前瞻检验：维度 IC 协议 H1 / H2 都不读 Guard 宏观票 ⇒ 不截断。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-10-19", "v0.45.660",
     "FRED 序列逐个解析（同 654 / 657：并进 10-19 同日标签 + 等价判据；用户 2026-10-27「修吧，赶在 11-10 前」）。"
     "`fred_macro._fetch_fred_series`：旧代码五段解析写在同一个 try 里，任何一个值是 \".\"（FRED 缺值）都抛 ValueError、被外层以 debug 吞掉，"
     "排在它后面的序列一起丢——含财政部缺 2Y 时进曲线的 FRED 2Y（⇒ Guard 宏观票 → `RegimeWeightAdjuster` 权重 ⇒ `final_score`）。"
     "现在每个序列单独解析（失败 ⇒ 只丢它自己 + WARNING），CPI 同比按日期配对一年前同月（不按位置），缺月 ⇒ 本项缺失、不拿相邻月份顶替；"
     "连接错误照旧整段中止、记熔断。**两种口径都生效**。"
     "**会真撞上的日子**：10-27 实拉 CPIAUCSL / UNRATE 的 2025-10-01 是 \".\"（停摆没发布），DFF 1027 天 0 个、DGS2 / HY 的 \".\" 只在假日且早有判断；"
     "11-10 发布 2026-10 那期 CPI 起，一年前同月正是 2025-10 ⇒ 旧代码到 12-10 下一期为止每轮整段 FRED 落空。"
     "**历史 0 次**：这个缺月此前从没落在旧代码读的两个位置上；10-27 用旧 / 新代码对实时与 08-27 / 28 / 31、10-12、10-26 的时点数据各取一次，6/6 逐键相同。"
     "**为什么日期写 10-19**（同 654 / 657）：等价判据对 10-19 ~ 10-26 全部成立，**边际作废 0 条**。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.660\"]` 逐行判：Guard 不在本行 / 出错，或宏观来源是 fallback（不算曲线）/ 含 treasury"
     "（2Y 出自财政部、FRED 的 2Y 不覆盖它；归档 36/36 天含 treasury 的 2Y 都是 `treasury_gov`）⇒ 本版改动碰不到 Guard——补跑行同样成立；"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.660\"]`：Guard `details.macro_fred_series_isolated` 字面量 True（与 652 / 654 / 657 的键分开），实时行。"
     "预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.660\"]` = `agent.GuardBeeSentinel.*`（0 个信号后移）；`guard.macro_adj` 不点名（同 654 / 657）。"
     "CPI / 失业率 / 联邦基金利率 / HY 只进 fred_macro 自己的 `macro_score` 与顺逆风文案（展示）。维度 IC 协议 H1 / H2 不读 Guard 宏观票 ⇒ 不截断。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-10-19", "v0.45.658",
     "v0.45.652 二次检查（用户 2026-10-27「都按推荐的来，按根因修复」）。`yf_daily` 收进 `yf.download` 读者（16 处）与带日期窗口的 "
     "`history()` 读者（11 处，此前的「dated_window」例外），末段空行改按「最近一场**已收盘**的交易日是不是缺了」判（`yf_daily.latest_completed_session`）。"
     "**按日期用的读者（末行策略 ignore）逐位不变**：`yf_daily.download` 内部 actions=True 取、去掉空行后还原成 actions=False 的形状"
     "（真 yfinance 代码路径对拍逐位相同）；带日期窗口的 history 读者只在窗口里真有空行时少一行 NaN 行。"
     "**可能进评分的只有 refuse 的读者、且只在「最近一场缺了」的日子**：预取包（此前裸 `yf.download`，末行空行被 yfinance 一声不吭删掉 ⇒ "
     "前一场冒充今天）→ Rival 技术面 / Scout 相对强度；`_yf_close_panel` 直连 → Scout；`market_intelligence._get_ma` → Guard 市场政体；"
     "供应链 → Scout。收盘后扫描里「最近一场缺了」要求某只标的在扫描日 D 有公司行动、D 那根却缺。"
     "盘前口径的变化（除息日今天、今天那场未收 ⇒ 照用前一场，与没有事件的日子一样；652 是一律当取不到）只影响收盘前的手动跑，"
     "生产 14:00 PDT 收盘后碰不到。"
     "**为什么日期写 10-19**（同 652 / 654 / 657）：10-19 起每个旧代码扫描日等价判据都成立（冻结证据 "
     "`experiments/yf_daily_download_equivalence_20261019.json`：refuse 读者宇宙 46 只标的的事件日历里只有 DELL 10-20 除息落在扫描日，"
     "当天扫描记下的 DELL 现价 461.56 = 10-20 收盘、≠ 10-19 的 455.44 ⇒ 10-20 那根在、分红并进它、不成空行），与同日标签一起扩展，"
     "**边际作废 0 条**。等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.658\"]`；印记 `_BOUNDARY_MARKERS[\"v0.45.658\"]`：Guard "
     "`details.yf_daily_download_checked` 字面量 True——**成功与出错路径都写**（`guard_bee.GENERATION_MARKS` / `_with_generation_marks`；"
     "652 二次检查 #3：此前印记只在成功路径，新代码出错的行会被当成旧代码、去查只覆盖旧日子的证据），实时行（`_is_backfill_row` 同版也认出错行 "
     "details 顶层的 `macro_as_of_mode`）。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.658\"]` = `agent.GuardBeeSentinel.*`（0 个信号后移）；Rival / Scout 刻意不点名"
     "（同 652「实测没换 ⇒ 照证据不列」：证据窗口里没有一天受影响）。前瞻检验：维度 IC H1（`price_metrics.py` 只改计数分档与共用的"
     "按行号删、值逐位不变 ⇒ `price.fields` 登 no_value_change）/ H2（Oracle 的 IV-RV 读者 ignore、逐位不变；HV 未动）不截断。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-10-19", "v0.45.663",
     "宏观报价与板块轮动的日线按日期配对、缺值不再顶数（用户 2026-10-27「按根因修」，登记方式同 654 / 657 / 660）。"
     "`fred_macro` 读 Yahoo 日线此前是**数第几根**：宏观报价末根当这一场、倒数第二根当前一场（654 只核了末根是 D、实时那支连末根都不核），"
     "板块轮动 `iloc[0]` / `iloc[-min(5, len)]` 当四场前 ⇒ Yahoo 缺一根就整体错位一格、不报错。现在一律经 `bars_integrity.session_change`"
     "（这一场 = 补跑 D / 实时 `_realtime_as_of()`）：这一场那根缺 ⇒ 当没取到；只缺基准 ⇒ 水平照用、涨跌 None；点名进 `quote_gaps` / `gaps` + WARNING。"
     "缺值不再顶数：10Y 4.5 / 涨跌 0.0（含财政部恒写的 0.0、Finnhub 缺前收盘的 0.0）⇒ None / \"unknown\"；板块轮动 ±50% 不再归零照排。"
     "**经 Guard 的**：板块冷热三只（每天走 Yahoo）、黄金趋势（GLD 涨跌）、曲线要的 10Y 水平 ⇒ 宏观票 → `RegimeWeightAdjuster` 权重 ⇒ `final_score`。"
     "**历史**（第 0 步只读实测：当时日报存档 × 10-27 重拉的 Yahoo）：08-31 补跑大盘涨跌 −0.58% = 08-31 / 08-27（当时缺 08-28），按日期 −0.33%"
     "（Guard 不读大盘）；09-02 起 36 个实时日板块轮动逐只等于按日期重算、冷热全同；10-19 起宏观报价全走财政部 / Finnhub。"
     "**为什么日期写 10-19**（同 654 / 657 / 660）：10-19 起每个旧代码扫描日等价判据都成立（冻结证据 "
     "`experiments/macro_bars_dated_equivalence_20261019.json`：10-19 ~ 10-23 每天 11 只存档涨跌 = 按日期重算、冷热三只相同，黄金 Finnhub、"
     "10Y 当天财政部、VIX CBOE；10-26 轮动表为空且整轮 yfinance 0 次成功响应），**边际作废 0 条**。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.663\"]`；印记 `_BOUNDARY_MARKERS[\"v0.45.663\"]`：Guard `details.macro_bars_dated_checked` 字面量 True"
     "（成功与出错路径都写，`guard_bee.GENERATION_MARKS`），实时行。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.663\"]` = `agent.GuardBeeSentinel.*`（0 个信号后移）；`guard.macro_adj` 不点名（同 654 / 657 / 660）。"
     "维度 IC 协议 H1 / H2 不读 Guard 宏观票 ⇒ 不截断（新函数放在 `bars_integrity`，不进 `price.fields` 指纹单元）。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-10-19", "v0.45.669",
     "宏观报价全部没取到时不再整份换成兜底常量（用户 2026-10-28「照取」，登记方式同 654 / 657 / 660 / 663）。"
     "`fred_macro._fetch_macro_data` 此前有三条各自拼装的返回路径：报价（财政部 / Finnhub / Yahoo）一项都没有 ⇒ 提前返回兜底字典"
     "（VIX 20.0 / 10Y 4.5 / 宏观分 5.0 neutral，只靠 `data_source == \"fallback\"` 告诉读者别信），CBOE 给了 VIX ⇒ 只把 VIX 换成真值、"
     "其余照抄兜底。现在合成一条：报价全空也照常走分析段，没取到的项本身是 None / \"unknown\"，宏观分只由观测到的分项算（一项都没有 ⇒ None）。"
     "**经 Guard 的只有一处**：提前返回时板块轮动（另一次独立的 Yahoo 取数）与 FRED 都不取 ⇒ 这些天 Guard 的板块票必然缺；现在照取 ⇒ "
     "可能出现板块票 ⇒ `macro_regime` → `RegimeWeightAdjuster` 权重 ⇒ `final_score`。VIX（按 `vix_source` 单独判）、曲线 / 黄金"
     "（`data_source` 仍标 fallback ⇒ Guard 照旧不记，这些天两者也必为 unknown）票不变；宏观分只展示。"
     "**历史**（第 0 步只读实测）：137 份日报里 15 份走过兜底（06-22 ~ 08-14 的 13 份整份常量；09-24 / 25 只有 CBOE VIX——"
     "两天都是网络故障：09-24 SSL 断连 + Yahoo 限流，09-25 DNS 解析失败 ⇒ 当时照取板块轮动大概率也取不到）；09-26 起 0 份。"
     "**为什么日期写 10-19**（同 654 / 657 / 660 / 663）：10-19 起每个旧代码扫描日 30/30 行宏观来源都不是 fallback ⇒ 旧代码走的就是"
     "合并后的那条路径、Guard 读到的逐项相同（逐行判，不需要冻结证据），**边际作废 0 条**。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.669\"]`；印记 `_BOUNDARY_MARKERS[\"v0.45.669\"]`：Guard `details.macro_single_path_checked` 字面量 True"
     "（成功与出错路径都写，`guard_bee.GENERATION_MARKS`），实时行。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.669\"]` = `agent.GuardBeeSentinel.*`（0 个信号后移）；`guard.macro_adj` 不点名（同 654 / 657 / 660 / 663）。"
     "维度 IC 协议 H1 / H2 不读 Guard 宏观票 ⇒ 不截断。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-10-19", "v0.45.674",
     "一轮扫描的宏观快照只取一次（用户 2026-10-28「照建议的」，登记方式同 654 / 657 / 660 / 663 / 669）。此前 Guard / 日报宏观段 / 网站"
     "各调 `get_macro_context()`，靠 30 分钟进程缓存凑成「同一份」：缓存只在查 / 写时加锁、取数不在锁里 ⇒ 扫描 4 个并行线程在 Guard 阶段开头"
     "同时看到空缓存、**各取一次**（日志每天 30 秒内 4 次），最先跑的几只标的各用自己那份、其余用最后写进缓存的那份。现在扫描开头"
     "（`alpha_hive_daily_report._fetch_scan_macro`，快照上下文里）取一次，注入 Guard（`BeeAgent._scan_macro`）。"
     "**经 Guard 的只有一处**：并发几次取数结果不同的日子，首批标的的宏观票（VIX / 曲线 / 黄金 / 板块 ⇒ `macro_regime` → "
     "`RegimeWeightAdjuster` 权重 ⇒ `final_score`）会变成与其余标的同一份。**历史**（第 0 步只读实测）：Guard 存档有宏观来源记录的 44 天里"
     "4 天同一轮出现多份（09-02 4+26、09-15 1+29、09-24 29+1、09-29 27+2+1），09-30 起 0 天。取数时刻提前几分钟（Guard 阶段开头 ⇒ 扫描开头）"
     "不算口径变化：旧代码的取数时刻本就随扫描进度在 14:07–14:30 间漂。"
     "**为什么日期写 10-19**（同 654 / 657 / 660 / 663 / 669）：10-19 起每个旧代码扫描日全部 Guard 行的宏观记录都是同一份 ⇒ 几次并发取数"
     "结果相同、单次取数给出的就是它（逐行判、读当天全部 Guard 行，不需要冻结证据），**边际作废 0 条**。"
     "⚠️ 板块轮动不逐份记录（每行只记自己 ETF 的冷热），判据看不到它；第 0 步按 ETF 分组补查：10-19 ~ 10-27 同一 ETF 下各票冷热全同（XLY 只有 TSLA 一只，比不了）。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.674\"]`；印记 `_BOUNDARY_MARKERS[\"v0.45.674\"]`：Guard `details.macro_scan_snapshot_checked` 字面量 True"
     "（成功与出错路径都写，`guard_bee.GENERATION_MARKS`），实时行。预期判定：新代码首跑之前 `no_evidence_yet`；首跑后 `matches`。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.674\"]` = `agent.GuardBeeSentinel.*`（0 个信号后移）；`guard.macro_adj` 不点名（同 654 ~ 669）。"
     "维度 IC 协议 H1 / H2 不读 Guard 宏观票 ⇒ 不截断。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 10-19 一代扩标签。"),
    ("2026-11-09", "v0.45.750",
     "CodeExecutorAgent 退役（用户 2026-11-09 定）。它是 `technical` 维（不进五维加权），但方向票照样进 "
     "`QueenDistiller._compute_direction_vote`（遍历全部投票蜂，同 v0.45.191 那条的出边）；票本身 = 「RSI 超买 / 超卖，否则价在 "
     "20 日均线上 / 下」。09-10 ~ 11-06 生产 1200 行：失败（取数 / 解析 / 异常）124 行 ≈10%；按记录的各蜂方向重算投票、拿掉它这一票，"
     "`rule_direction` 167 行（13.9%）改变，多为看空 ↔ 中性（重算与记录方向一致 1051/1200，没模拟方向惯性，故是近似）；"
     "同日横截面对 T+7 收盘收益，看多组 − 看空组 −0.18pp、t −0.35、命中 50.5% ⇒ 无可测信息。"
     "**改了什么**：① 投票少一票 ⇒ `rule_direction` / `final_score`；② Guard 普查与拥挤度看多数少一只同伴 ⇒ Guard 分、"
     "`guard.consistency_census`、`guard.adj_factor`；③ `composite.swarm_agreement` 少一个方向；④ `fund.pe_ratio` / "
     "`fund.market_cap` 取自它的取数脚本、抽取器已摘除（不写新行，历史行不改写）。⑤ 兜底分支的 `data_quality={technical: fallback}` "
     "不再进 Queen 的 data_real_pct（09 月起触发率 ~1%）。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.750\"]` = `agent.CodeExecutorAgent.*`（下游经 `_PHASE1` 普查边与 aggregate 边推出）。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.750\"]`：`agent_details` 有 Scout 而没有 CodeExecutorAgent（1268 份历史 analysis JSON 里 0 份如此）。"
     "前瞻检验：共振加成 / F&G 敞口门两份的重放都从**记录里**的蜂结果重建，旧记录带它、新记录不带，自证不受影响（改动后实测）；"
     "维度 IC 协议 H1（buzz_v1 观测层重算）结构上碰不到；H2 描述项见 CHANGELOG 0.45.750 的实测。"
     "`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 同日新开一代（final_score 是 ML 特征）。"
     "推送若晚于 11-09 的扫描，追加更正条目把日期顺延。"),
    ("2026-11-09", "v0.45.765",
     "OracleBee 取不到数据时不再拿兜底常量进分（用户 2026-11-11：「我不想要假评分会污染综合评分」，选「两条都改」）。"
     "① 异常流取不到（`unusual_options` 的兜底 dict：`data_source: \"fallback\"`、`unusual_score` 恒 5.0）不再按 0.10/0.65 混进融合分"
     "——此前把 Oracle 分往 5 拉 10/65 ≈ 15.4% 的距离，而检测器抛异常（flow 为空）那条路只用期权分，同为「没取到」两条路不同分；"
     "现在两条都只用期权分（`oracle_bee._unusual_observed`）。② 期权链整条取不到（`_options_data_usable` 为假：样本链早退 / "
     "OptionsAgent 抛异常）⇒ Oracle 弃权（error 形状）：蜂后把 odds 维当缺席、其余四维重新归一，不投方向票，不上信息素板"
     "（Bear 读不到 Oracle 条目 ⇒ 走自己的 OptionsAgent 回落，同 Oracle 抛异常那天的既有路径）。"
     "10-07 ~ 11-10 生产 25 个扫描日 750 行（只读实测）：① 94 行（10-14 / 10-26 两天各 30 行占大头），融合分 |Δ| 中位 0.24、最大 0.51，"
     "按分数带算方向翻 6 行（未计 skew / LLM）；② 2 行（10-14、10-26）；Oracle 出错 0 行。"
     "**并进 11-09、作废 0 条**：11-09 起 60 行（11-09 / 11-10）① ② 都是 0 行 ⇒ 旧代码在这两天的输出与新代码逐项相同。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.765\"]`（Oracle 出错 / 不在本行，或 options 是 real 且异常流不是兜底）；"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.765\"]`：Oracle `details.fallback_not_scored` 字面量 True（成功 / 弃权 / 异常兜底 / 无效 ticker / "
     "日报合成回退都写），实时行。推送到新代码首跑之间若出现不等价的行 ⇒ 判别器报 boundary_too_early，须用户点头登"
     " `_FREEZE_EXCEPTIONS` 或把日期挪到首跑日（冻结期内会开新世代），**不许**改判据让它变绿。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.765\"]` = `agent.OracleBeeEcho.*` + `bear.options_bear`（同 v0.45.383 / 423："
     "Oracle 分与方向变；Bear 的 options_bear 读 Oracle 方向与板上条目）⇒ 这几个探索信号的分信号世代起点 09-28 → 11-09（下游由依赖边带出）。"
     "维度 IC 协议 H1（buzz_v1 观测层重算）结构上碰不到；H2 是描述项。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 11-09 一代扩标签。"
     "未改：出错蜂的 5.0 占位分仍会进 `signal_archive` 的 `agent.*.score`（`_agent_score` 不看 error，存量行为，另议）。"),
    ("2026-11-09", "v0.45.770",
     "BearBee 在 OracleBee 弃权时照抄它的判定、不再自己重取期权链（用户 2026-11-11「沿用」）。v0.45.765 起 Oracle 期权链取不到就弃权、"
     "不上板 ⇒ 765~769 的 Bear 读不到条目、自己再取一次同一条链（多半白取，每只票约 2~47 秒）。现在 Oracle 把弃权判定登在板上"
     "（`PheromoneBoard.record_abstention`，不是条目：不进普查 / 共振 / 快照），Bear 读到就记 Oracle 的标签（样本链 ⇒ unavailable，"
     "抛异常 / 返回空 ⇒ fallback）、options_bear 留 0、不产 options_data。**改了什么**：只在「Oracle 本行弃权」的输入上——Bear 的 "
     "`data_quality.options`（旧：自取得 options_api / unavailable）⇒ Queen 的 data_real_pct 与 Bear confidence；"
     "options_bear（旧：自取碰巧成功时可到 6~8）⇒ bear 分 ⇒ bear_strength ⇒ bear_cap ⇒ final_score。"
     "**并进 11-09、作废 0 条**：弃权分支是 765 代码才有的，生产首次跑到 765+ 代码是 11-11 的扫描；11-09 / 11-10 两天 60 行是旧代码、"
     "Oracle 不会弃权 ⇒ 本版改动是空操作（全史 `.swarm_results_*.json` 里 Oracle 弃权 0 行，只读实测）。"
     "等价判据 `_BOUNDARY_EQUIVALENCE[\"v0.45.770\"]`（Bear 出错 / 不在本行；或 Oracle 没弃权；或 Oracle 弃权为 unavailable 且 Bear "
     "记 unavailable、options_bear 为 0——旧代码自取也取不到，输出相同）。印记 `_BOUNDARY_MARKERS[\"v0.45.770\"]`：Bear "
     "`details.options_no_refetch_on_oracle_abstain` 字面量 True（成功路径 + 日报合成回退），实时行。11-11 那一轮跑的是 768 代码：Oracle 以 "
     "fallback 弃权的行**一律**判不等价（新代码记 fallback，旧代码自取失败记 unavailable / 返回空不记——两者同在 PROXY_SOURCES、final_score 逐位相同，但标签不同），以 unavailable 弃权而 Bear 自取取到了的行也不等价 ⇒ 判别器报 boundary_too_early，须用户点头登 `_FREEZE_EXCEPTIONS` 或把日期挪到首跑日，"
     "**不许**改判据让它变绿。`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.770\"]` = `bear.options_bear`（765 已把它的起点挪到 11-09，"
     "本条不再挪）。维度 IC 协议 H1 / H2 都不读 Bear ⇒ 不截断。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 11-09 一代扩标签。"),
    ("2026-11-12", "v0.45.773",
     "`yf.download` 串行化（真 bug 例外，用户 2026-11-12「开工并登记例外」）。yfinance 1.2.0 的 `download()` 把结果攒在模块级全局 "
     "`shared._DFS`、每次调用开头重建它；扫描的 30 只票并行线程各发约 9 次单票 download ⇒ 互相清空 / 写进对方的字典 ⇒ 请求 A 拿到 B 的"
     "完整帧（长度、列、新鲜度都合格，下游无从分辨）。与限流无关（10-29 一天 25 次、429×0；原归因「限流返回缓存帧」不对）。离线复现：2 个并发线程 "
     "32.5% 串数据、8 个 62.9%，加进程级锁后 480 次 0 次。修复在 `yf_gate`：`yf.download` 套串行锁（只锁 download，`Ticker.history` 仍并行）；"
     "`yf_daily.download` 对所有调用点统一做身份校验（丢外来票、计数、告警）。"
     "**改了什么（直接输入）**：① Guard 市场政体均线 `_get_ma`（→ `market_regime` → Guard 分；旧代码只有这一处有身份校验，串了就当「个股政体数据不可用」，"
     "编排器日志可数的 10-13 起 9 个扫描日共 60 次：10-29 25、10-30 15、其余 1~5）；② Scout 供应链 5 日涨跌 `get_supply_chain_signals`（→ supply_chain_signal "
     "positive / negative / neutral → Scout 分 7 / 3 / 5 的 0.15 权重；**没有任何身份校验**，串了就静默把别家的涨跌当自己的一路）。"
     "②的实测（只读，同一标的在不同票里的 5 日涨跌应当相同，不同 = 串了）：每个扫描日 120 格（30 票 × 4 个同行）里不一致的格数 "
     "10-29 59/111、10-30 9、11-09 7、11-11 9、10-13 4、10-27 2、11-06 2、10-28 与 11-05 为 0；按「同一标的取众数」重算信号翻转的票 "
     "10-29 3 只、10-30 2 只、11-09 0 只、11-11 1 只（COST positive → neutral，Scout 分约 -0.3）。目标票自己那一路被串无法这样检出，下限。"
     "**为什么不能并进 11-09、作废 0 条**：11-11 就有 1 只票的供应链信号被串翻了；旧代码在未来任何一个扫描日都可能再串 ⇒ 证明不了旧代码输出与新代码逐项相同。"
     "**代价**：当前世代 11-09 起已攒 0/25 个不重叠周（0 条已回填样本）⇒ 重置后仍是 0/25；起点 11-09 → 11-12，闸门到期日 ≈2027-05-05 "
     "待 11-12 首跑后 Step 11 重算（世代内没有扫描产出时不给预计日；估计至多顺延约 1 个不重叠周，待验证）。这是此刻做的理由：越晚做、重置越贵。"
     "印记 `_BOUNDARY_MARKERS[\"v0.45.773\"]`：Guard `details.yf_download_serialized` 字面量 True（成功与出错路径都写，`guard_bee.GENERATION_MARKS`），"
     "实时行。预期判定：新代码首跑（11-12 的扫描）之前 `no_evidence_yet`；首跑后 `matches`。未赶上 11-12 的扫描（production_sync 在 15:00 前没快进）"
     "⇒ 判别器报 boundary_too_early，追加更正条目把日期顺延到首跑日（`_CORRECTS`），**不许**改判据让它变绿。"
     "没有登 `_BOUNDARY_EQUIVALENCE`：旧代码输出与新代码相同与否取决于当天有没有串数据，无法在事后从归档判。"
     "`signal_archive.COHORT_SIGNAL_SCOPE[\"v0.45.773\"]` = `agent.GuardBeeSentinel.*` + `agent.ScoutBeeNova.*`（下游经 `_scope_closure` 带出）。"
     "维度 IC 协议 H1（buzz_v1 观测层重算）不读这两处 ⇒ 不截断；H2 是描述项。`probability_scorecard._ML_ESTIMATOR_GENERATIONS` 11-12 新开一代（final_score 是 ML 特征）。"
     "已写进归档的受污染行（10-13 ~ 11-11）不改写——边界划在修复日，旧世代的样本不与新世代池化。"),
]

# ── 评分冻结期（v0.45.757，用户 2026-11-10 定） ────────────────────────────
# 为什么：9 月以来没有一个世代活过 3 周（最长 10-19 → 11-09 共 21 天），闸门要攒约 25 个不重叠周
# ⇒ 不冻结，IC 重跑实际上永远到不了。9 月那批重置多是「旧数据本身是错的」真 bug，不该冻；
# 10 月起的重置多是可推迟的设计选择（断 GEX、关 ML 反馈、退役执行蜂），冻结挡的就是这类。
#
# 冻结期内（`since` 起、`lifted` 为空时）**`_COHORT_HISTORY` 不许出现晚于 `since` 的新日期**，除非在
# `_FREEZE_EXCEPTIONS` 登记——守卫 `tests/test_ic_rerun_readiness.py::TestScoringFreeze`。照常可做：
#   · 不在 final_score 上游的改动（账本、Alpha Bot、展示、期权页）——根本不追加条目；
#   · 能证明作废 0 条的上游改动——并进**当前世代起点**当日（沿用 10-19 那批的等价判据做法），日期不变；
#   · 同一改动的「更正」条目（推送晚于扫描、日期顺延）——`_CORRECTS` 指向的被更正条目在上一个起点日，放行。
#   判据直接对着重置机制：条目日期比前一条大 = 开新世代，冻结期内须有上述理由；同日 = 并入，放行（见 `scoring_freeze_violations`）。
# 设计类改动（删通道、改权重、退役某蜂）进队列 `experiments/scoring_freeze_queue.md`，解冻后一次合入、只开一个世代。
# 真 bug（当前数据是错的）可以例外，但**必须用户点头**并写明代价：在 `_FREEZE_EXCEPTIONS` 登一条。
#
# 解冻：IC 重跑出结果后，由用户决定；把 `lifted` 填成「日期 + 用户原话」——守卫随之放行（不 skip，测试仍跑、
# 仍核 `lifted` 非空）。⚠️ 不要为了让测试变绿去填 `lifted` 或例外：那等于把冻结改成注释。
_SCORING_FREEZE = {
    "since": "2026-11-09",          # 冻结起点 = 当前世代起点（v0.45.750）
    "since_version": "v0.45.750",
    # 2026-12-24 用户定「不再加因子」后，到期怎么处理见 experiments/scoring_freeze_queue.md 顶部
    "until": "IC 重跑出结果（ic_rerun_readiness 判就绪并跑完，闸门当时估 ≈2027-05-05，缺扫描周顺延）",
    "decided": "2026-11-10 用户：「Add the guard」（评估见 CHANGELOG 0.45.757）",
    "lifted": "",                   # 解冻时填「YYYY-MM-DD 用户原话」
}

# 冻结期内获准开新日期的例外：version → 记录。每条必须有四个非空字段：
#   approved  —— 「YYYY-MM-DD 用户原话」（Claude 不能替用户批）
#   kind      —— "data_bug"（当前数据是错的）或 "user_override"（用户明知是设计改动也要现在做）
#   why       —— 为什么不能等到解冻
#   cost      —— 重置代价，形如「X/25 周 → 0/25，到期日 A → B」
_FREEZE_EXCEPTIONS: Dict[str, Dict[str, str]] = {
    "v0.45.773": {
        "approved": "2026-11-12 用户：「开工并登记例外」（回答「按这个方案开工，并按真 bug 例外登记吗？」）",
        "kind": "data_bug",
        "why": ("`yf.download` 并发调用互相串数据：请求 A 拿到 B 的完整帧，Guard 市场政体均线与 Scout 供应链 5 日涨跌（后者没有任何身份校验）"
                "据此给分——当前写进归档的数据是错的（11-11 有 1 只票的供应链信号被串翻，11-09 / 11-11 各 7 / 9 格不一致），不是可推迟的设计选择；"
                "每个旧代码扫描日都可能再串，不能等到解冻。"),
        "cost": ("0/25 周 → 0/25（当前世代 11-09 起尚未攒到一个不重叠周），世代起点 11-09 → 11-12；闸门到期日 ≈2027-05-05 → 待 11-12 首跑后 "
                 "Step 11 重算（起点后移 3 天，估计至多顺延约 1 个不重叠周，待验证）"),
    },
}

_FREEZE_EXCEPTION_KINDS = frozenset({"data_bug", "user_override"})


def scoring_freeze_violations(history=None, freeze=None, exceptions=None,
                              corrects=None) -> List[str]:
    """冻结期内未经登记就开了新世代的条目（空列表 = 合规）。

    直接对着闸门的重置机制判：`cohort_start()` 取末条日期 ⇒ **一条条目的日期比前一条大 = 开新世代、计数归零**；
    与前一条同日 = 并入，不重置。冻结期内（日期晚于 `since`）每一次「日期变大」都要有理由：
      · 已登记 `_FREEZE_EXCEPTIONS`；或
      · 是 `_CORRECTS` 里对**上一个起点**（前一条的日期）上某条目的更正——同一改动挪日期。
    不枚举「起点怎样挪过来」（v0.45.758 二次重写：先前的集合写法要逐种列举挪动方式，新出一种就误报）。
    表必须按日期升序——判据的前提；乱序条目直接报（此前没有任何检查守着这一点）。
    参数全可注入，供测试喂合成历史做正对照；缺省读本模块的真表。
    """
    history = _COHORT_HISTORY if history is None else history
    freeze = _SCORING_FREEZE if freeze is None else freeze
    exceptions = _FREEZE_EXCEPTIONS if exceptions is None else exceptions
    corrects = _CORRECTS if corrects is None else corrects
    out = []
    date_of = {v: d for d, v, _ in history}
    prev = None
    for d, v, _ in history:
        if prev is not None and d < prev:
            out.append(f"{v}（{d}）：早于前一条 {prev}——_COHORT_HISTORY 必须按日期升序，"
                       f"否则 cohort_start() 取末条会让边界往回退")
            continue
        opens = prev is not None and d > prev
        if opens and d > freeze["since"] and not freeze.get("lifted"):
            justified = v in exceptions or date_of.get(corrects.get(v)) == prev
            if not justified:
                out.append(f"{v}（{d}）：冻结期（{freeze['since']} 起）内开了新世代（前一起点 {prev}）——"
                           f"既未登记 _FREEZE_EXCEPTIONS，也不是对 {prev} 条目的更正")
        prev = d
    return out


def freeze_exception_problems(exceptions=None, history=None, freeze=None) -> List[str]:
    """`_FREEZE_EXCEPTIONS` 登记不全 / 陈旧的问题（空列表 = 合规）。参数可注入，测试喂合成例外做正对照。"""
    exceptions = _FREEZE_EXCEPTIONS if exceptions is None else exceptions
    history = _COHORT_HISTORY if history is None else history
    freeze = _SCORING_FREEZE if freeze is None else freeze
    dates = {v: d for d, v, _ in history}
    since = freeze["since"]
    dated = re.compile(r"^\d{4}-\d{2}-\d{2} \S")
    out = []
    for v, rec in exceptions.items():
        if v not in dates:
            out.append(f"{v}：不在 _COHORT_HISTORY 里（陈旧登记）")
            continue
        if dates[v] <= since:
            out.append(f"{v}：日期 {dates[v]} 不晚于冻结起点 {since}，用不着例外")
        rec = rec if isinstance(rec, dict) else {}
        missing = [k for k in ("approved", "kind", "why", "cost") if not str(rec.get(k, "")).strip()]
        if missing:
            out.append(f"{v}：缺 {missing}")
            continue
        if rec["kind"] not in _FREEZE_EXCEPTION_KINDS:
            out.append(f"{v}：kind {rec['kind']!r} 不在 {sorted(_FREEZE_EXCEPTION_KINDS)}")
        if not dated.match(rec["approved"]):
            out.append(f"{v}：approved 必须是「YYYY-MM-DD 用户原话」")
        if "→" not in rec["cost"]:
            out.append(f"{v}：cost 要写成「X/25 → 0/25，到期日 A → B」")
    return out


# 达到 80% 功效所需的不重叠周数（30 只标的口径，实测见 experiments/ic_power_report.md）
# key = 真实 |IC|，value = 所需不重叠周数
_WEEKS_REQUIRED = {
    0.050: 82,
    0.077: 35,    # 噪音地板
    0.090: 25,    # 系统综合分实测 —— 默认判据
    0.135: 11,    # 20 日动量基准
    0.200: 5,
}
DEFAULT_TARGET_IC = 0.090

# 标的池漂移容忍：与世代内首批扫描相比，当前池新增标的占比超过此值即视为
# 世代被打断（与 weekly_optimizer.check_ticker_pool_consistency 同一思路）
MAX_POOL_DRIFT = 0.20


def cohort_start() -> Dict:
    """当前有效的世代边界。"""
    date, version, reason = _COHORT_HISTORY[-1]
    return {"date": date, "version": version, "reason": reason,
             "n_generations": len(_COHORT_HISTORY)}


def _iso_weeks(dates) -> Set:
    out = set()
    for d in dates:
        try:
            out.add(dt.date.fromisoformat(str(d)[:10]).isocalendar()[:2])
        except (ValueError, TypeError):
            continue
    return out


#: 一条样本「成熟」= 回填拿到预测日之后第 7 个 NYSE 交易日的收盘（backtester `days_map["t7"]`，
#: 交易日算术唯一实现 `is_trading_day.add_trading_days`）。实测当天即熟：10-19 那周 10-28 计入。
T7_TRADING_DAYS = 7


def _monday(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


def project_eta(ripe_dates, all_dates, required: int,
                boundary: dt.date, today: dt.date) -> Dict:
    """预计第 `required` 个不重叠周成熟的日期。纯函数（v0.45.705 重写）。

    能算的都算，只估一样真不知道的东西——以后每周有没有扫描：
    - 已成熟的周：数出来；
    - 已扫描、未成熟的周（在路上）：成熟日 = 该周最早一条 + 7 个交易日，与回填同一个交易日函数；
      该周最晚一条的 T+7 都过了还一条没成熟 ⇒ **逾期**，不计入预计、单独报数
      （`close_t7` 另行取价，失败不一定会自己补上——见 `assess` 里成熟判据的注释）；
    - 还要扫描的周：按「已过完的 ISO 周里有扫描的比例」（≤ 1）排到以后的周上，成熟日同上。
      世代第 1 周还没有过完的周 ⇒ 按每周都扫描算，`pace_basis` 写明是假设。
    自洽性：每周都有扫描时，这个日期逐日不变（测试逐交易日钉住）。漏扫一周 / 出现逾期周 ⇒ 往后挪；
    漏扫之后若恢复每周扫描，观测节奏逐周回升，日期会逐步提前、收敛到「少了那一周」的真值（向上取整，从晚的一侧逼近）。

    旧公式（≤ v0.45.704）：今天 + 还差周数 ÷（有扫描的 ISO 周数 ÷ floor(已过天数 / 7)）。分子含边界周与
    还没过完的当周、分母只数满周 ⇒ 速率恒为 (N+1)/N > 1：世代第 1 周算出 2.0、ETA 被砍半，之后每周往后挪
    （2026-11-03 查：10-30 报 2027-01-22、11-02 报 2027-02-22，本函数算 2027-04-14）。
    """
    from is_trading_day import add_trading_days

    by_week: Dict[tuple, List[dt.date]] = {}
    for x in all_dates:
        try:
            d = dt.date.fromisoformat(str(x)[:10])
        except (ValueError, TypeError):
            continue
        by_week.setdefault(d.isocalendar()[:2], []).append(d)
    ripe_weeks = _iso_weeks(ripe_dates)

    cur_monday = _monday(today)
    first_monday = _monday(boundary)
    completed = max(0, (cur_monday - first_monday).days // 7)
    scanned_completed = sum(1 for ds in by_week.values()
                            if first_monday <= _monday(min(ds)) < cur_monday)

    pipeline, overdue = [], 0
    for wk, ds in by_week.items():
        if wk in ripe_weeks:
            continue
        if add_trading_days(max(ds), T7_TRADING_DAYS) < today:
            overdue += 1
            continue
        pipeline.append(max(today, add_trading_days(min(ds), T7_TRADING_DAYS)))
    pipeline.sort()

    out = {
        "calendar_weeks_elapsed": completed,
        "weeks_per_calendar_week": round(scanned_completed / completed, 3) if completed else 1.0,
        "completed_weeks_scanned": scanned_completed,
        "pace_basis": "observed" if completed else "assumed_every_week",
        "weeks_in_pipeline": len(pipeline),
        "weeks_overdue": overdue,
        "eta_date": None,
        "eta_calendar_weeks": None,
    }
    needed = required - len(ripe_weeks)
    if needed <= 0:
        out.update(eta_date=today.isoformat(), eta_calendar_weeks=0.0)
        return out
    if not by_week:
        return out                       # 世代内还没有扫描产出：不给日期
    if needed <= len(pipeline):
        eta = pipeline[needed - 1]
    else:
        if completed and not scanned_completed:
            return out                   # 过完的周一周都没扫：估不出节奏，不给日期
        k = needed - len(pipeline)
        # 第 k 个「以后会有扫描的周」是第几个候选周（向上取整，整数算）
        idx = -(-k * completed // scanned_completed) if completed else k
        # 候选周从当周起（当周还没扫、且今天起还有交易日），且不早于最晚一个已扫描周的下一周
        start = cur_monday
        if (today.isocalendar()[:2] in by_week
                or _monday(add_trading_days(today, 0)) != cur_monday):
            start = cur_monday + dt.timedelta(weeks=1)
        start = max(start, _monday(max(max(ds) for ds in by_week.values())) + dt.timedelta(weeks=1))
        target = start + dt.timedelta(weeks=idx - 1)
        eta = add_trading_days(add_trading_days(max(today, target), 0), T7_TRADING_DAYS)
    out.update(eta_date=eta.isoformat(), eta_calendar_weeks=round((eta - today).days / 7, 1))
    return out


def assess(db_path: Optional[Path] = None, target_ic: float = DEFAULT_TARGET_IC,
           max_pool_drift: float = MAX_POOL_DRIFT,
           today: Optional[str] = None) -> Dict:
    """就绪度判定。纯函数，便于测试。

    ⚠️ `db_path` 默认写 `None`，调用时才解析——不要改回 `= DB_PATH`，
    那等于把冻结换个地方（同型 v0.45.160）。
    """
    db_path = Path(db_path) if db_path is not None else _db_path()
    cohort = cohort_start()
    boundary = cohort["date"]
    required = _WEEKS_REQUIRED.get(
        target_ic, _WEEKS_REQUIRED[DEFAULT_TARGET_IC])

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        # 世代内**已回填 T+7** 的样本 —— 只有这些能进 IC 计算。
        # v0.45.321：按 close_t7 判成熟，与 IC 实际读的列一致（ic_diagnostics / signal_archive
        # 都走 FORWARD_CLOSE_COL）。旧写法按 price_t7（SL/TP 离场价）判——close_t7 在结算时
        # 另行取价、取价失败会滞后，那时闸会把 analyze() 用不上的样本也数成「已成熟」。
        ripe = con.execute(
            "SELECT date, ticker FROM predictions "
            "WHERE date >= ? AND checked_t7 = 1 AND close_t7 IS NOT NULL "
            "  AND price_at_predict > 0",
            (boundary,),
        ).fetchall()
        # 世代内**全部**样本（含未到期）—— 用于看进度与池漂移
        allrows = con.execute(
            "SELECT date, ticker FROM predictions WHERE date >= ?",
            (boundary,),
        ).fetchall()
    finally:
        con.close()

    ripe_dates = [r[0] for r in ripe]
    weeks_ripe = _iso_weeks(ripe_dates)
    weeks_scanned = _iso_weeks(r[0] for r in allrows)

    # 池漂移：世代内最早 3 个扫描日的标的集合 vs 最近 3 个
    by_date: Dict[str, Set[str]] = {}
    for d, t in allrows:
        by_date.setdefault(str(d)[:10], set()).add(t)
    dates_sorted = sorted(by_date)
    pool_drift, pool_note = 0.0, None
    if len(dates_sorted) >= 2:
        early: Set[str] = set()
        for d in dates_sorted[:3]:
            early |= by_date[d]
        late: Set[str] = set()
        for d in dates_sorted[-3:]:
            late |= by_date[d]
        if late:
            pool_drift = len(late - early) / len(late)
            if pool_drift > max_pool_drift:
                pool_note = (
                    f"当前池 {len(late)} 只里有 {len(late - early)} 只"
                    f"（{pool_drift:.0%}）在世代开始时不在池中 —— "
                    f"样本世代已被标的池变动打断，需重设世代边界"
                )

    n_weeks = len(weeks_ripe)
    ready = n_weeks >= required and pool_note is None

    # ETA：在路上的周按 T+7 算成熟日，以后的周按已过完各周的实际扫描比例排（v0.45.705，见 project_eta）
    today_d = dt.date.fromisoformat(today) if today else dt.date.today()
    eta = project_eta(ripe_dates, [r[0] for r in allrows], required,
                      dt.date.fromisoformat(boundary), today_d)
    remaining = max(0, required - n_weeks)

    return {
        "cohort": cohort,
        "target_ic": target_ic,
        "weeks_required": required,
        "weeks_accrued": n_weeks,
        "weeks_remaining": remaining,
        "n_ripe_samples": len(ripe),
        "n_all_samples": len(allrows),
        "scan_weeks_in_cohort": len(weeks_scanned),
        **eta,
        "pool_drift": round(pool_drift, 4),
        "pool_note": pool_note,
        "ready": ready,
        "next_step": (
            "/usr/local/bin/python3 experiments/ml_expected_return_replay.py "
            "&& /usr/local/bin/python3 signal_archive.py --analyze"
        ),
    }


def summary_line(res: Dict) -> str:
    """一行摘要，供周度任务直接引用。"""
    if res["pool_note"]:
        return f"⚠️ IC 重跑就绪度：世代已被打断 —— {res['pool_note']}"
    if res["ready"]:
        return (f"✅ IC 重跑已就绪：世代内已攒 {res['weeks_accrued']}/"
                f"{res['weeks_required']} 个不重叠周（{res['n_ripe_samples']} 条已回填样本）"
                f"，该重跑了")
    if res["eta_date"]:
        pace = ("按每周都有扫描算（世代还没有过完的周）" if res.get("pace_basis") == "assumed_every_week"
                else f"按已过 {res.get('calendar_weeks_elapsed', '?')} 个整周里 "
                     f"{res.get('completed_weeks_scanned', '?')} 周有扫描的节奏")
        eta = (f"，预计 ≈{res['eta_date']} 到位（约 {res['eta_calendar_weeks']} 周后；"
               f"第 {res['weeks_required']} 周到 T+7，{pace}）")
    elif res.get("scan_weeks_in_cohort"):
        eta = (f"，已过 {res.get('calendar_weeks_elapsed', '?')} 个整周都没有扫描、估不出节奏"
               " —— 先看扫描连续性")
    else:
        eta = "，但世代内还没有扫描产出 —— 先看扫描连续性"
    if res.get("weeks_overdue"):
        eta += f"；⚠️ {res['weeks_overdue']} 周已过 T+7 仍没有一条回填，未计入预计"
    return (f"⏳ IC 重跑未就绪：{res['weeks_accrued']}/{res['weeks_required']} "
            f"个不重叠周{eta}")


def _marker_gex_full_chain_view(d: dict) -> bool:
    """v0.45.197：Dealer GEX 换全到期日视图后，归档里 `chain_view` 为 `cboe_full_expiries`。"""
    view = ((d.get("advanced_analysis") or {}).get("dealer_gex") or {}).get("chain_view")
    return view == "cboe_full_expiries"


def _marker_gex_modifier_not_applied(d: dict) -> bool:
    """v0.45.334：GexRegimeModifier 只算不加后，`gex_regime_mod.applied` 为字面量 `False`。

    只认 `is False`：此前的记录**没有**这个键（当时施加了），把「缺键」当印记会让判别器
    把全部旧归档认成新口径 ⇒ 恒报 boundary_too_late。
    """
    m = (d.get("swarm_results") or {}).get("gex_regime_mod")
    return isinstance(m, dict) and m.get("applied") is False


def _marker_buzz_momentum_as_of(d: dict) -> bool:
    """v0.45.340：Buzz 情绪动量改按扫描日回看归档后，`sentiment_momentum` 带 `as_of_source` 键。

    认「键存在」而不是某个取值：`as_of_source` 是本版新加的（`scan` / `wall_clock` 都是新代码），
    此前的 `sentiment_momentum` 一律没有这个键（推送前生产归档 899/899 实测）。
    """
    b = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("BuzzBeeWhisper")
    sm = ((b or {}).get("details") or {}).get("sentiment_momentum") if isinstance(b, dict) else None
    return isinstance(sm, dict) and "as_of_source" in sm


def _marker_buzz_news_primary_massive(d: dict) -> bool:
    """v0.45.445：Buzz details 带 `news_primary == "massive"`。

    新代码每次都写（主源失败降级到 Yahoo 时照写——与 `news_source` 不同，后者记的是实际来源）；
    此前的 details 没有这个键。只认取值 "massive"：回滚到 AV 的配置写的是 "alpha_vantage"，那是另一回事、要另登边界。
    """
    b = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("BuzzBeeWhisper")
    det = (b or {}).get("details") if isinstance(b, dict) else None
    return isinstance(det, dict) and det.get("news_primary") == "massive"


def _marker_oracle_gex_signal_neutralized(d: dict) -> bool:
    """v0.45.349：OracleBee 的 `details.gex_signal_in_score` 为字面量 `False`（成功与 error 兜底两条路径都写）。

    只认 `is False`，同 `_marker_gex_modifier_not_applied`：此前的记录**没有**这个键（当时 gex_signal 进分，
    推送前生产归档 902/902 份实测），把「缺键」当印记 ⇒ 全部旧归档被认成新口径、恒报 boundary_too_late。
    `True` 也不算：新代码从不写 True，出现 True 只能是有人把通道接回去了，更不是「已中性化」。
    """
    o = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("OracleBeeEcho")
    det = o.get("details") if isinstance(o, dict) else None
    return isinstance(det, dict) and det.get("gex_signal_in_score") is False


def _marker_guard_vix_feed(d: dict) -> bool:
    """v0.45.357：GuardBee 宏观细节（归档键名 `vix_term_structure`）带 `vix_feed` 键。

    认「键存在」而不是某个取值（同 v0.45.340）：Guard 在三种情形下都写这个键——CBOE 当日报价、
    CSV 兜底、宏观整个取不到（值为 None）；此前的归档一律没有（推送前生产归档 959/959 实测）。
    """
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    vt = det.get("vix_term_structure") if isinstance(det, dict) else None
    # v0.45.373：补跑行不算证据（见 `_marker_guard_macro_as_of_mode`）；缺 `macro_as_of_mode` 键的
    # v0.45.357 时代归档照旧认（那时补跑与实时同形、也没有这个键）。
    return isinstance(vt, dict) and "vix_feed" in vt and vt.get("macro_as_of_mode") != "backfill"


def _marker_guard_macro_as_of_mode(d: dict) -> bool:
    """v0.45.366：GuardBee 宏观细节（归档键名 `vix_term_structure`）带 `macro_as_of_mode` 键。

    认「键存在」（同 v0.45.340/357）：Guard 在实时（`realtime`）与补跑（`backfill`）两种口径下都写、
    宏观整个取不到时也写；此前的归档一律没有。⚠️ 两种口径都写是刻意的——本条只改补跑，
    只在补跑行写的印记会让每份实时归档都被判「边界之后无印记」（见 `_COHORT_HISTORY` 本条原因）。

    ⚠️ **但只有实时行才算证据（v0.45.373 二次检查补）**：补跑行按目标日 D 落盘，D 的日期不代表代码
    何时上线。部署后补跑一份早于边界的日期（如 09-25）带着同一个键 ⇒ `marker_first_seen` 被拉到 09-25
    ⇒ 假 `boundary_too_late` 报警（离线复现；v0.45.357 的 `vix_feed` 印记同形）。
    v0.45.366 写「两种口径都写……是充分条件」漏了这一头。
    """
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    vt = det.get("vix_term_structure") if isinstance(det, dict) else None
    return isinstance(vt, dict) and "macro_as_of_mode" in vt and vt["macro_as_of_mode"] != "backfill"


def _oracle_row_is_new_code(d: dict) -> bool:
    """这行是 v0.45.369 之后的代码写的吗：OracleBee `details.options_dq_from_agent` 为字面量 `True`
    （成功 / 异常兜底 / 无效 ticker / 日报合成回退都写）。只认 `is True`：此前的记录**没有**这个键
    （同 `_marker_oracle_gex_signal_neutralized` 的理由）。**不看**实时 / 补跑——那是日期证据的问题，见下一个函数。"""
    o = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("OracleBeeEcho")
    det = o.get("details") if isinstance(o, dict) else None
    return isinstance(det, dict) and det.get("options_dq_from_agent") is True


def _is_backfill_row(d: dict) -> bool:
    """这行是补跑（`--date D`）产的吗：Guard 宏观细节 `macro_as_of_mode == "backfill"`（v0.45.366 起两种口径都写）。
    只认**显式** backfill，缺键照实时算（同 v0.45.373 对 357 时代归档的处理）。

    v0.45.658：Guard 出错的行（新代码起也写世代印记，`guard_bee._with_generation_marks`）没有宏观细节，口径写在 details **顶层**
    的 `macro_as_of_mode`——同样认，否则新代码补跑时出错的那一行会被当成实时行、把印记首见日拉早。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    if not isinstance(det, dict):
        return False
    vt = det.get("vix_term_structure")
    return (isinstance(vt, dict) and vt.get("macro_as_of_mode") == "backfill") or det.get("macro_as_of_mode") == "backfill"


def _marker_oracle_options_dq_from_agent(d: dict) -> bool:
    """v0.45.369 的**日期**印记：新代码写的、且是**实时行**。

    ⚠️ 补跑行不算日期证据（v0.45.373 二次检查 v0.45.366 揪出的同一形状）：补跑按目标日 D 落盘，D 不代表代码
    何时上线 —— 部署后补跑一份早于边界的日期会把 `marker_first_seen` 拉到边界之前 ⇒ 假 `boundary_too_late`。
    等价扫描判「这行是不是新代码」用的是 `_oracle_row_is_new_code`（不排补跑：新代码的补跑行同样不是旧口径）。"""
    return _oracle_row_is_new_code(d) and not _is_backfill_row(d)


def _equiv_oracle_chain_available(d: dict) -> bool:
    """v0.45.369 的**等价判据**（见 `_BOUNDARY_EQUIVALENCE`）：这份旧代码记录在本版改动下输出不变吗？

    本版只改 OptionsAgent 返回 `data_quality == "unavailable"`（样本链早退）那一种结果的标签与置信度。
    Oracle details 里的 `data_quality` 不是 `"unavailable"` ⇒ 本版改动在这份记录上是空操作 ⇒ 等价。
    缺 details（Oracle 走异常兜底）两版同一条路 ⇒ 也等价。
    """
    o = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("OracleBeeEcho")
    det = o.get("details") if isinstance(o, dict) else None
    return not (isinstance(det, dict) and det.get("data_quality") == "unavailable")


def _oracle_row_has_hv_gap_marker(d: dict) -> bool:
    """这行是 v0.45.383 之后的代码写的吗：OracleBee `details.hv_gap_checked` 为字面量 `True`
    （成功 / 异常兜底 / 无效 ticker / 日报合成回退都写）。只认 `is True`：此前的记录**没有**这个键。
    **不看**实时 / 补跑——那是日期证据的问题，见 `_marker_oracle_hv_gap_checked`。"""
    o = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("OracleBeeEcho")
    det = o.get("details") if isinstance(o, dict) else None
    return isinstance(det, dict) and det.get("hv_gap_checked") is True


def _marker_oracle_hv_gap_checked(d: dict) -> bool:
    """v0.45.383 的**日期**印记：新代码写的、且是**实时行**（补跑行不算日期证据，理由同 v0.45.373 对 369 的处理）。"""
    return _oracle_row_has_hv_gap_marker(d) and not _is_backfill_row(d)


#: v0.45.383 等价证据（冻结文件，由 `experiments/hv_gap_equivalence_audit.py` 生成）。代码随发布 ⇒ 锚 `__file__`，
#: 不是生产数据（不随 `ALPHA_HIVE_HOME` 走）。
_HV_GAP_EVIDENCE_PATH = Path(__file__).resolve().parent / "experiments" / "hv_gap_equivalence_20260928.json"
#: 证据里算「新旧代码输出相同」的状态：唯一证明无缺口 / 按天推断（概率推断，见审计脚本）/ 新代码是空操作（非 hv_proxy 口径）
_HV_GAP_EQUIV_STATUSES = frozenset({"verified", "day_level_inference", "not_applicable"})


def _load_hv_gap_evidence() -> Dict[str, Dict[str, str]]:
    """{日期: {标的: 状态}}。读不出 / 结构不对 ⇒ 空（**证不出等价就不算等价**）。每次现读——文件很小，且不缓存
    就不会有「测试改了路径却读到旧缓存」的问题。"""
    try:
        with open(_HV_GAP_EVIDENCE_PATH, encoding="utf-8") as fh:
            doc = json.load(fh)
        return {day: {t: v.get("status") for t, v in (rec.get("tickers") or {}).items()}
                for day, rec in (doc.get("days") or {}).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _equiv_hv_gap_free(d: dict) -> bool:
    """v0.45.383 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？= 那天那只标的的日线没有缺口。

    旧代码不记日期，记录本身回答不了 ⇒ 判据读**冻结的外部证据**，按（日期，标的）查；
    `_equivalence_scan` 把日期与标的放在 `_date` / `_ticker` 里传进来。缺这两个键或证据里没有 ⇒ False。"""
    day, tk = d.get("_date"), d.get("_ticker")
    if not day or not tk:
        return False
    return _load_hv_gap_evidence().get(day, {}).get(tk) in _HV_GAP_EQUIV_STATUSES


def _oracle_row_has_td_session_marker(d: dict) -> bool:
    """这行是 v0.45.423 之后的代码写的吗：OracleBee `details.td_session_aware` 为字面量 `True`
    （每条返回路径都写，同 `hv_gap_checked`）。只认 `is True`：此前的记录没有这个键。不看实时 / 补跑。"""
    o = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("OracleBeeEcho")
    det = o.get("details") if isinstance(o, dict) else None
    return isinstance(det, dict) and det.get("td_session_aware") is True


def _marker_oracle_td_session_aware(d: dict) -> bool:
    """v0.45.423 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _oracle_row_has_td_session_marker(d) and not _is_backfill_row(d)


def _finite_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _equiv_td_session_bar(d: dict) -> bool:
    """v0.45.423 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？

    本版把 `twelve_data._drop_forming_bar` 改成按交易所收盘判当日那根（收完照收；此前收盘后也丢）。
    进评分的只有两条 Twelve Data 兜底路径，两条都要证明没走到（或走到了也不会变）：
      ① 成交量回落（`data_pipeline._fill_volume_from_twelvedata`）只在 yfinance 日线**抛错**时走；那条路不算
         `volatility_20d`。四处给 `volatility_20d` 赋值的地方都在 yfinance `hist` 同一块里、与 `volume_ratio` 同源
         ⇒ BuzzBee `details.volatility_20d` 是有限数 ⇒ 这只票的 volume_ratio 来自 yfinance ⇒ 本版不改它。
      ② 日线缺口第二源（`options_analyzer._fill_gaps_from_second_source`）：本版只让「下一根正好是当日那根」
         的缺口变得补得上。Oracle `details.hv_gap` 为空，或其中每个缺口都已在 `hv_gap_filled` 里 ⇒ 不变。
         `hv_gap_checked` 之前的记录（v0.45.383 首跑前）没有这两个字段 ⇒ 读 383 的冻结证据（该日该票日线无缺口）；
         有 `hv_gap` 没有 `hv_gap_filled`（387 之前，生产上是 09-29）⇒ 那版还没有第二源补缺口，`hv_gap` 为空才算等价。
    证不出就不算等价（举证责任在放宽一侧）。2026-10-08 实测：09-28~10-07 共 240 对（日期，标的）全部等价。"""
    sr = d.get("swarm_results") or {}
    det = sr.get("agent_details") or {}
    buzz = (det.get("BuzzBeeWhisper") or {}).get("details") if isinstance(det.get("BuzzBeeWhisper"), dict) else None
    if not (isinstance(buzz, dict) and _finite_number(buzz.get("volatility_20d"))):
        return False
    o = det.get("OracleBeeEcho")
    ora = o.get("details") if isinstance(o, dict) else None
    if isinstance(ora, dict) and ora.get("hv_gap_checked") is True:
        gaps = ora.get("hv_gap")
        if not isinstance(gaps, list):
            return False
        if "hv_gap_filled" not in ora:
            # v0.45.383 ~ v0.45.386 的代码（生产上只有 09-29）：Twelve Data 第二源补缺口与 `hv_gap_filled` 是同一个提交
            #（4bca556d / v0.45.387）加的，那时还没有这条路 ⇒ 只有「没有缺口」才证得出本版改动碰不到它
            return not gaps
        filled = ora.get("hv_gap_filled")
        return isinstance(filled, list) and all(g in filled for g in gaps)
    return _equiv_hv_gap_free(d)


def _scout_row_has_consensus_marker(d: dict) -> bool:
    """这行是 v0.45.441 之后的代码写的吗：ScoutBeeNova `details.consensus_in_score` 为字面量 `False`
    （`ScoutBeeNova.analyze` 外壳对每条返回路径都写；日报合成回退另写）。只认 `is False`：此前的记录没有这个键。"""
    o = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("ScoutBeeNova")
    det = o.get("details") if isinstance(o, dict) else None
    return isinstance(det, dict) and det.get("consensus_in_score") is False


def _marker_rival_ml_adjustment_retired(d: dict) -> bool:
    """v0.45.538 的**日期**印记：蒸馏结果的 `ml_auxiliary_in_score` 为字面量 `False`，且是实时行。

    v0.45.548 更正：初版用「有 `final_score` 却没有 `ml_adjustment` 键」当印记 —— 正是
    `_marker_oracle_gex_signal_neutralized` docstring 记过的「把缺键当印记」那个坑：生产归档里
    `analysis-NVDA-ml-2026-03-12.json` 是早期格式（有 `final_score`、从来就没有 `ml_adjustment`），
    被认成新口径 ⇒ `cohort_boundary_evidence("v0.45.538")` 报 `boundary_too_late`、首见日 03-12（1142 份实测）。
    改成新代码**正面**写的键；只认 `is False`（新代码从不写 True，出现 True 只能是有人把它接回去了）。"""
    sr = d.get("swarm_results")
    return (isinstance(sr, dict) and sr.get("ml_auxiliary_in_score") is False
            and not _is_backfill_row(d))


def _marker_scout_consensus_excluded(d: dict) -> bool:
    """v0.45.441 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383 / 423）。"""
    return _scout_row_has_consensus_marker(d) and not _is_backfill_row(d)


def _marker_queen_ml_shadow(d: dict) -> bool:
    """v0.45.537 的**日期**印记：蒸馏结果带 `ml_weight_adjustments_shadow` 键（新代码每只标的都写，
    没有模型时写 {}；此前的记录没有这个键），且是实时行（补跑行不算日期证据，同 v0.45.441）。"""
    sr = d.get("swarm_results")
    return isinstance(sr, dict) and "ml_weight_adjustments_shadow" in sr and not _is_backfill_row(d)


def _buzz_row_has_volatility_dq_marker(d: dict) -> bool:
    """这行是 v0.45.559 之后的代码写的吗：BuzzBee `details.volatility_dq_from_value` 为字面量 `True`
    （成功路径与日报合成回退都写；Buzz 走异常兜底时没有 details，等价判据接住）。只认 `is True`：此前的记录没有这个键。
    不看实时 / 补跑——那是日期证据的问题，见 `_marker_buzz_volatility_dq_from_value`。"""
    b = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("BuzzBeeWhisper")
    det = b.get("details") if isinstance(b, dict) else None
    return isinstance(det, dict) and det.get("volatility_dq_from_value") is True


def _marker_buzz_volatility_dq_from_value(d: dict) -> bool:
    """v0.45.559 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.441 / 537）。"""
    return _buzz_row_has_volatility_dq_marker(d) and not _is_backfill_row(d)


def _equiv_buzz_volatility_present(d: dict) -> bool:
    """v0.45.559 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？

    本版只改 `volatility_20d is None` 那一种情形下 BuzzBee 的 `data_quality["volatility"]`（"real" → "unavailable"），
    分 / 方向 / 置信度 / 通道都不变。Buzz details 的 `volatility_20d` 不是 None ⇒ 本版改动在这份记录上是空操作 ⇒ 等价。
    另外三种形状两版走同一条路、都不贴 volatility 标签 ⇒ 也等价：
      · Buzz 带 `error`（`make_error_result` 的 data_quality 是 {"source": "error", …}；无效 ticker 同理）。⚠️ 认 `error`
        而不是「没有 details」：Queen 存 agent_details 时写的是 `r.get("details") or {}` ⇒ 出错的 Buzz 在归档里是
        `details == {}`、永远「有 details」（二次检查实测；初版按「没有 details」判，出错行会被误判成不等价 ⇒ 误报
        boundary_too_early——新代码的出错行也不带印记，部署当天任何一只 Buzz 出错就会红）；
      · 本行没有 Buzz（Queen 没拿到它的结果）；
      · Buzz 没有 details（日报合成回退的旧记录：不经 Queen、不贴 DQ）。
    有 details、没有 `error`、却没有 `volatility_20d` 键 ⇒ 证不出（举证责任在放宽一侧）。
    判据与代码同一个条件（`is not None`，不是「有限数」）：NaN 在两版里都标 real。"""
    b = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("BuzzBeeWhisper")
    if not isinstance(b, dict) or b.get("error"):
        return True
    det = b.get("details")
    if not isinstance(det, dict):
        return True
    return "volatility_20d" in det and det["volatility_20d"] is not None


def _bear_row_has_options_dq_marker(d: dict) -> bool:
    """这行是 v0.45.639 之后的代码写的吗：BearBee `details.options_dq_from_oracle` 为字面量 `True`
    （成功路径与日报合成回退都写；Bear 走异常兜底时 details 是 `{}`，等价判据接住）。只认 `is True`：此前的记录没有这个键。"""
    b = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("BearBeeContrarian")
    det = b.get("details") if isinstance(b, dict) else None
    return isinstance(det, dict) and det.get("options_dq_from_oracle") is True


def _marker_bear_options_dq_from_oracle(d: dict) -> bool:
    """v0.45.639 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.559）。"""
    return _bear_row_has_options_dq_marker(d) and not _is_backfill_row(d)


def _equiv_bear_options_dq(d: dict) -> bool:
    """v0.45.639 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？

    本版只改 BearBee 的 `data_sources["options"]`（= data_quality.options）：读到 Oracle 板上条目 ⇒ 照抄 Oracle 的判定（旧：一律 real）；
    回落分支 ⇒ 样本链早退记 unavailable（旧：options_api）。分 / 方向不变；变的是 Queen 的 data_real_pct 与 Bear 自己的 confidence。
      · Oracle 的 `data_quality.options` 是 "real" ⇒ 读板路径新旧都是 real；回落路径同一进程取的是同一条链（取到了）⇒ 新旧都是 options_api ⇒ 等价；
      · Bear 带 `error`（`make_error_result` 的 data_quality 是 {"source": "error", …}，归档里 details 是 `{}`——v0.45.567 的教训：认 error，
        别认「没有 details」）、或本行没有 Bear ⇒ 两版同一条路 ⇒ 等价；
      · 其余（Oracle 降级 / 缺 Oracle 标签）⇒ 证不出（举证责任在放宽一侧）。"""
    sr = d.get("swarm_results") or {}
    b = (sr.get("agent_details") or {}).get("BearBeeContrarian")
    if not isinstance(b, dict) or b.get("error"):
        return True
    return ((sr.get("data_quality") or {}).get("OracleBeeEcho") or {}).get("options") == "real"


def _guard_row_has_event_rows_marker(d: dict) -> bool:
    """这行是 v0.45.652 之后的代码写的吗：GuardBeeSentinel `details.macro_event_rows_checked` 为字面量 `True`
    （成功路径无条件写；Guard 走异常兜底时 details 是 `{}`，等价判据接住）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("macro_event_rows_checked") is True


def _marker_guard_macro_event_rows(d: dict) -> bool:
    """v0.45.652 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_event_rows_marker(d) and not _is_backfill_row(d)


_MACRO_ROTATION_EVIDENCE_PATH = (Path(__file__).resolve().parent / "experiments"
                                 / "macro_rotation_equivalence_20261019.json")
#: 证据里算「新旧代码输出相同」的状态：轮动表 11 只齐全且预取包全覆盖 / 整轮 yfinance 0 次成功响应（没有日线到手就没有空行）
_MACRO_ROTATION_EQUIV_STATUSES = frozenset({"equivalent", "equivalent_no_yfinance_data"})


def _load_macro_rotation_evidence() -> Dict[str, str]:
    """{日期: 状态}。读不出 / 结构不对 ⇒ 空（**证不出等价就不算等价**）。每次现读（同 `_load_hv_gap_evidence`）。"""
    try:
        with open(_MACRO_ROTATION_EVIDENCE_PATH, encoding="utf-8") as fh:
            doc = json.load(fh)
        return {day: rec.get("status") for day, rec in (doc.get("days") or {}).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _equiv_macro_event_rows(d: dict) -> bool:
    """v0.45.652 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？

    本版把行情三字段以外的 yfinance 日线读者收进 `yf_daily`（取到即去掉公司行动空行）。进评分的只有两条，都要证明碰不到：
      ① 板块轮动（Guard 宏观票）：新代码只在「首行空行让 ETF 被丢」的日子改输出；11 只 SPDR 同日除息 ⇒ 一漏就是整表空。
         当天轮动表 11 只齐全 ⇒ 没有 ETF 被丢 ⇒ 不变；
      ② Rival 直连回退：只在预取包缺票时走，且只有末行空行会变 ⇒ 当天每轮预取包全覆盖 ⇒ 不变。
    旧代码的逐票记录里没有「轮动表几只」——只在当天报告里 ⇒ 读**冻结的外部证据**（`experiments/macro_rotation_equivalence_audit.py`
    生成），按 `_date` 查：状态 `equivalent`，或 `equivalent_no_yfinance_data`（当天整轮 yfinance 0 次成功响应——`yf_gate`
    计数 `calls == rate_limited`，没有日线到手就不可能有空行；10-26 限流故障日即此）⇒ True。Guard 与 Rival 都不在本行 / 都出错 ⇒ 两版同一条路 ⇒ True。
    其余 ⇒ False（举证责任在放宽一侧）。HV（Oracle）首行 / 末行都逐位不变，不需要证据（`tests/test_yf_daily.py` 对拍）。"""
    agents = (d.get("swarm_results") or {}).get("agent_details") or {}
    touched = [agents.get(k) for k in ("GuardBeeSentinel", "RivalBeeVanguard")]
    if all(not isinstance(a, dict) or a.get("error") for a in touched):
        return True
    return _load_macro_rotation_evidence().get(d.get("_date")) in _MACRO_ROTATION_EQUIV_STATUSES


#: 「宏观来源含 treasury」只说明**某个**期限出自财政部（`fred_macro._compose_data_source` 看任一字段；`treasury_yields._parse`
#: 保留缺期限的行），证明不了 10Y（v0.45.654）/ 2Y（v0.45.660）就是财政部的——Guard 的归档里没有逐字段来源。
#: v0.45.660 二次检查（独立审查揪出）：这几天 2026-10-27 只读逐日核过——当天日报 `macro_context.field_sources` 的 TNX 与 TWO
#: 都是 `treasury_gov@当天`，且 30 行 Guard 的 `macro_data_source` 与日报一字不差。别的日子 ⇒ 证不出（不扩这个表就不放宽）。
_TREASURY_FULL_CURVE_DAYS = frozenset({"2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"})


def _treasury_curve_proven(d: dict, src: str) -> bool:
    """来源含 treasury **且**这一天在 `_TREASURY_FULL_CURVE_DAYS` 里（10Y / 2Y 逐期限核过是财政部的）。"""
    return "treasury" in src.split("@")[0].split("+") and d.get("_date") in _TREASURY_FULL_CURVE_DAYS
def _guard_row_has_download_marker(d: dict) -> bool:
    """这行是 v0.45.658 之后的代码写的吗：GuardBeeSentinel `details.yf_daily_download_checked` 为字面量 `True`。
    成功路径无条件写，**出错路径也写**（`guard_bee._with_generation_marks`——652 二次检查 #3：只写在成功路径时，新代码出错的
    那一行在等价扫描里被当成旧代码、去查只覆盖旧代码日子的证据 ⇒ 假「边界写早了」）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("yf_daily_download_checked") is True


def _marker_guard_yf_download(d: dict) -> bool:
    """v0.45.658 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_download_marker(d) and not _is_backfill_row(d)


_YF_DOWNLOAD_EVIDENCE_PATH = (Path(__file__).resolve().parent / "experiments"
                              / "yf_daily_download_equivalence_20261019.json")
#: 证据里算「新旧代码输出相同」的状态：读者宇宙里当天没有任何公司行动 / 有的那几只扫描记下的现价就是 D 的收盘（D 那根在）
_YF_DOWNLOAD_EQUIV_STATUSES = frozenset({"equivalent", "equivalent_bar_present"})


def _load_yf_download_evidence() -> Dict[str, str]:
    """{日期: 状态}。读不出 / 结构不对 ⇒ 空（**证不出等价就不算等价**）。每次现读。"""
    try:
        with open(_YF_DOWNLOAD_EVIDENCE_PATH, encoding="utf-8") as fh:
            doc = json.load(fh)
        return {day: rec.get("status") for day, rec in (doc.get("days") or {}).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _equiv_yf_download(d: dict) -> bool:
    """v0.45.658 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？

    按日期用的读者（ignore）拿到的帧与改前逐位相同（`yf_daily.download` 还原成 actions=False 的形状，真 yfinance 代码路径对拍）；
    只有末行策略 refuse 的读者在「最近一场已收盘的 K 线缺了」时改口：预取包 / 收盘价面板（Rival 技术面、Scout 相对强度）、
    市场政体均线（Guard）、供应链（Scout）。收盘后扫描里「最近一场缺了」要求某只标的在扫描日 D 有公司行动而 D 那根缺 ⇒
    读**冻结的外部证据**（`experiments/yf_daily_download_equivalence_audit.py`：事件日历 + 扫描记下的现价），按 `_date` 查：
    `equivalent` / `equivalent_bar_present` ⇒ True。Guard、Rival、Scout 都不在本行 / 都出错 ⇒ 两版同一条路 ⇒ True。
    其余 ⇒ False（举证责任在放宽一侧）。"""
    agents = (d.get("swarm_results") or {}).get("agent_details") or {}
    touched = [agents.get(k) for k in ("GuardBeeSentinel", "RivalBeeVanguard", "ScoutBeeNova")]
    if all(not isinstance(a, dict) or a.get("error") for a in touched):
        return True
    return _load_yf_download_evidence().get(d.get("_date")) in _YF_DOWNLOAD_EQUIV_STATUSES


def _guard_row_has_quote_dates_marker(d: dict) -> bool:
    """这行是 v0.45.654 之后的代码写的吗：GuardBeeSentinel `details.macro_quote_dates_checked` 为字面量 `True`
    （成功路径无条件写；与 652 的 `macro_event_rows_checked` 是两个键）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("macro_quote_dates_checked") is True


def _marker_guard_macro_quote_dates(d: dict) -> bool:
    """v0.45.654 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_quote_dates_marker(d) and not _is_backfill_row(d)


def _equiv_macro_quote_dates(d: dict) -> bool:
    """v0.45.654 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？逐行判，不需要冻结证据。

    本版两处：① 补跑口径宏观报价末根须是 D（实时行碰不到）；② 收益率曲线只用观测到的 10Y（缺 TNX 才变，整份降级的路径本就不算曲线）。
      · Guard 不在本行 / 出错 ⇒ 两版同一条路 ⇒ True（认 `error`，不认「没有 details」——v0.45.567 的教训）；
      · 宏观细节（归档键名 `vix_term_structure`）读不出 ⇒ 证不出 ⇒ False；
      · 补跑行 ⇒ False：① 可能生效，而记录里没有各符号的末根日期；
      · 实时行、`macro_data_source == "fallback"` ⇒ True（整份 / 部分降级路径不调 `_set_curve`）；
      · 实时行、来源含 `treasury` **且这天 10Y 逐期限核过是财政部的**（`_treasury_curve_proven`）⇒ True：10Y 是观测值 ⇒ ② 是空操作；
        （v0.45.660 二次检查前只看「来源含 treasury」——财政部行缺 10Y 时也带这个标签，证不出。）
      · 其余（10Y 走 yfinance 或缺失，记录里分不出）⇒ False（举证责任在放宽一侧）。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    if not isinstance(g, dict) or g.get("error"):
        return True
    vt = (g.get("details") or {}).get("vix_term_structure")
    if not isinstance(vt, dict) or vt.get("macro_as_of_mode") == "backfill":
        return False
    src = vt.get("macro_data_source")
    if not isinstance(src, str):
        return False
    return src == "fallback" or _treasury_curve_proven(d, src)


def _guard_row_has_fred_vintage_marker(d: dict) -> bool:
    """这行是 v0.45.657 之后的代码写的吗：GuardBeeSentinel `details.macro_fred_vintage_checked` 为字面量 `True`
    （成功路径无条件写；与 652 / 654 的键分开）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("macro_fred_vintage_checked") is True


def _marker_guard_fred_vintage(d: dict) -> bool:
    """v0.45.657 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_fred_vintage_marker(d) and not _is_backfill_row(d)


def _equiv_fred_vintage(d: dict) -> bool:
    """v0.45.657 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？逐行判，不需要冻结证据。

    本版只让补跑（`vintage=D`）的 FRED 请求带时点参数；实时口径请求逐字不变。
      · Guard 不在本行 / 出错 ⇒ 两版同一条路 ⇒ True（认 `error`，不认「没有 details」——v0.45.567 的教训）；
      · 宏观细节（归档键名 `vix_term_structure`）读不出 ⇒ 证不出 ⇒ False；
      · `macro_as_of_mode == "realtime"` ⇒ True；
      · 补跑行 ⇒ False：记录里没有 FRED 取数时刻，分不出「运行时最新值」是不是 D 那天的样子；
      · 没有 `macro_as_of_mode`（v0.45.366 之前）或其它值 ⇒ False（举证责任在放宽一侧）。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    if not isinstance(g, dict) or g.get("error"):
        return True
    vt = (g.get("details") or {}).get("vix_term_structure")
    return isinstance(vt, dict) and vt.get("macro_as_of_mode") == "realtime"


def _guard_row_has_fred_isolated_marker(d: dict) -> bool:
    """这行是 v0.45.660 之后的代码写的吗：GuardBeeSentinel `details.macro_fred_series_isolated` 为字面量 `True`
    （成功路径无条件写；与 652 / 654 / 657 的键分开）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("macro_fred_series_isolated") is True


def _marker_guard_fred_isolated(d: dict) -> bool:
    """v0.45.660 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_fred_isolated_marker(d) and not _is_backfill_row(d)


def _equiv_fred_series_isolated(d: dict) -> bool:
    """v0.45.660 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？逐行判，不需要冻结证据。

    本版只在「旧代码某个 FRED 值解析失败、整段落空」时改输出；经 Guard 的只有 2Y（经曲线）。
      · Guard 不在本行 / 出错 ⇒ 两版同一条路 ⇒ True（认 `error`，不认「没有 details」——v0.45.567 的教训）；
      · 宏观细节（归档键名 `vix_term_structure`）读不出 / 没有来源 ⇒ 证不出 ⇒ False；
      · 来源是 `fallback` ⇒ True（整份降级的路径不取 FRED、不算曲线）；
      · 来源含 `treasury` **且这天 2Y 逐期限核过是财政部的**（`_treasury_curve_proven`）⇒ True：FRED 的 2Y 不覆盖财政部的
        （`_fetch_macro_data`）⇒ FRED 怎么变都到不了 Guard。补跑行同样成立（不排补跑）。只看「来源含 treasury」不够：财政部行缺 2Y 时也带这个标签；
      · 其余 ⇒ False（举证责任在放宽一侧）。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    if not isinstance(g, dict) or g.get("error"):
        return True
    vt = (g.get("details") or {}).get("vix_term_structure")
    src = vt.get("macro_data_source") if isinstance(vt, dict) else None
    if not isinstance(src, str):
        return False
    return src == "fallback" or _treasury_curve_proven(d, src)


_MACRO_BARS_DATED_EVIDENCE_PATH = (Path(__file__).resolve().parent / "experiments"
                                  / "macro_bars_dated_equivalence_20261019.json")
#: 证据里算「新旧代码输出相同」的状态：11 只板块涨跌存档 = 按日期重算且冷热相同 / 轮动表为空且整轮 yfinance 0 次成功响应
#: （两者都要求黄金 Finnhub、10Y 当天财政部、VIX CBOE、实时口径）
_MACRO_BARS_DATED_EQUIV_STATUSES = frozenset({"equivalent", "equivalent_no_yfinance_data"})


def _load_macro_bars_dated_evidence() -> Dict[str, dict]:
    """{日期: 证据记录}。读不出 / 结构不对 ⇒ 空（**证不出等价就不算等价**）。每次现读。"""
    try:
        with open(_MACRO_BARS_DATED_EVIDENCE_PATH, encoding="utf-8") as fh:
            doc = json.load(fh)
        return {day: rec for day, rec in (doc.get("days") or {}).items() if isinstance(rec, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def _guard_row_has_bars_dated_marker(d: dict) -> bool:
    """这行是 v0.45.663 之后的代码写的吗：GuardBeeSentinel `details.macro_bars_dated_checked` 为字面量 `True`
    （成功与出错路径都写，`guard_bee.GENERATION_MARKS`）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("macro_bars_dated_checked") is True


def _marker_guard_bars_dated(d: dict) -> bool:
    """v0.45.663 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_bars_dated_marker(d) and not _is_backfill_row(d)


def _equiv_macro_bars_dated(d: dict) -> bool:
    """v0.45.663 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？

    本版改了 `fred_macro` 读 Yahoo 日线的方式（按日期配对）与缺值的写法（不顶数）。经 Guard 的三样：板块冷热三只、黄金趋势、曲线的 10Y。
    旧代码的逐票记录里没有「每根日线是哪天的」⇒ 读**冻结的外部证据**（`experiments/macro_bars_dated_equivalence_audit.py`），按 `_date` 查：
      · Guard 不在本行 / 出错 ⇒ 两版同一条路 ⇒ True（认 `error`，不认「没有 details」——v0.45.567 的教训）；
      · 宏观细节（归档键名 `vix_term_structure`）读不出 / 不是实时行 / VIX 不是 CBOE ⇒ 证不出 ⇒ False
        （补跑行的宏观报价走 Yahoo，记录里没有各符号的日期）；
      · 本行的宏观来源与当天日报不一致（证据记下的 `data_source`）⇒ False：不是证据核过的那一份宏观；
      · 证据状态 `equivalent` / `equivalent_no_yfinance_data` ⇒ True；其余 ⇒ False（举证责任在放宽一侧）。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    if not isinstance(g, dict) or g.get("error"):
        return True
    vt = (g.get("details") or {}).get("vix_term_structure")
    if not isinstance(vt, dict) or vt.get("macro_as_of_mode") != "realtime" or vt.get("vix_source") != "cboe":
        return False
    rec = _load_macro_bars_dated_evidence().get(d.get("_date")) or {}
    return (rec.get("status") in _MACRO_BARS_DATED_EQUIV_STATUSES
            and isinstance(rec.get("data_source"), str) and vt.get("macro_data_source") == rec["data_source"])


def _guard_row_has_single_path_marker(d: dict) -> bool:
    """这行是 v0.45.669 之后的代码写的吗：GuardBeeSentinel `details.macro_single_path_checked` 为字面量 `True`
    （成功与出错路径都写，`guard_bee.GENERATION_MARKS`）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("macro_single_path_checked") is True


def _marker_guard_single_path(d: dict) -> bool:
    """v0.45.669 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_single_path_marker(d) and not _is_backfill_row(d)


def _equiv_macro_single_path(d: dict) -> bool:
    """v0.45.669 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？逐行判，不需要冻结证据。

    本版只改「报价一项都没取到」那条提前返回（旧：兜底字典，不取板块轮动与 FRED；新：照常走同一条路径）。
      · Guard 不在本行 / 出错 ⇒ 两版同一条路 ⇒ True（认 `error`，不认「没有 details」——v0.45.567 的教训）；
      · 宏观细节（归档键名 `vix_term_structure`）读不出 / 没有来源 ⇒ 证不出 ⇒ False；
      · 来源是 `fallback` ⇒ False：旧代码走了提前返回（或取数出错的整份出口，记录里分不出）——新代码会去取板块轮动，票可能不同；
      · 其余来源（至少一项报价取到了）⇒ True：旧代码走的就是合并后的那条路径；本版在那条路径上只改了
        「没有 VIX」（20.0 ⇒ None，`vix_source=fallback` 时 Guard 本就不计票）与只展示的宏观分。补跑行同样成立（不排补跑）。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    if not isinstance(g, dict) or g.get("error"):
        return True
    vt = (g.get("details") or {}).get("vix_term_structure")
    src = vt.get("macro_data_source") if isinstance(vt, dict) else None
    return isinstance(src, str) and src != "fallback"


def _guard_row_has_scan_snapshot_marker(d: dict) -> bool:
    """这行是 v0.45.674 之后的代码写的吗：GuardBeeSentinel `details.macro_scan_snapshot_checked` 为字面量 `True`
    （成功与出错路径都写，`guard_bee.GENERATION_MARKS`）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("macro_scan_snapshot_checked") is True


def _marker_guard_scan_snapshot(d: dict) -> bool:
    """v0.45.674 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_scan_snapshot_marker(d) and not _is_backfill_row(d)


def _guard_row_has_download_serialized_marker(d: dict) -> bool:
    """这行是 v0.45.773 之后的代码写的吗：GuardBeeSentinel `details.yf_download_serialized` 为字面量 `True`
    （成功与出错路径都写，`guard_bee.GENERATION_MARKS`）。只认 `is True`：此前的记录没有这个键。"""
    g = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("GuardBeeSentinel")
    det = g.get("details") if isinstance(g, dict) else None
    return isinstance(det, dict) and det.get("yf_download_serialized") is True


def _marker_guard_download_serialized(d: dict) -> bool:
    """v0.45.773 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.383）。"""
    return _guard_row_has_download_serialized_marker(d) and not _is_backfill_row(d)


#: Guard 归档宏观细节（键名 `vix_term_structure`）里**出自宏观快照**的键——同一份快照 ⇒ 这些值逐个相同。
#: 不含 `vix_term` / `vix_term_source`（另一次独立取数，有自己的锁与文件缓存）、`fomc_days`（日历）。
_MACRO_SNAPSHOT_SIG_KEYS = ("macro_as_of_mode", "macro_ref_date", "macro_data_source", "vix_source", "vix_feed",
                            "vix_as_of", "vix_stale", "vix", "yield_curve", "gold_trend")


def _guard_macro_signature(r) -> tuple:
    """一只票的 Guard 用的是哪一份宏观：`("skip",)` = Guard 不在 / 出错（不读宏观，不参与比较）；
    `("unreadable",)` = 宏观细节读不出；否则 `("sig", <快照键的值>)`。"""
    g = ((r.get("agent_details") or {}).get("GuardBeeSentinel")) if isinstance(r, dict) else None
    if not isinstance(g, dict) or g.get("error"):
        return ("skip",)
    vt = (g.get("details") or {}).get("vix_term_structure")
    if not isinstance(vt, dict):
        return ("unreadable",)
    return ("sig", json.dumps([vt.get(k) for k in _MACRO_SNAPSHOT_SIG_KEYS], sort_keys=True, default=str))


def _equiv_macro_scan_snapshot(d: dict) -> bool:
    """v0.45.674 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？逐行判、读当天全部 Guard 行（`_day`），不需要冻结证据。

    本版只改「同一轮里谁去取宏观」（旧：每个并行线程各取一次、首批标的可能拿到不同的一份；新：扫描开头取一次、全部共用）。
      · Guard 不在本行 / 出错 ⇒ 不读宏观 ⇒ True（认 `error`，不认「没有 details」——v0.45.567 的教训）；
      · 本行宏观细节读不出 / 没有当天全部行（`_day`）⇒ 证不出 ⇒ False；
      · 当天每一行（Guard 在且没出错的）宏观记录都读得出、且是**同一份** ⇒ True：几次并发取数结果相同 ⇒ 单次取数给出的就是它；
      · 当天出现两份以上 / 有一行读不出 ⇒ False（09-29 那种：首批标的拿到另一份，新代码下会和其余标的一样）。
    ⚠️ 判据看不到板块轮动（每行只记自己 ETF 的冷热）；补跑行同样适用（补跑也是 4 个线程各取一次）。"""
    own = _guard_macro_signature(d.get("swarm_results") or {})
    if own[0] == "skip":
        return True
    day = d.get("_day")
    if own[0] != "sig" or not isinstance(day, dict):
        return False
    sigs = {_guard_macro_signature(r) for r in day.values() if isinstance(r, dict)} - {("skip",)}
    return sigs == {own}


def _marker_code_executor_retired(d: dict) -> bool:
    """v0.45.750：CodeExecutorAgent 退役后，`agent_details` 里有 Scout 却没有它。

    缺键当印记只在「旧口径从不缺」时成立：退役前 1268 份带 Scout 的 analysis JSON 全带 CodeExecutorAgent（11-09 实测）。
    要求 Scout 在场，是为了不把「整份 agent_details 缺失 / 残缺」认成新口径。
    """
    ad = (d.get("swarm_results") or {}).get("agent_details")
    return isinstance(ad, dict) and "ScoutBeeNova" in ad and "CodeExecutorAgent" not in ad


def _oracle_row_has_no_fallback_marker(d: dict) -> bool:
    """这行是 v0.45.765 之后的代码写的吗：OracleBee `details.fallback_not_scored` 为字面量 `True`
    （成功 / 期权链不可用的弃权 / 异常兜底 / 无效 ticker / 日报合成回退都写）。只认 `is True`：此前的记录没有这个键。
    **不看**实时 / 补跑——那是日期证据的问题，见 `_marker_oracle_fallback_not_scored`。"""
    o = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("OracleBeeEcho")
    det = o.get("details") if isinstance(o, dict) else None
    return isinstance(det, dict) and det.get("fallback_not_scored") is True


def _marker_oracle_fallback_not_scored(d: dict) -> bool:
    """v0.45.765 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.369 / 383）。"""
    return _oracle_row_has_no_fallback_marker(d) and not _is_backfill_row(d)


def _equiv_oracle_no_fallback_score(d: dict) -> bool:
    """v0.45.765 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？逐行判，不需要冻结证据。

    本版只在两种输入上改输出：① 异常流取不到（`unusual_flow_status.data_source == "fallback"`）⇒ 不再以 5.0 混进融合分；
    ② 期权链取不到（Oracle `data_quality.options` 不是 real）⇒ Oracle 弃权（odds 维缺席、不投票、不上板 ⇒ Bear 走自己的回落）。
      · Oracle 不在本行 / 带 `error` ⇒ 两版同一条异常路径 ⇒ True（认 `error`，不认「没有 details」——v0.45.567 的教训）；
      · 蒸馏结果 `data_quality.OracleBeeEcho.options == "real"` 且 `details.unusual_flow_status` 是 dict、`data_source` 不是
        "fallback"（取到了，或检测器抛异常 ⇒ flow 为空 ⇒ data_source 为 None：旧代码那条本来就只用期权分）⇒ 两处都是空操作 ⇒ True；
      · 其余（期权链降级 / 异常流兜底 / 缺取数状态记录、证不出）⇒ False（举证责任在放宽一侧）。"""
    sr = d.get("swarm_results") or {}
    o = (sr.get("agent_details") or {}).get("OracleBeeEcho")
    if not isinstance(o, dict) or o.get("error"):
        return True
    if ((sr.get("data_quality") or {}).get("OracleBeeEcho") or {}).get("options") != "real":
        return False
    st = (o.get("details") or {}).get("unusual_flow_status")
    return isinstance(st, dict) and st.get("data_source") != "fallback"


#: OracleBee 弃权结果 `error` 的前缀 = `swarm_agents.oracle_bee.OPTIONS_UNAVAILABLE_ERROR`（error 全文是「前缀：标签」）。
#: 抄成字面量而不 import：本模块不依赖 swarm_agents（`tests/test_ic_rerun_fg_budget.py::tree` 只拷少数文件）；
#: 两边相等由 `tests/test_bear_reuses_oracle_abstain.py` 钉住。
_ORACLE_ABSTAIN_ERROR_PREFIX = "期权链不可用，OracleBee 弃权（odds 维缺席，不拿兜底分进综合分）"


def _bear_row_has_no_refetch_marker(d: dict) -> bool:
    """这行是 v0.45.770 之后的代码写的吗：BearBee `details.options_no_refetch_on_oracle_abstain` 为字面量 `True`
    （成功路径与日报合成回退都写；Bear 走异常兜底时 details 是 `{}`，等价判据接住）。只认 `is True`：此前的记录没有这个键。"""
    b = ((d.get("swarm_results") or {}).get("agent_details") or {}).get("BearBeeContrarian")
    det = b.get("details") if isinstance(b, dict) else None
    return isinstance(det, dict) and det.get("options_no_refetch_on_oracle_abstain") is True


def _marker_bear_no_refetch_on_oracle_abstain(d: dict) -> bool:
    """v0.45.770 的**日期**印记：新代码写的、且是实时行（补跑行不算日期证据，同 v0.45.639）。"""
    return _bear_row_has_no_refetch_marker(d) and not _is_backfill_row(d)


def _equiv_bear_no_refetch_on_oracle_abstain(d: dict) -> bool:
    """v0.45.770 的**等价判据**：这份旧代码记录在本版改动下输出不变吗？逐行判，不需要冻结证据。

    本版只在一种输入上改输出：OracleBee 本行弃权（`agent_details.OracleBeeEcho.error` 以弃权前缀开头）⇒ 旧代码 Bear 自取期权链，
    新代码照抄 Oracle 的标签、options_bear 留 0。
      · Bear 带 `error` / 不在本行 ⇒ 两版同一条异常路径 ⇒ True（认 error，不认「没有 details」——v0.45.567 的教训）；
      · Oracle 不在本行 / 没带弃权 error（取到链上板，或在别处出错 ⇒ 不登弃权、Bear 两版都自取）⇒ True。765 之前的代码不会弃权 ⇒ 全真；
      · Oracle 弃权为 unavailable（样本链）且 Bear 记 `data_quality.options == "unavailable"`、`details.options_bear == 0`
        ⇒ 旧代码自取也没取到（样本链 / 抛异常两条路都记 unavailable、不产信号、不产 options_data）⇒ 与照抄相同 ⇒ True；
      · 其余（Oracle 弃权为 fallback ⇒ 新代码记 fallback、旧代码不会；Bear 自取取到了；缺字段证不出）⇒ False（举证责任在放宽一侧）。"""
    sr = d.get("swarm_results") or {}
    ad = sr.get("agent_details") or {}
    b = ad.get("BearBeeContrarian")
    if not isinstance(b, dict) or b.get("error"):
        return True
    o = ad.get("OracleBeeEcho")
    err = o.get("error") if isinstance(o, dict) else None
    if not (isinstance(err, str) and err.startswith(_ORACLE_ABSTAIN_ERROR_PREFIX)):
        return True
    if err != f"{_ORACLE_ABSTAIN_ERROR_PREFIX}：unavailable":
        return False
    bear_dq = ((sr.get("data_quality") or {}).get("BearBeeContrarian") or {}).get("options")
    ob = (b.get("details") or {}).get("options_bear")
    return bear_dq == "unavailable" and isinstance(ob, (int, float)) and not isinstance(ob, bool) and ob == 0


#: 世代边界（按 `_COHORT_HISTORY` 的 version 键）→（印记说明, 判定函数）。
#: 判定函数吃一份 `analysis-*-ml-*.json` 的内容，新口径返回 True。
#: v0.45.334：从「一个写死的印记 + 永远和表中最后一条比」改成按版本查表 —— 旧写法在
#: v0.45.197 之后每追加一条边界就在拿 197 的印记比别人的日期（09-18 边界上实测误报
#: boundary_too_late：印记 09-11 早于 09-18，而那本来就是两件无关的事）。
#: 不是每条边界都留得下印记；没登记的边界 `cohort_boundary_evidence` 如实回 `no_marker`。
_BOUNDARY_MARKERS = {
    "v0.45.197": ("advanced_analysis.dealer_gex.chain_view == \"cboe_full_expiries\"",
                  _marker_gex_full_chain_view),
    "v0.45.334": ("swarm_results.gex_regime_mod.applied is False",
                  _marker_gex_modifier_not_applied),
    "v0.45.340": ("agent_details.BuzzBeeWhisper.details.sentiment_momentum 带 as_of_source 键",
                  _marker_buzz_momentum_as_of),
    "v0.45.349": ("agent_details.OracleBeeEcho.details.gex_signal_in_score is False",
                  _marker_oracle_gex_signal_neutralized),
    "v0.45.357": ("agent_details.GuardBeeSentinel.details.vix_term_structure 带 vix_feed 键",
                  _marker_guard_vix_feed),
    "v0.45.366": ("agent_details.GuardBeeSentinel.details.vix_term_structure 带 macro_as_of_mode 键",
                  _marker_guard_macro_as_of_mode),
    "v0.45.369": ("agent_details.OracleBeeEcho.details.options_dq_from_agent is True",
                  _marker_oracle_options_dq_from_agent),
    "v0.45.383": ("agent_details.OracleBeeEcho.details.hv_gap_checked is True",
                  _marker_oracle_hv_gap_checked),
    "v0.45.423": ("agent_details.OracleBeeEcho.details.td_session_aware is True",
                  _marker_oracle_td_session_aware),
    "v0.45.441": ("agent_details.ScoutBeeNova.details.consensus_in_score is False",
                  _marker_scout_consensus_excluded),
    "v0.45.445": ("agent_details.BuzzBeeWhisper.details.news_primary == \"massive\"",
                  _marker_buzz_news_primary_massive),
    "v0.45.537": ("swarm_results 带 ml_weight_adjustments_shadow 键",
                  _marker_queen_ml_shadow),
    "v0.45.538": ("swarm_results.ml_auxiliary_in_score is False",
                  _marker_rival_ml_adjustment_retired),
    "v0.45.559": ("agent_details.BuzzBeeWhisper.details.volatility_dq_from_value is True",
                  _marker_buzz_volatility_dq_from_value),
    "v0.45.639": ("agent_details.BearBeeContrarian.details.options_dq_from_oracle is True",
                  _marker_bear_options_dq_from_oracle),
    "v0.45.652": ("agent_details.GuardBeeSentinel.details.macro_event_rows_checked is True",
                  _marker_guard_macro_event_rows),
    "v0.45.654": ("agent_details.GuardBeeSentinel.details.macro_quote_dates_checked is True",
                  _marker_guard_macro_quote_dates),
    "v0.45.657": ("agent_details.GuardBeeSentinel.details.macro_fred_vintage_checked is True",
                  _marker_guard_fred_vintage),
    "v0.45.660": ("agent_details.GuardBeeSentinel.details.macro_fred_series_isolated is True",
                  _marker_guard_fred_isolated),
    "v0.45.658": ("agent_details.GuardBeeSentinel.details.yf_daily_download_checked is True",
                  _marker_guard_yf_download),
    "v0.45.663": ("agent_details.GuardBeeSentinel.details.macro_bars_dated_checked is True",
                  _marker_guard_bars_dated),
    "v0.45.669": ("agent_details.GuardBeeSentinel.details.macro_single_path_checked is True",
                  _marker_guard_single_path),
    "v0.45.674": ("agent_details.GuardBeeSentinel.details.macro_scan_snapshot_checked is True",
                  _marker_guard_scan_snapshot),
    "v0.45.750": ("agent_details 有 ScoutBeeNova、没有 CodeExecutorAgent",
                  _marker_code_executor_retired),
    "v0.45.765": ("agent_details.OracleBeeEcho.details.fallback_not_scored is True（实时行）",
                  _marker_oracle_fallback_not_scored),
    "v0.45.770": ("agent_details.BearBeeContrarian.details.options_no_refetch_on_oracle_abstain is True（实时行）",
                  _marker_bear_no_refetch_on_oracle_abstain),
    "v0.45.773": ("agent_details.GuardBeeSentinel.details.yf_download_serialized is True（实时行）",
                  _marker_guard_download_serialized),
}

#: 世代边界 →（等价判据说明, 判定函数）。v0.45.369 起；**只有登记在这里的边界**才放宽下面这一条，
#: 其余边界的判定逐字不变。
#:
#: 用途：改动只在**少数输入**上改变输出时（v0.45.369 只改「期权链取不到」那一种结果），边界日至印记首见日之间
#: 的旧代码记录，若在本条改动下**输出不变**，就不是「边界之后的旧口径样本」——它与新代码的输出评分与标签逐项相同，
#: 混算不引入任何口径差 ⇒ 不算「写早了」。判定函数吃与印记同一形状的 `{"swarm_results": <一只标的的蒸馏结果>}`。
#:
#: 逐只标的核：读**当日全部标的**的 `.swarm_results_<日期>.json`（ML 报告归档只有前 12 只；印记是代码版本的事实、
#: 看 12 只就够，等价却是逐只标的的数据事实，另 18 只里有一只不等价就漏了）。
#:
#: ⚠️ 只放宽「写早了」这一个方向：窗口内出现**不等价**的旧记录 ⇒ 照报 boundary_too_early（新代码没赶上、
#: 又恰好碰上改动生效的输入 ⇒ 真混算了）；印记早于边界（boundary_too_late）不受影响。
#: ⚠️ **不能拿等价判据当印记**：它对历史上绝大多数记录都成立（bug 没触发的日子），当印记用会把全部旧归档
#: 认成新口径 ⇒ 恒报 boundary_too_late。
#: 值：（说明, 等价判据, 「这行是新代码写的」判据）。第三项不排补跑行——日期印记排补跑（见
#: `_marker_oracle_options_dq_from_agent`），但新代码的补跑行同样不是「旧口径样本」，等价扫描里要跳过它。
_BOUNDARY_EQUIVALENCE = {
    "v0.45.369": ("OracleBeeEcho.details.data_quality != \"unavailable\"（期权链取到了 ⇒ 本版改动是空操作）",
                  _equiv_oracle_chain_available, _oracle_row_is_new_code),
    "v0.45.383": ("冻结证据 experiments/hv_gap_equivalence_20260928.json：该（日期，标的）的日线无缺口"
                  "（verified / day_level_inference / not_applicable）",
                  _equiv_hv_gap_free, _oracle_row_has_hv_gap_marker),
    "v0.45.423": ("BuzzBee details.volatility_20d 是有限数（volume_ratio 来自 yfinance、没走 Twelve Data 兜底）且日线缺口"
                  "全补上（Oracle hv_gap ⊆ hv_gap_filled；383 首跑前读其冻结证据）",
                  _equiv_td_session_bar, _oracle_row_has_td_session_marker),
    "v0.45.559": ("BuzzBee details.volatility_20d 不是 None（或 Buzz 出错 / 不在本行 / 没有 details）⇒ 本版改动是空操作",
                  _equiv_buzz_volatility_present, _buzz_row_has_volatility_dq_marker),
    "v0.45.639": ("OracleBeeEcho data_quality.options 是 real（或 Bear 出错 / 不在本行）⇒ 本版改动是空操作",
                  _equiv_bear_options_dq, _bear_row_has_options_dq_marker),
    "v0.45.652": ("冻结证据 experiments/macro_rotation_equivalence_20261019.json：当天板块轮动表 11 只齐全且预取包全覆盖，"
                  "或整轮 yfinance 0 次成功响应（或 Guard 与 Rival 都不在本行 / 都出错）⇒ 本版改动是空操作",
                  _equiv_macro_event_rows, _guard_row_has_event_rows_marker),
    "v0.45.654": ("Guard 出错 / 不在本行，或实时行且宏观来源是 fallback / 含 treasury 且当天 10Y 核过是财政部的（`_TREASURY_FULL_CURVE_DAYS`）⇒ 本版改动是空操作",
                  _equiv_macro_quote_dates, _guard_row_has_quote_dates_marker),
    "v0.45.657": ("Guard 出错 / 不在本行，或实时行（`macro_as_of_mode == \"realtime\"`：FRED 请求逐字不变）⇒ 本版改动是空操作",
                  _equiv_fred_vintage, _guard_row_has_fred_vintage_marker),
    "v0.45.660": ("Guard 出错 / 不在本行，或宏观来源是 fallback / 含 treasury 且当天 2Y 核过是财政部的（`_TREASURY_FULL_CURVE_DAYS`，FRED 到不了 Guard）⇒ 本版改动是空操作",
                  _equiv_fred_series_isolated, _guard_row_has_fred_isolated_marker),
    "v0.45.658": ("冻结证据 experiments/yf_daily_download_equivalence_20261019.json：当天 refuse 读者宇宙里没有公司行动，或有的那几只"
                  "扫描记下的现价就是当天收盘（或 Guard、Rival、Scout 都不在本行 / 都出错）⇒ 本版改动是空操作",
                  _equiv_yf_download, _guard_row_has_download_marker),
    "v0.45.663": ("冻结证据 experiments/macro_bars_dated_equivalence_20261019.json：当天 11 只板块涨跌存档 = 按日期重算且冷热相同"
                  "（或轮动表为空且整轮 yfinance 0 次成功响应），黄金 Finnhub、10Y 当天财政部、VIX CBOE，本行宏观来源与当天日报一致"
                  "（或 Guard 不在本行 / 出错）⇒ 本版改动是空操作",
                  _equiv_macro_bars_dated, _guard_row_has_bars_dated_marker),
    "v0.45.669": ("Guard 出错 / 不在本行，或宏观来源不是 fallback（至少一项报价取到了 ⇒ 旧代码走的就是合并后的那条路径）⇒ 本版改动是空操作",
                  _equiv_macro_single_path, _guard_row_has_single_path_marker),
    "v0.45.674": ("Guard 出错 / 不在本行，或当天全部 Guard 行的宏观记录（快照出的那几个键）读得出且是同一份 ⇒ 本版改动是空操作",
                  _equiv_macro_scan_snapshot, _guard_row_has_scan_snapshot_marker),
    "v0.45.765": ("Oracle 出错 / 不在本行，或 data_quality.options 是 real 且异常流不是兜底（unusual_flow_status.data_source != "
                  "\"fallback\"）⇒ 本版改动是空操作",
                  _equiv_oracle_no_fallback_score, _oracle_row_has_no_fallback_marker),
    "v0.45.770": ("Bear 出错 / 不在本行，或 Oracle 没弃权，或 Oracle 弃权为 unavailable 且 Bear 记 unavailable、options_bear 为 0"
                  "（旧代码自取也没取到）⇒ 本版改动是空操作",
                  _equiv_bear_no_refetch_on_oracle_abstain, _bear_row_has_no_refetch_marker),
}

#: 只挪日期的更正条目 → 它更正的那条（按 `_COHORT_HISTORY` 的 version 键；用法见表头）。
#: 判别器取印记时先查自己、查不到再查被更正的那条 —— 更正不是新改动，印记是同一个。
#: v0.45.438 起有第一条：它更正 v0.45.423 的**口径说明**（日期不动），印记与等价判据沿用 423 的。
_CORRECTS: Dict[str, str] = {"v0.45.438": "v0.45.423"}


def cohort_boundary_evidence(home: Path, version: Optional[str] = None) -> dict:
    """边界日期写对没写对，从**数据**上回答，而不是从意图上。

    有些口径切换在归档里留了可判别的印记（登记在 `_BOUNDARY_MARKERS`），例如 v0.45.197
    之后 `analysis-<TK>-ml-<DATE>.json` 的 `advanced_analysis.dealer_gex.chain_view`
    为 `"cboe_full_expiries"`、v0.45.334 之后 `swarm_results.gex_regime_mod.applied` 为 `False`
    （此前的记录都没有这两个键）。本函数报出**该版本**印记**首次出现**的日期，与
    `_COHORT_HISTORY` 里**同一版本**那条的日期比对。`version` 缺省 = 表中最后一条（当前世代边界，
    与 `assess()` 同一条）；显式版本取最后一条同名条目；`_CORRECTS` 登记的更正条目沿用被更正那条的印记。

    ⚠️ v0.45.334 修：此前写死认 v0.45.197 的印记、却拿表中**最后一条**的日期比 ——
    197 之后再追加任何边界，它就在拿一件事的印记去核另一件事的日期。
    该版本没登记印记 ⇒ `no_marker`（「这条边界从数据上核不了」），
    **不**借别的版本的印记充数，也**不**报成 `no_evidence_yet`（那是「有判据、还没见到」）。
    `version` 不在 `_COHORT_HISTORY` 里是调用方的错，抛 `ValueError`。

    ⚠️ 为什么要有这个：本仓记过同一处栽跟头 —— 此前几条世代边界「核过了」其实
    **零判别力**：世代内 0 条样本时，日期写对和写错的输出一模一样
    （见 auto-memory `alpha-hive-failure-propagation` 的「安全性论证与可观测性是
    同一个事实的两面」）。所以判据必须挂在一个**新旧可区分**的印记上。

    返回 `{"version": 版本, "boundary": 边界日期, "marker": 印记说明或 None,
           "marker_first_seen": 日期或 None,
           "verdict": "matches"|"boundary_too_early"|"boundary_too_late"|"no_evidence_yet"|"no_marker",
           "unmarked_after_boundary": [日期…]}`。
    取不到归档时返回 `no_evidence_yet` —— **不返回 "matches"**，
    「还没有证据」和「证据说对了」必须可区分。
    ⚠️ v0.45.334 起「印记一次都没出现」再分两种：边界日及之后**没有**归档 ⇒ `no_evidence_yet`
    （生产还没跑到）；**已有**读得出的归档、却无一份带印记 ⇒ `boundary_too_early`
    （那几天是旧代码产的，日期列在 `unmarked_after_boundary`）。此前后者也报 `no_evidence_yet`
    ⇒ 推送晚于边界日时，在新代码真跑起来之前没人会红。

    ⚠️ `home` **是必传的，不给默认值**，这是初版的 bug 改出来的：初版默认
    `ALPHAHIVE_DIR`（= 代码所在目录），而归档是**数据**、在生产目录里。
    在 worktree 里跑它永远扫到一个没有归档的目录 ⇒ 恒返回 `no_evidence_yet` ⇒
    **一个永远说「还没证据」的判别器，和没有判别器是一回事** —— 正是本函数
    要防的那种失效。调用方（`main()`）传 `--db` 所在目录，与库同一个安装。
    """
    root = Path(home)
    # 缺省直接取末条的（日期, 版本）—— 与 `assess()` / `cohort_start()` 同一条，不按版本回查。
    # 显式版本取**最后一条**同名条目。v0.45.334 前是 `next(...)`（第一条）配缺省取末条的版本：
    # 两处只要有同名条目就各指一条，判别器拿旧日期比、`assess()` 按新日期切，而且没人会红。
    if version is None:
        boundary, version = _COHORT_HISTORY[-1][0], _COHORT_HISTORY[-1][1]
    else:
        boundary = next((d for d, v, _r in reversed(_COHORT_HISTORY) if v == version), None)
    if boundary is None:
        raise ValueError(f"{version!r} 不在 _COHORT_HISTORY 里")
    # 更正条目（`_CORRECTS`）沿用被更正那条的印记 —— 否则顺延边界之后就再也核不了
    entry = _BOUNDARY_MARKERS.get(version) or _BOUNDARY_MARKERS.get(_CORRECTS.get(version))
    if entry is None:
        return {"version": version, "boundary": boundary, "marker": None,
                "marker_first_seen": None, "verdict": "no_marker", "unmarked_after_boundary": []}
    marker_desc, is_new = entry
    equiv_entry = (_BOUNDARY_EQUIVALENCE.get(version)
                   or _BOUNDARY_EQUIVALENCE.get(_CORRECTS.get(version)))
    first = None
    # 边界日及之后、读得出来却没有印记的归档日期。只在印记**一次都没出现**时用得上：
    # 那时边界之后的归档全是旧代码产的 ⇒ 边界已经写早了，不必等新代码真跑起来才红。
    # （推送晚于边界日正是这个形状：旧写法在推送之前一直报 no_evidence_yet「还没跑到」。）
    unmarked_after = set()
    # v0.45.369：无印记的 ML 归档逐（日期, 标的）记下——只给等价分支用（那边要核这些票在当日 .swarm_results 里被核过）
    unmarked_pairs: Set[tuple] = set()
    try:
        for f in sorted(root.glob("analysis-*-ml-*.json")):
            m = re.search(r"-ml-(\d{4}-\d{2}-\d{2})\.json$", f.name)
            if not m:
                continue
            date = m.group(1)
            if first is not None and date >= first:
                continue
            try:
                with open(f, encoding="utf-8") as fh:
                    d = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(d, dict):
                continue
            if is_new(d):
                first = date if first is None else min(first, date)
            elif date >= boundary:
                unmarked_after.add(date)
                _tk = re.match(r"analysis-(.+)-ml-\d{4}-\d{2}-\d{2}\.json$", f.name)
                unmarked_pairs.add((date, _tk.group(1) if _tk else f.name))
    except OSError:
        first, unmarked_after, unmarked_pairs = None, set(), set()

    equivalent_dates: List[str] = []
    if equiv_entry is not None:
        # v0.45.369：登记了等价判据的边界，窗口 [边界, 印记首见) 内的旧代码记录逐只标的核等价；
        # 只有**不等价**的日子才算「写早了」（见 `_BOUNDARY_EQUIVALENCE`）
        bad, equivalent_dates, examined = _equivalence_scan(root, boundary, first, equiv_entry[2], equiv_entry[1])
        # 旧代码写过 ML 归档、却没在当日可读的 .swarm_results 里被核过的（文件缺 / 空 / 缺这只票）⇒ 证不出等价 ⇒ 不等价。
        # 否则换成等价分支反而丢掉了原分支本来看得见的证据（二次审查 v0.45.369）。
        _missed = {d for d, tk in unmarked_pairs
                   if (first is None or d <= first) and (d, tk) not in examined}
        if _missed:
            bad = sorted(set(bad) | _missed)
            equivalent_dates = [d for d in equivalent_dates if d not in _missed]
        if first is None or first > boundary:
            unmarked_after = set(bad)
            if first is not None:
                verdict = "boundary_too_early" if bad else "matches"
            else:
                verdict = "boundary_too_early" if bad else "no_evidence_yet"
            return {"version": version, "boundary": boundary, "marker": marker_desc,
                    "marker_first_seen": first, "verdict": verdict,
                    "unmarked_after_boundary": sorted(unmarked_after),
                    "equivalence": equiv_entry[0], "equivalent_before_marker": equivalent_dates}

    if first is None:
        # 边界之后已有归档、却一份印记都没有 ⇒ 那几天跑的是旧代码，同属「写早了」
        verdict = "boundary_too_early" if unmarked_after else "no_evidence_yet"
    elif first == boundary:
        verdict = "matches"
    elif first > boundary:
        verdict = "boundary_too_early"      # 边界之后、印记之前的样本是旧口径 ⇒ 会被混算
    else:
        verdict = "boundary_too_late"       # 边界之前就已是新口径 ⇒ 白白丢掉一些新样本
    return {"version": version, "boundary": boundary, "marker": marker_desc,
            "marker_first_seen": first, "verdict": verdict,
            "unmarked_after_boundary": sorted(unmarked_after) if first is None else []}


def _equivalence_scan(root: Path, boundary: str, first: Optional[str], is_new, is_equiv):
    """窗口 [boundary, first]（first 为 None ⇒ 至今）内逐日读 `.swarm_results_<日期>.json`，逐只标的：
    带印记 ⇒ 新代码，跳过；不带印记且 `is_equiv` 为真 ⇒ 等价旧记录；否则 ⇒ 不等价旧记录。

    窗口**含**印记首见那天：那天的文件可能是新代码补跑并进旧代码断链那一轮的合并结果（`save_report` 的
    `merged_swarm.update`），带印记的照样跳过，不花代价。

    返回 `(不等价日期列表, 等价日期列表, 核过的 {(日期, 标的)})`。读不出的文件 / 顶层不是 dict ⇒ 该日记为不等价
    （**证不出等价就不算等价**——这是放宽判定的那一侧，举证责任在「放宽」这边）。
    同一天既有等价又有不等价的票 ⇒ 只算不等价。
    """
    bad, ok, examined = set(), set(), set()
    try:
        files = sorted(root.glob(".swarm_results_*.json"))
    except OSError:
        return [], [], set()
    for f in files:
        m = re.search(r"_(\d{4}-\d{2}-\d{2})\.json$", f.name)
        if not m:
            continue
        date = m.group(1)
        if date < boundary or (first is not None and date > first):
            continue
        try:
            with open(f, encoding="utf-8") as fh:
                sr = json.load(fh)
        except (OSError, json.JSONDecodeError):
            bad.add(date)
            continue
        if not isinstance(sr, dict):
            bad.add(date)
            continue
        for _tk, r in sr.items():
            if not isinstance(r, dict):
                continue
            examined.add((date, _tk))
            # v0.45.383：判据要按（日期，标的）查冻结证据，故一并传入；其余判据只读 swarm_results，忽略这两个键
            # v0.45.674：另带当天全部标的（`_day`）——「同一轮的 Guard 用的是不是同一份宏观」只能跨行判
            wrapped = {"swarm_results": r, "_date": date, "_ticker": _tk, "_day": sr}
            if is_new(wrapped):
                continue
            (ok if is_equiv(wrapped) else bad).add(date)
    return sorted(bad), sorted(ok - bad), examined


#: 三个 `*_forward_status` 返回值里的**私有**键：执行器 `run()` 的结构化结果（按下方白名单截取），
#: 供 `main()` 列 `attention` 用。`main()` 取走它（`_take_detail`），**不进 `--json` / `--out`**——
#: 那两处的 `{status, line}` 形状有测试钉着（`test_*_forward_test.py::TestCarriedByReadiness`）。
#: 为什么不从 `line` 反推：图标是给人看的渲染，H1 锚点的截止日写在 ⏳ 段里，按图标永远报不出来（v0.45.355）。
_DETAIL_KEY = "_detail"
#: 共振 / F&G 两个检验 `run()` 返回值里 `attention` 用得上的键（不含效应量）。
#: `ohlc_window`（v0.45.391 复审 S1，只有 F&G 有）：回放行情窗口的取数计数——只是取数次数与失败标的，
#: 不含价格 / 净值 / 收益；降级时另列 `ic_rerun.fg_exposure_gate_forward.ohlc_window_degraded`。
_FWD_DETAIL_KEYS = ("status", "reason", "stale", "look", "weeks", "next_look_at", "ohlc_window")
#: 维度 IC 协议执行器 `run()` 返回值里 `attention` 用得上的键——刻意**不含** `verdicts` / `descriptive`
#: （结论与效应量只在检视点之后出现，本工具只报「到点了、去跑脚本看」，不转述结论）
#: `input_code_guard` / `buzz_v1_self_proof`（v0.45.556）：H1 两道前提的核对摘要，只有单元名与计数。
#: `buzz_v1_bridge`（v0.45.583）：冻结通道层桥接核对的计数与状态（阶段 4 前只是进度）。
_DIM_DETAIL_KEYS = ("status", "reason", "forward_start", "today", "h1_weeks", "next_look_at",
                    "looks_done", "truncation", "weight_change", "stale", "h1_anchor",
                    "input_code_guard", "buzz_v1_self_proof", "buzz_v1_bridge", "h1_excluded")


def _detail(fres: Dict, keys) -> Dict:
    return {k: fres[k] for k in keys if k in fres}


def resonance_forward_status(home: Path, db: Path, today: Optional[str] = None) -> Dict:
    """顺带承载「共振加成前瞻检验」（v0.45.242）的进度。

    为什么挂在这里：它和本工具是同一种事 —— 到期条件是**数据条件**（攒够合格周），
    不是日期；而本工具已经每周被只读诊断任务调用、摘要行会被原样写进周报。
    另起一个定时任务 = 多一处没人记得的配置。

    ⚠️ 失败**不改变本工具的判定与退出码**，但必须出现在摘要里（「谁会红？」）：
    任何异常都渲染成一行「无法判定」，而不是吞掉。
    `home` 与 `cohort_boundary_evidence` 同理必传 —— 归档是数据，跟着 `--db` 走。
    返回 `{status, line, _detail}`；`_detail` 见 `_DETAIL_KEY`（v0.45.355）。
    """
    try:
        import importlib.util
        path = ALPHAHIVE_DIR / "experiments" / "resonance_boost_forward_test.py"  # 代码锚点
        spec = importlib.util.spec_from_file_location("resonance_boost_forward_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fres = mod.run(home=home, db_path=str(db), today=today)
        return {"status": fres.get("status"), "line": mod.status_line(fres),
                _DETAIL_KEY: _detail(fres, _FWD_DETAIL_KEYS)}
    except Exception as e:  # noqa: BLE001 —— 渲染成可见的一行，不吞
        return {"status": "cannot_judge",
                "line": f"⚠️ 共振加成前瞻检验无法判定：{type(e).__name__}: {e}",
                _DETAIL_KEY: {"status": "cannot_judge", "reason": f"{type(e).__name__}: {e}"}}


def fg_exposure_gate_forward_status(today: Optional[str] = None) -> Dict:
    """顺带承载「F&G 组合层敞口控制门前瞻检验」（v0.45.262）的进度——同
    `resonance_forward_status` 一个道理，到期条件是数据条件不是日期，不另起定时任务。

    ⚠️ 失败**不改变本工具的判定与退出码**，渲染成可见的一行，不吞。
    与 `resonance_forward_status` 不同：这次不需要 `home`/`db` 参数——脚本自己走
    `paper_portfolio.SNAPSHOT_DIR`/`_pheromone_db_path()` 的默认值（同一套 PATHS 体系）。
    """
    try:
        import importlib.util
        path = ALPHAHIVE_DIR / "experiments" / "fg_exposure_gate_forward_test.py"  # 代码锚点
        spec = importlib.util.spec_from_file_location("fg_exposure_gate_forward_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fres = mod.run(today=today)
        return {"status": fres.get("status"), "line": mod.status_line(fres),
                _DETAIL_KEY: _detail(fres, _FWD_DETAIL_KEYS)}
    except Exception as e:  # noqa: BLE001 —— 渲染成可见的一行，不吞
        return {"status": "cannot_judge",
                "line": f"⚠️ F&G 敞口门前瞻检验无法判定：{type(e).__name__}: {e}",
                _DETAIL_KEY: {"status": "cannot_judge", "reason": f"{type(e).__name__}: {e}"}}


# ── F&G 子状态：子进程 + 截止时刻（v0.45.392，见模块 docstring）────────────────────────────

#: F&G 子状态的缺省时间预算（秒，从 `main()` 开始计；0 = 不限时）。v0.45.446 起缺省**不限时**：
#: 预算是看门狗的属性，归有看门狗的调用方给——编排器 Step 11 显式传 `--budget-seconds`（v0.45.437），
#: 它与 60s `run_step --timeout` 的关系（盖得住收件最短窗口 `_FG_RESULT_MIN_WAIT_SECONDS` + TERM 宽限 `_FG_KILL_GRACE_SECONDS`
#: + 写最终 JSON + 解释器启动）由 `tests/test_ic_rerun_fg_budget.py::TestBudgetFitsOrchestratorTimeout` 核对，**只认编排器显式传的值**。
#: v0.45.392~445 这里是 45（那时编排器不传、缺省就是生产值），代价是每周任务 / 手动运行也被截在 45s。
FG_BUDGET_SECONDS_DEFAULT = 0.0
#: 到点后先 TERM 子进程，等这么久仍在 ⇒ KILL（子进程保持 TERM 默认动作，正常 TERM 即死，宽限用不上）
_FG_KILL_GRACE_SECONDS = 2.0
#: 收件的最短窗口（v0.45.485，392 二次检查 F1；v0.45.400 先独立修了其中「子进程已退出」那一形）：父进程自己的几项
#: 拖过截止时刻才来收时，截止已过 ⇒ `communicate(timeout=0)` 一字节不读就抛 TimeoutExpired，把子进程**早已交卷**的结果
#: 丢掉、报成「仍未结束」并把原因指向行情源。现在至少给这么久：已交卷 / 正在退出的子进程照收；真没跑完的，多等这一点再终止。
#: 也计入预算守卫。
_FG_RESULT_MIN_WAIT_SECONDS = 1.0
#: `--budget-seconds` 的上限（v0.45.485，F2）：再大，`poll()` 的毫秒数会溢出 C int（实测 3,000,000 ⇒ OverflowError）。不限时写 0。
_FG_BUDGET_MAX_SECONDS = 86400.0
#: 子进程看门狗的轮询间隔 / 自身时限比父进程截止多给的余量（父进程在场时总是父进程先动手）
_FG_CHILD_POLL_SECONDS = 0.5
_FG_CHILD_SELF_DEADLINE_SLACK = 5.0
#: 子进程看门狗自行退出时用的退出码（父进程已不在、没人读它，只为日志里分得出来）
_FG_CHILD_WATCHDOG_RC = 75
#: 子进程入口：`python ic_rerun_readiness.py --_fg-child …`（`__main__` 在 `run_tool` 之前分流）
_FG_CHILD_FLAG = "--_fg-child"
#: **测试钩子**：True ⇒ F&G 子状态在本进程内算（不起子进程、不限时）。生产恒 False。
#: `tests/conftest.py::_fg_sub_status_in_process` 对每条测试自动置 True——进程内调 `main()` 的测试靠
#: monkeypatch 打桩 / 沙箱化 `paper_portfolio.SNAPSHOT_DIR` 与出网闸，这些到不了子进程。
#: 子进程路径由 `tests/test_ic_rerun_fg_budget.py` 显式置回 False 测，真实 CLI 子进程测试（`TestRealCli`）本就不经 conftest。
_FG_IN_PROCESS = False

#: F&G 段被「执行层」（不是检验本身）判成无法判定的三种原因 → attention 里的说明。
#: id = `ic_rerun.fg_exposure_gate_forward.<原因>`，与检验自己的 `….cannot_judge`（含自证率跌破阈值）分开路由。
_FG_RUNNER_TEXT = {
    "interrupted": ("这份 JSON 是 F&G 开跑前先写出的检查点，进程之后被杀或崩溃、没写出最终结果；"
                    "其余各项（IC 就绪度 / 世代边界核对 / 共振 / 维度 IC）是本轮真实结果"),
    "budget_exceeded": ("本轮没有自证率数字，这不是检验的结论；同日手动跑 "
                        "`/usr/local/bin/python3 ic_rerun_readiness.py --quiet` 看完整结果（缺省不限时）；"
                        "连续多天出现 ⇒ 行情源限流或重放变慢，需人看"),
    "child_failed": "本轮没有自证率数字；子进程的 stderr 在同一份日志里，需人看原因",
}


def _fg_runner_result(kind: str, reason: str) -> Dict:
    """执行层判定的 F&G 段：与检验自己的 cannot_judge 同形（`{status, line, _detail}`），`_detail.runner` 记原因。"""
    assert kind in _FG_RUNNER_TEXT, kind
    return {"status": "cannot_judge",
            "line": f"⚠️ F&G 敞口门前瞻检验无法判定：{reason}",
            _DETAIL_KEY: {"status": "cannot_judge", "reason": reason, "runner": kind}}


def _fg_checkpoint_placeholder() -> Dict:
    """检查点里的 F&G 段：显式占位，绝不能是「上一次的结果」或空。"""
    return _fg_runner_result("interrupted", "进程在 F&G 重放结束前终止")


def _fg_child_argv(today: Optional[str], max_seconds: Optional[float]) -> List[str]:
    """子进程命令行。脚本路径取 `__file__`（指向**代码**：就是本文件自己），调用时求值。"""
    argv = [sys.executable, str(Path(__file__).resolve()), _FG_CHILD_FLAG, "--parent-pid", str(os.getpid())]
    if today:
        argv += ["--today", today]
    if max_seconds is not None:
        argv += ["--max-seconds", repr(float(max_seconds))]
    return argv


def _parse_fg_child_output(raw: bytes) -> Dict:
    """子进程 stdout → F&G 段。不合约定一律抛 `ValueError`（调用方渲染成 child_failed）：
    多出的键也拒——它们会原样进 `--out`，而 F&G 段的形状 `{status, line}` 有测试钉着。"""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        head = raw[:120].decode("utf-8", "replace")
        raise ValueError(f"不是 JSON（{type(e).__name__}；开头 {head!r}）") from e
    if not isinstance(obj, dict):
        raise ValueError(f"顶层应为对象，收到 {type(obj).__name__}")
    if not isinstance(obj.get("status"), str) or not isinstance(obj.get("line"), str):
        raise ValueError(f"缺字符串键 status / line：{sorted(obj)}")
    if _DETAIL_KEY in obj and not isinstance(obj[_DETAIL_KEY], dict):
        raise ValueError(f"{_DETAIL_KEY} 应为对象，收到 {type(obj[_DETAIL_KEY]).__name__}")
    extra = set(obj) - {"status", "line", _DETAIL_KEY}
    if extra:
        raise ValueError(f"多出键 {sorted(extra)}")
    return obj


class _FgInProcess:
    """测试钩子 `_FG_IN_PROCESS` 用的同接口实现：`result()` 时才在本进程内算（无时限）。"""

    def __init__(self, today: Optional[str]):
        self.today = today

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def result(self) -> Dict:
        return fg_exposure_gate_forward_status(today=self.today)


class _FgChild:
    """F&G 子状态的子进程句柄：构造即启动（与 `main()` 其余各项并行），`result()` 等到截止时刻。

    「谁会红」逐条（每条都落成 F&G 段的 `cannot_judge` + 专属 attention，不抛、不吞）：
      · 起不来（建临时目录或 `Popen` 抛）⇒ child_failed「无法启动」；
      · 到截止时刻还没结束 ⇒ TERM →（宽限后仍在则 KILL，stderr 记一行）→ budget_exceeded；
      · 自己退出码非 0（含被别人发信号杀掉）⇒ child_failed「退出码 N / 被信号 N 终止」；
      · 退出码 0 但 stdout 不合约定 ⇒ child_failed「输出不合约定」。
    `with` 退出（正常、异常、SIGTERM 转来的 `SystemExit`）时子进程若还活着一律终止——不留孤儿。

    临时目录**由父进程收拾**：子进程拿到一个私有 `TMPDIR`（重放的 `TemporaryDirectory` 都建在里面），父进程在子进程
    收尸**之后**整个删掉。不靠子进程自己的 finally——实测（v0.45.392，真实数据 + `--budget-seconds 5`）子进程收到 TERM 时
    主线程正在 curl_cffi 的 C 回调里，`SystemExit` 被 cffi 吞掉（「Exception ignored from cffi callback」），子进程照跑、
    宽限后被 KILL，`fg_gate_fwd_*` 留在系统临时目录里（09-21 / 09-24 各有一份同样的残留）。所以子进程保持 SIGTERM 的
    系统默认动作（立刻终止，不管主线程在哪），收尾全归父进程。
    子进程 stderr 直通本进程 stderr（编排器的日志），stdout 只装结果（子进程里把 fd 1 改指 stderr，见 `_fg_child_main`）。
    """

    def __init__(self, today: Optional[str], deadline: Optional[float]):
        self.deadline = deadline                     # time.monotonic() 刻度；None = 不限时
        self.t_start = time.monotonic()
        self.proc: Optional[subprocess.Popen] = None
        self.spawn_error: Optional[str] = None
        self.tmp_root: Optional[str] = None
        remaining = None if deadline is None else max(0.0, deadline - self.t_start)
        try:
            self.tmp_root = tempfile.mkdtemp(prefix="ic_rerun_fg_child_")
            self.proc = subprocess.Popen(_fg_child_argv(today, remaining), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, env={**os.environ, "TMPDIR": self.tmp_root})
        except Exception as e:  # noqa: BLE001 —— 起不来也要落成可见的一段，见 result()
            self.spawn_error = f"{type(e).__name__}: {e}"
            self._remove_tmp_root()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.terminate()
        return False

    def _remove_tmp_root(self) -> None:
        """删子进程的私有临时目录。删不掉不改判定，但要说出来（残留在系统临时目录里没人会去看）。"""
        root, self.tmp_root = self.tmp_root, None
        if root is None:
            return
        shutil.rmtree(root, ignore_errors=True)
        if os.path.exists(root):
            print(f"⚠️  ic_rerun_readiness：F&G 子进程的临时目录 {root} 删不掉，残留在系统临时目录里", file=sys.stderr)

    def terminate(self) -> None:
        """TERM → 等 `_FG_KILL_GRACE_SECONDS` → KILL → 收尸 → 删临时目录。

        子进程保持 SIGTERM 默认动作，正常情况下 TERM 即死、宽限用不上；KILL 是给「有人把子进程的 SIGTERM 处置改了」
        留的后手，真走到这一步 stderr 记一行（那说明子进程的信号处置变了，需要人看）。KILL 与删目录都放在 finally：
        等待期间被 SystemExit 打断也照样补刀、照样收拾。"""
        p = self.proc
        try:
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=_FG_KILL_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    if p.poll() is None:
                        print(f"⚠️  ic_rerun_readiness：F&G 子进程 TERM 后 {_FG_KILL_GRACE_SECONDS:g}s 仍未退出，已 KILL",
                              file=sys.stderr)
                        p.kill()
                        p.wait()
        finally:
            try:
                # 不再读剩余输出：孙进程若继承了管道，读到 EOF 可能遥遥无期
                if p is not None and p.stdout is not None and not p.stdout.closed:
                    p.stdout.close()
            finally:
                if p is None or p.poll() is not None:     # 子进程已收尸才删：删早了它可能还在往里写
                    self._remove_tmp_root()

    def result(self) -> Dict:
        if self.proc is None:
            return _fg_runner_result("child_failed", f"无法启动 F&G 子进程（{self.spawn_error}）")
        # 截止已过也至少给 `_FG_RESULT_MIN_WAIT_SECONDS` 收件（v0.45.485）：CPython 的 communicate(timeout=0) 不看子进程死活、
        # 先判超时就抛。v0.45.400 用 `poll() is not None` 接住了「已退出」那种；还没被收尸、正在退出的（poll() 仍是 None）
        # 同样会丢结果，这一个下限两种都接住，故合成一个机制。不用 None：孙进程若继承了管道，EOF 可能遥遥无期。
        timeout = (None if self.deadline is None
                   else max(_FG_RESULT_MIN_WAIT_SECONDS, self.deadline - time.monotonic()))
        try:
            raw, _ = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            ran = time.monotonic() - self.t_start
            self.terminate()
            return _fg_runner_result("budget_exceeded", f"超出时间预算（F&G 子进程跑了 {ran:.1f}s 仍未结束，已终止；"
                                                        "预算见 --budget-seconds，从进程开始计）")
        rc = self.proc.returncode
        if rc != 0:
            how = f"被信号 {-rc} 终止" if rc < 0 else f"退出码 {rc}"
            return _fg_runner_result("child_failed", f"F&G 子进程异常结束（{how}），未给出结果")
        try:
            return _parse_fg_child_output(raw or b"")
        except ValueError as e:
            return _fg_runner_result("child_failed", f"F&G 子进程输出不合约定：{e}")


def _start_fg_sub_status(today: Optional[str], deadline: Optional[float]):
    """F&G 子状态的句柄：生产 = `_FgChild`（立刻起子进程）；测试钩子 `_FG_IN_PROCESS` ⇒ `_FgInProcess`。"""
    if _FG_IN_PROCESS:
        return _FgInProcess(today)
    return _FgChild(today, deadline)


def _sigterm_to_exit(signum, _frame):
    """SIGTERM → `SystemExit(128+signum)`：让 finally / `with` 照常执行（父进程借此终止 F&G 子进程、删它的临时目录）。
    只响应第一次：清理中途再来一次 TERM 不打断清理（编排器 10s 后反正会 KILL）。
    ⚠️ **只装在父进程**：从信号处理器里抛异常，落点若在 C 回调里（cffi / ctypes）会被吞掉——父进程这条路上没有
    出网、没有 C 回调；子进程（curl_cffi）有，所以子进程保持系统默认动作（见 `_FgChild` docstring）。"""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def _install_sigterm_exit() -> bool:
    """装 `_sigterm_to_exit`；不在主线程（`signal.signal` 抛 ValueError）⇒ 返回 False、保持原处置。
    只在 `__main__` 调——进程内调 `main()` 的测试不该把 pytest 自己的 SIGTERM 处置换掉。"""
    try:
        signal.signal(signal.SIGTERM, _sigterm_to_exit)
        return True
    except ValueError:
        return False


def _start_fg_child_watchdog(parent_pid: int, max_seconds: Optional[float]) -> None:
    """子进程看门狗：父进程没了（被 KILL ⇒ 本进程被过继，`getppid()` 变了）或超过自身时限 ⇒ stderr 记一行、
    `os._exit`（另一个线程里抛异常停不下主线程，`os._exit` 能，不管主线程卡在哪）。父进程在场时它不会先于父进程动手
    （自身时限 = 父进程给的剩余时间 + `_FG_CHILD_SELF_DEADLINE_SLACK`）。
    这条路上没有父进程替它删临时目录 ⇒ 那一行把目录名点出来（父进程被 KILL 本身就要人看）。"""
    t0 = time.monotonic()
    limit = None if max_seconds is None else max_seconds + _FG_CHILD_SELF_DEADLINE_SLACK

    def _loop():
        while True:
            time.sleep(_FG_CHILD_POLL_SECONDS)
            orphaned = os.getppid() != parent_pid
            if orphaned or (limit is not None and time.monotonic() - t0 > limit):
                why = "父进程已不在" if orphaned else f"超过自身时限 {limit:g}s"
                try:
                    print(f"ic_rerun_readiness（F&G 子进程）：{why}，自行退出；临时目录 "
                          f"{os.environ.get('TMPDIR', '?')} 可能残留", file=sys.stderr, flush=True)
                finally:
                    os._exit(_FG_CHILD_WATCHDOG_RC)

    threading.Thread(target=_loop, name="fg-child-watchdog", daemon=True).start()


def _fg_child_main(argv: List[str]) -> int:
    """子进程入口：算 F&G 子状态，结果 JSON 写到**原** stdout；其余一切输出改去 stderr。

    fd 级重定向（不是 `sys.stdout = …`）：依赖库在 C 层或直接写 fd 1 的输出也挡得住，stdout 管道里只有结果。
    结果序列化失败 ⇒ 未捕获异常、退出码 1 ⇒ 父进程渲染成 child_failed（不是悄悄给个空段）。
    """
    ap = argparse.ArgumentParser(prog=f"ic_rerun_readiness.py {_FG_CHILD_FLAG}")
    ap.add_argument("--parent-pid", type=int, required=True)
    ap.add_argument("--today")
    ap.add_argument("--max-seconds", type=float)
    a = ap.parse_args(argv)
    sys.stdout.flush()
    result_fd = os.dup(1)
    os.dup2(2, 1)
    _start_fg_child_watchdog(a.parent_pid, a.max_seconds)
    res = fg_exposure_gate_forward_status(today=a.today)
    data = json.dumps(res, ensure_ascii=False).encode("utf-8")
    with os.fdopen(result_fd, "wb") as f:
        f.write(data)
    return 0


def _budget_seconds(s: str) -> float:
    v = float(s)
    if not (0 <= v <= _FG_BUDGET_MAX_SECONDS):   # 拒 NaN / 负数 / inf / 超上限（不限时请写 0）
        raise argparse.ArgumentTypeError(
            f"须为 0 ~ {_FG_BUDGET_MAX_SECONDS:g} 之间的秒数（0 = 不限时），收到 {s!r}")
    return v


def dim_ic_forward_status(db: Path, today: Optional[str] = None) -> Dict:
    """顺带承载「维度 IC 证据协议」（v0.45.320 预注册 / v0.45.325 执行器）的进度——同上两条，
    到期条件是数据条件（H1 攒够 26 / 52 个已结算合格周），不另起定时任务。

    ⚠️ 失败**不改变本工具的判定与退出码**，渲染成可见的一行，不吞。
    `db` 必传：协议的数据跟着 `--db` 走（同 `resonance_forward_status`）。
    检视点之前返回值里没有效应量——盲化在执行器的数据结构上，这里只转交 `status` 与那一行
    （外加白名单截取的结构化进度 `_detail`，不含结论与效应量，见 `_DIM_DETAIL_KEYS`）。
    """
    try:
        import importlib.util
        path = ALPHAHIVE_DIR / "experiments" / "dim_ic_forward_test.py"  # 代码锚点
        spec = importlib.util.spec_from_file_location("dim_ic_forward_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fres = mod.run(db_path=str(db), today=today)
        detail = _detail(fres, _DIM_DETAIL_KEYS)
        if "h1_anchor" not in detail:
            # 执行器 cannot_judge 时早退、不算锚点；而锚点只取决于登记常量与边界表、与库读不读得出无关——
            # 补算一次（`anchor_status` 只读、不碰库），免得截止日被一个无关的故障挡住。
            # 补算本身失败 ⇒ 记成 state=error，`_dim_ic_attention` 会单列一条 warn，不吞。
            try:
                detail["h1_anchor"] = mod.anchor_status(mod._protocol(), fres.get("today") or today)
            except Exception as e:  # noqa: BLE001
                detail["h1_anchor"] = {"state": "error", "problem": f"{type(e).__name__}: {e}"}
        return {"status": fres.get("status"), "line": mod.status_line(fres), _DETAIL_KEY: detail}
    except Exception as e:  # noqa: BLE001 —— 渲染成可见的一行，不吞
        return {"status": "cannot_judge",
                "line": f"⚠️ 维度 IC 协议无法判定：{type(e).__name__}: {e}",
                _DETAIL_KEY: {"status": "cannot_judge", "reason": f"{type(e).__name__}: {e}"}}


def _take_detail(st: Dict) -> Dict:
    """从 `*_forward_status` 的返回值里**取走**私有的 `_detail`（之后 `st` 只剩 `{status, line}`）。

    取不到（例：测试把 `*_forward_status` 换成只回 `{status, line}` 的桩）⇒ 退回 `{"status": st["status"]}`
    ——`status` 本身也是结构化字段，据它仍能列出「无法判定 / 已到检视点 / 状态未知」；
    只有依赖细节的条目（陈旧、H1 锚点截止日 …）会缺，而维度 IC 那边缺锚点会单列一条 warn（见 `_dim_ic_attention`）。
    """
    d = st.pop(_DETAIL_KEY, None)
    return dict(d) if isinstance(d, dict) else {"status": st.get("status")}


_BOUNDARY_VERDICT_TEXT = {
    "matches": "✅ 与归档印记一致",
    "boundary_too_early": ("🚨 边界写早了 —— 边界至印记之间（或至今都没有印记）的样本是旧口径，"
                           "会被混算，请追加一条更正（印记还没出现 ⇒ 先确认新代码已进生产）"),
    "boundary_too_late": "⚠️ 边界写晚了 —— 印记之前已是新口径，白丢了一些新样本",
    "no_evidence_yet": "⏳ 归档里还没有该口径的印记（生产尚未跑到这一版，或归档不可读）",
    "no_marker": "— 这条边界没有登记可判别的归档印记，日期只能靠推理、不能从数据核对",
    "cannot_judge": "⚠️ 边界日期的数据证据无法判定（判别器抛异常）",
}

#: 要人看的判定：日期与印记不符（两个方向都算 —— 写早会混算、写晚白丢样本），或核不了。
#: 只有这些判定才让 `--quiet` 追加第五段（🚨 开头）。**退出码不因它改变**（0/1/3 的契约是编排器
#: 与周度任务共用的，另起一个码会被编排器记成「Step 11 异常」、周度任务不认识）。
BOUNDARY_ALARM_VERDICTS = frozenset({"boundary_too_early", "boundary_too_late", "cannot_judge"})

#: 同日多条边界时，顶层字段取**最差**那条（v0.45.349）。数字越小越差：报警判定全部排在前
#: （写早了会混算 > 核不了 > 写晚了只是白丢样本），其后是「没登记印记、永远核不了」>「有判据、还没见到」>「一致」。
#: 必须覆盖 `_BOUNDARY_VERDICT_TEXT` 的全部判定（`tests/test_ic_rerun_readiness.py` 核对）——
#: 新判定漏排名 ⇒ `boundary_evidence_status` KeyError，而不是被悄悄排到哪一头。
_VERDICT_SEVERITY = {
    "boundary_too_early": 0, "cannot_judge": 1, "boundary_too_late": 2,
    "no_marker": 3, "no_evidence_yet": 4, "matches": 5,
}


def _boundary_line(ev: Dict) -> str:
    """判别结果的一行摘要 —— `--quiet` 末段与人读模式共用这一处，不各写各的。"""
    head = f"世代边界 {ev['version']} / {ev['boundary']}"
    extra = ""
    if ev.get("marker_first_seen"):
        extra = f"，印记首见 {ev['marker_first_seen']}"
        if ev.get("equivalent_before_marker"):
            _eq = ev["equivalent_before_marker"]
            extra += f"（其前 {len(_eq)} 个扫描日为等价旧记录：{'、'.join(_eq)}）"
        if ev.get("unmarked_after_boundary"):
            # 等价分支在印记出现后仍可能报「写早了」：点名是哪几天的旧记录不等价
            u = ev["unmarked_after_boundary"]
            extra += f"；{len(u)} 个扫描日有不等价的旧代码记录（{'、'.join(u)}）"
    elif ev.get("unmarked_after_boundary"):
        u = ev["unmarked_after_boundary"]
        extra = f"，边界后已有 {len(u)} 个归档日无印记（最早 {u[0]}）"
    elif ev.get("equivalent_before_marker"):
        _eq = ev["equivalent_before_marker"]
        extra = f"，边界后 {len(_eq)} 个扫描日为等价旧记录（{'、'.join(_eq)}；新旧评分输出相同，不算写早）"
    if ev.get("error"):
        extra += f"，{ev['error']}"
    text = _BOUNDARY_VERDICT_TEXT[ev["verdict"]]
    if ev["verdict"] in BOUNDARY_ALARM_VERDICTS:
        return f"🚨 {head} 数据核对未通过{extra}：{text.split(' ', 1)[-1]}"
    return f"{text}（{head}{extra}）"


def boundary_evidence_status(home: Path) -> Dict:
    """`cohort_boundary_evidence` 的 CLI 承载：判别结果 + `alarm` + 一行摘要 `line`。

    v0.45.334：此前只有人读模式调用判别器 —— `--json` / `--quiet` 在它之前就 return，
    `--out` 写的 JSON 里也没有它。而**所有**自动调用方（编排器 Step 11 `--quiet --out`、
    周度任务 `--quiet`）走的正是那几条路 ⇒ 边界写错时唯一会红的观测点，在自动流程里
    从没被执行过。现在 `--json` / `--out` 恒带完整结果，`--quiet` 在 `alarm` 时追加一段 🚨。

    ⚠️ 异常渲染成 `cannot_judge`（同样 alarm），**不吞、也不往外抛**：抛出去 = Python
    退出码 1，编排器会把它读成「未就绪（正常，继续攒）」—— 把失败改写成正常状态。
    `home` 必传，理由同 `cohort_boundary_evidence`。

    v0.45.340：核**与末条同日的全部边界**（表序），不只末条。v0.45.334 与 v0.45.340 同在 09-28：
    只核末条 ⇒ 后追加的那条一登记，先登记那条的核对就从 `--quiet` 第五段里无声消失，
    而两条都是「推送晚于边界日」的同一种风险。

    v0.45.349（09-28 第三条）：顶层字段的**键不变**（编排器 Step 11 只抽 version / boundary / verdict /
    marker_first_seen / unmarked_after_boundary / alarm / line / error），取值改为：
      · 其余键取**最差**那条（`_VERDICT_SEVERITY`；并列取表序靠后的，即 `assess()` 用的那条一侧）——
        此前取「第一条报警的、无报警取末条」，同日三条时末条健康就会盖住前面一条 no_marker 之类的非报警问题；
      · `alarm` = 任一条报警（报警判定排在最前，与最差那条的 alarm 恒等）；
      · `line` 概括**全部**：有报警 ⇒ 每条报警的摘要用「；」连接，再点名同日未报警的各条；
        无报警 ⇒ 最差那条的摘要 + 同日各条判定。只有一条时就是那条自己的摘要（与此前逐字相同）。
    逐条完整结果在 `per_version`（表序，恒在；替换 v0.45.340 的 `same_day`——它只在多于一条时出现，
    且无人读：编排器与周度任务都只读顶层键）。
    """
    last_date = _COHORT_HISTORY[-1][0]
    versions = [v for d, v, _r in _COHORT_HISTORY if d == last_date]
    evs = []
    for version in versions:
        try:
            ev = dict(cohort_boundary_evidence(home, version))
        except Exception as e:  # noqa: BLE001 —— 渲染成可见的一行，不吞
            ev = {"version": version, "boundary": last_date, "marker": None, "marker_first_seen": None,
                  "verdict": "cannot_judge", "unmarked_after_boundary": [],
                  "error": f"{type(e).__name__}: {e}"}
        ev["alarm"] = ev["verdict"] in BOUNDARY_ALARM_VERDICTS
        ev["line"] = _boundary_line(ev)
        evs.append(ev)
    # 最差在前；并列时表序靠后的在前（-i）
    ordered = [e for _i, e in sorted(enumerate(evs),
                                     key=lambda p: (_VERDICT_SEVERITY[p[1]["verdict"]], -p[0]))]
    res = dict(ordered[0])
    res["alarm"] = any(e["alarm"] for e in evs)
    if len(evs) > 1:
        alarmed = [e for e in ordered if e["alarm"]]
        quiet = [e for e in ordered if not e["alarm"]]
        if alarmed:
            line = "；".join(e["line"] for e in alarmed)
            if quiet:
                line += (f"；同日另核 {len(quiet)} 条未报警："
                         + "、".join(f"{e['version']}={e['verdict']}" for e in quiet))
        else:
            line = (ordered[0]["line"] + f"；同日共核 {len(evs)} 条："
                    + "、".join(f"{e['version']}={e['verdict']}" for e in evs))
        res["line"] = line
    res["per_version"] = evs
    return res


# ── 输出契约：`attention` 条目（v0.45.355）─────────────────────────────────────
# 规则：每一条都从**结构化字段**判（`assess()` 的结果、`boundary_evidence_status` 的 `alarm`、
# 三个执行器 `run()` 的返回值），不解析 `--quiet` 那行、不看段首图标。`id` 是稳定机器键，
# 消费方靠它去重 / 路由；改名等于改接口。条目是否与段首图标一致由
# `tests/test_step_contract_ic_rerun.py::TestAttentionMatchesRenderedIcons` 对照（测试侧对照，生产侧不反推）。

_FWD_TESTS = {
    # key → (人读名, 脚本)
    "resonance_forward": ("共振加成前瞻检验", "experiments/resonance_boost_forward_test.py"),
    "fg_exposure_gate_forward": ("F&G 敞口门前瞻检验", "experiments/fg_exposure_gate_forward_test.py"),
}
_DIM_SCRIPT = "experiments/dim_ic_forward_test.py"


def _forward_test_attention(key: str, d: Dict) -> List[Dict]:
    """共振 / F&G 两个前瞻检验的条目。两者状态词表相同（`status_line` 同构）：
    `cannot_judge`（含自证率跌破阈值）/ `not_ready`（`stale` 时要人看）/ `confirmed`·`not_confirmed`
    （已到检视点）/ 其他（未知状态——执行器改了词表而这里没跟上，也要有人红）。

    v0.45.392：F&G 段还可能是**执行层**判的无法判定（`_detail.runner`：检查点占位 / 超出时间预算 / 子进程失败，
    见 `_FG_RUNNER_TEXT`）——各用专属 id，与检验自己的 `.cannot_judge`（含自证率跌破阈值）分开：
    「检验跑了、结果不可信」与「检验这轮没跑完」是两件事，消费方要能分开路由。"""
    name, script = _FWD_TESTS[key]
    iid = f"ic_rerun.{key}"
    st = d.get("status")
    item = step_contract.attention_item
    runner = d.get("runner")
    if runner in _FG_RUNNER_TEXT:
        return [item(f"{iid}.{runner}", "warn",
                     f"{name}无法判定：{d.get('reason') or '（未给原因）'} —— {_FG_RUNNER_TEXT[runner]}")]
    out: List[Dict] = []
    if st == "cannot_judge":
        out.append(item(f"{iid}.cannot_judge", "warn",
                        f"{name}无法判定：{d.get('reason') or '（执行器未给原因）'}"
                        " —— 本周这份检验没跑成或不可信（自证率跌破阈值也落在这里），需人看原因"))
    elif st == "not_ready":
        if d.get("stale"):
            out.append(item(f"{iid}.stale", "warn",
                            f"{name}：{d.get('reason') or '登记后长期无前瞻样本'}"))
    elif st in ("confirmed", "not_confirmed"):
        out.append(item(f"{iid}.checkpoint", "info",
                        f"{name}已到{d.get('look') or ''}检视点 —— 手动跑 `/usr/local/bin/python3 {script}` 看结论"
                        "（需人判断，勿自动改评分 / CONFIG）"))
    else:
        out.append(item(f"{iid}.unknown_status", "warn", f"{name}状态未知：{st!r}（执行器的状态词表变了？）"))
    # v0.45.391 复审 S1：回放行情窗口降级（整段取数退回逐次直连 / 窗口外请求）——判定不变，但它是 Step 11
    # 被 60s 超时杀掉的前兆（实测全部退回时 17s → 56s），而此前只有 stderr 看得见。与状态条目并列、独立 id。
    ow = d.get("ohlc_window")
    if isinstance(ow, dict) and ow.get("degraded") is True:
        fb = ow.get("fallback_tickers") or {}
        names = "、".join(list(fb)[:5]) + (f" 等 {len(fb)} 个" if len(fb) > 5 else "")
        st = ow.get("store") or {}
        parts = []
        # v0.45.410 二次检查：只因行情库自己的问题而降级时，不再说「整段取数 0/N 失败、退回逐次直连」（那不是事实）
        # v0.45.415 二次检查：只因「不知道重放日」而降级时同理
        if ow.get("fallback") or ow.get("out_of_window") or not (st.get("problem") or st.get("as_of_unknown")):
            # v0.45.415 二次检查：有行情库时，已落定的日子由库按时点回答（直连拿到的已落定日子也换成库的值）——
            # 有修订时与改动前的逐次取数（Yahoo 现在的值）不同，那句「结果相同」只在没有库时成立
            same = ("已落定的日子由行情库按时点回答、其余与改动前的逐次取数相同" if st
                    else "结果与改动前的逐次取数相同")
            parts.append(f"整段取数 {ow.get('fallback')}/{ow.get('wide_fetches')} 个标的失败"
                         f"{'（' + names + '）' if names else ''}、窗口外请求 {ow.get('out_of_window')} 次，"
                         f"这些请求退回逐次直连（直连 {ow.get('direct_requests')} 次，其中 {ow.get('direct_empty')} 次"
                         f"一根 bar 都没有）。{same}，但 Step 11 可能因此超时、世代边界核对随之没跑——"
                         "需人看行情源（stderr 的「整段取数失败」WARNING 有原因）")
        # v0.45.410：回放行情库自己的问题（坏文件 / 写不进去）——本次结果不受影响，但下次照样整段下载
        if st.get("problem"):
            parts.append(f"回放行情库：本次 {len(st.get('invalid_files') or [])} 个文件读不懂（已改名留证）、"
                         f"写入失败 {len(st.get('write_errors') or [])} 次，目录里留着 {len(st.get('quarantined') or [])} 个"
                         "改名留证的坏文件 —— 本次结果不受影响，但读不懂的标的冻结历史已按当时的 Yahoo 重建、写不进去的下次"
                         "仍要整段下载（stderr 的 ReplayOhlcStore WARNING 有原因；目录 = PATHS.replay_ohlc_state；"
                         "留证文件看过后删掉这条才会消）")
        if st.get("as_of_unknown"):   # v0.45.415 二次检查：应恒为 0
            parts.append(f"回放行情库：{st['as_of_unknown']} 次请求不知道重放日、用了最新版本——有回放没经 run_replay，"
                         "时点数据在这些请求上失效（拆股 / 修订前的重放日读到了改后的价格）。需人查是哪条调用路径")
        out.append(item(f"{iid}.ohlc_window_degraded", "warn", f"{name}：回放行情窗口降级 —— " + "；".join(parts)))
    # v0.45.410 二次检查：近几天**确认**的修订（多半是拆股回溯复权）——与降级分开的独立 id；过了告警期只在进度行陈述
    rst = (ow.get("store") or {}) if isinstance(ow, dict) else {}
    if rst.get("revised_recent"):
        tick = "、".join((rst.get("revised_recent_tickers") or [])[:5])
        out.append(item(f"{iid}.ohlc_store_revised", "warn",
                        f"{name}：回放行情库近 {rst.get('revision_alarm_days')} 天确认 {rst['revised_recent']} 根已落定日线被 "
                        f"Yahoo 改了（{tick}）——多半是拆股回溯复权。回放按时点取版本（生效日之前用旧值、之后用新值），A / B "
                        "如实复现生产当时看到的价格；生产纸面组合遇拆股按 v0.45.416 把在场仓位换到复权口径（判不了则当天不碰、"
                        "净值行记 split_unresolved）。需人看：这几个标的近期有没有拆股、生产账本里那几天的 split_adjustments / "
                        "split_unresolved、自证是否仍 100%（回放里拆股记录取不到而生产取到了会让 A 分叉）"))
    return out


#: 用户 2026-12-24 定（选项原文「情绪检验到 2027-10 没过就删打分」）。到期自己冒出来，不靠人记。三处带它：已出结论、
#: H1 被不可解除地截断、过了期限仍没结论（`_h1_user_deadline_attention`）。
_H1_FAIL_DECISION = ("用户 2026-12-24 定：没过就删打分代码（先给用户看结果和拆除方案再动手，依赖清单见 "
                     "experiments/scoring_freeze_queue.md 顶部）")
#: 「到 2027-10」的最后一天。漏扫会把 52 周的终检推过这天，作废会让终检永远等不到——只挂在「已出结论」上就没人提醒。
_H1_USER_DEADLINE = "2027-10-31"


def _h1_user_deadline_attention(dim: Dict, today: Optional[str]) -> List[Dict]:
    """过了用户定的期限仍没出结论 ⇒ 列一条。已出结论的由 `checkpoint` 那条带决定，不重复。
    `today` 用外壳业务日，不读执行器给的：执行器加载不起来（cannot_judge、没有 today）时也要能提醒。"""
    if not today or today <= _H1_USER_DEADLINE or (dim or {}).get("status") == "concluded":
        return []
    return [step_contract.attention_item(
        "ic_rerun.dim_ic.user_deadline", "info",
        f"情绪因子检验（维度 IC 协议 H1）过了用户定的期限 2027-10 仍没出结论 —— {_H1_FAIL_DECISION}",
        deadline=_H1_USER_DEADLINE)]


def _dim_ic_attention(d: Dict) -> List[Dict]:
    """维度 IC 协议执行器的条目。与 `dim_ic_forward_test.status_line` 读同一批字段，但**逐项**列出，
    其中 H1 锚点「待登记」带截止日 `forward_start`（协议 §13.4：锚点边界须早于窗口起点，否则 H1 回退）——
    那一项在进度行里只是 ⏳ 段尾的一句话，按图标读的消费方永远看不见它。"""
    name, iid, item = "维度 IC 协议", "ic_rerun.dim_ic", step_contract.attention_item
    st = d.get("status")
    out = []
    run_it = f"手动跑 `/usr/local/bin/python3 {_DIM_SCRIPT}` 看全文（需人判断，协议 §7 的动作由人执行）"
    if st == "cannot_judge":
        # 无法判定时截断 / 权重 / 陈旧都无从谈起，只剩锚点（`dim_ic_forward_status` 已补算，见那里）
        out.append(item(f"{iid}.cannot_judge", "warn", f"{name}无法判定：{d.get('reason') or '（执行器未给原因）'}"))
    elif st == "concluded":
        out.append(item(f"{iid}.checkpoint", "info", f"{name}已出结论 —— {run_it}；{_H1_FAIL_DECISION}"))
    elif st == "in_progress":
        looks = "/".join(d.get("looks_done") or []) or "?"
        out.append(item(f"{iid}.checkpoint", "info", f"{name}已过 {looks} 检视 —— {run_it}"))
    elif st != "not_ready":
        out.append(item(f"{iid}.unknown_status", "warn", f"{name}状态未知：{st!r}（执行器的状态词表变了？）"))
    tr = d.get("truncation") or {}
    h1 = tr.get("H1") or {}
    if h1.get("date"):
        layer = "只触及冻结层，冻结评分器自证通过后可解除" if h1.get("layer") == "frozen" else (
            f"触及输入层，不可解除；截断后凑不满终检的周数就等不到结论 —— {_H1_FAIL_DECISION}")
        out.append(item(f"{iid}.h1_truncated", "warn", f"{name}：H1 已于 {h1['date']}（{h1.get('version')}）截断，{layer}"))
    anc, fs = d.get("h1_anchor"), d.get("forward_start")
    state = anc.get("state") if isinstance(anc, dict) else None
    if state == "pending":
        out.append(item(f"{iid}.h1_anchor_pending", "warn",
                        f"{name}：H1 锚点待登记（{anc.get('problem')}）—— 须早于 {fs} 进边界表，"
                        "否则 H1 回退到原登记对象（生产 sentiment，协议 §13.4）",
                        deadline=fs))
    elif state == "fallback":
        out.append(item(f"{iid}.h1_anchor_fallback", "warn",
                        f"{name}：H1 锚点 {anc.get('problem')} ⇒ 已回退到原登记对象（生产 sentiment，协议 §13.4）"))
    elif state != "ok" and not (st == "cannot_judge" and anc is None):
        # 执行器不再给出锚点状态 / 补算失败 ⇒ 上面那条截止日会无声消失；宁可多一条 warn，不让它变成「没发生过」。
        # 唯一例外：执行器根本没加载起来（cannot_judge 且无从补算）——那时 cannot_judge 那条已经在报了。
        by = f"须早于 {fs} " if fs else ""
        out.append(item(f"{iid}.h1_anchor_unknown", "warn",
                        f"{name}：读不到 H1 锚点状态（h1_anchor={anc!r}）—— 锚点{by}登记的截止日可能漏报",
                        deadline=fs))
    # 修订 5（v0.45.712，§13.14）：原 H2 降为描述项 weighted_composite ⇒ 它的截断 / 权重偏离只是说明（info），不影响 H1
    wct = tr.get("weighted_composite") or {}
    if wct.get("date"):
        out.append(item(f"{iid}.weighted_composite_truncated", "info",
                        f"{name}：描述项 weighted_composite 已于 {wct['date']}（{wct.get('version')}）截断（不影响 H1）"))
    wc = d.get("weight_change") or {}
    if wc.get("date"):
        out.append(item(f"{iid}.weight_changed", "info",
                        f"{name}：config 权重已偏离冻结值（{wc['date']}，{wc.get('source')}）⇒ 描述项 weighted_composite 截断（不影响 H1）"))
    if "unknown" in wc:
        out.append(item(f"{iid}.weight_history_unknown", "info",
                        f"{name}：权重历史无法判定（{wc['unknown']}；只影响描述项 weighted_composite）"))
    # 修订 5：H1 排除的行（观测不全 / 没有溯源块 / 冻结层报错）。冻结层报错是要修的 bug ⇒ warn；其余照实计数 ⇒ info
    ex = d.get("h1_excluded")
    if isinstance(ex, dict):
        if ex.get("n_frozen_errors"):
            out.append(item(f"{iid}.h1_frozen_errors", "warn",
                            f"{name}：H1 冻结通道层报错 {ex['n_frozen_errors']} 行（已排除、不补值）—— 跑 "
                            "`/usr/local/bin/python3 buzz_v1.py --bridge` 查，这是要修的 bug，不是数据缺失"))
        if ex.get("n"):
            out.append(item(f"{iid}.h1_excluded", "info",
                            f"{name}：H1 排除 {ex['n']} 行（观测不全 / 无溯源块，协议 §13.14 不补值）—— {run_it}"))
    elif st not in ("cannot_judge",):
        out.append(item(f"{iid}.h1_excluded_unknown", "warn",
                        f"{name}：读不到 H1 排除计数（h1_excluded={ex!r}）—— 观测不全 / 冻结层报错的行会无声消失"))
    if d.get("stale"):
        out.append(item(f"{iid}.stale", "warn",
                        f"{name}：登记窗口起点 {fs} 后仍无任何样本 —— 扫描停了或路径错了"))
    # v0.45.556：H1 的两道前提——输入层代码指纹守卫（v0.45.554）与 buzz_v1 自证（v0.45.556）。检视点之前执行器只把
    # 它们渲染成进度行的 ⚠️、不改状态 ⇒ 这里不逐项列，按条目读的消费方就永远看不见（554 起漏着，556 由 TestRealCli
    # 的图标双条件抓到）。检视点上它们会把状态改判 cannot_judge（上面已有一条），这里仍按前提单列：id 说明是哪一道。
    g = d.get("input_code_guard")
    if isinstance(g, dict) and not g.get("ok"):
        why = "；".join(filter(None, (
            f"未确认的改动：{'、'.join(g['unacknowledged'])}" if g.get("unacknowledged") else "",
            ("算不出：" + "；".join(f"{u}: {e}" for u, e in g["errors"].items())) if g.get("errors") else ""))) or "未给原因"
        out.append(item(f"{iid}.input_code_guard", "warn",
                        f"{name}：输入层代码指纹守卫未通过（{why}）—— 跑 `/usr/local/bin/python3 signal_code_fingerprints.py` "
                        "按提示三选一登记（拿不准选边界）；未登记前到检视点将不出结论（协议 §13.10）"))
    sp = d.get("buzz_v1_self_proof")
    if isinstance(sp, dict) and not sp.get("ok"):
        why = (f"算不出：{sp['error']}" if sp.get("error") else
               f"{sp.get('n_matched', 0)}/{sp.get('n', 0)} 逐位一致，失配 {sp.get('n_mismatched', 0)}、"
               f"缺输入 {sp.get('n_missing', 0)}")
        # 修订 4（v0.45.708）起自证只关系到描述项 buzz_v1，执行器不再因它改判检视结论（`apply_self_proof`）——
        # 这里此前仍写「到检视点将不出结论」，与执行器行为相反（v0.45.711 二次检查更正）
        out.append(item(f"{iid}.buzz_v1_self_proof", "warn",
                        f"{name}：buzz_v1 自证未通过（{why}）—— 跑 `/usr/local/bin/python3 buzz_v1.py` 看失配明细；"
                        "只影响描述项 buzz_v1，不影响 H1（协议修订 4，§13.13）"))
    br = d.get("buzz_v1_bridge")
    if isinstance(br, dict) and not br.get("ok"):
        if br.get("error"):
            why = f"算不出：{br['error']}"
        else:
            fails = [f"{g} 失败 {G.get('n_fail')} 天（首次 {G.get('first_fail')}）"
                     for g, G in (br.get("groups") or {}).items() if G.get("n_fail")]
            sc = br.get("score") or {}
            if sc.get("n") != sc.get("n_match"):
                fails.append(f"整分逐位 {sc.get('n_match')}/{sc.get('n')}")
            if br.get("n_errors"):
                fails.append(f"冻结层报错 {br['n_errors']} 次")
            why = "；".join(fails) or "未给原因"
        out.append(item(f"{iid}.buzz_v1_bridge", "warn",
                        f"{name}：buzz_v1 桥接核对未通过（{why}）—— 跑 `/usr/local/bin/python3 buzz_v1.py --bridge` 看失配明细；"
                        "冻结通道层与生产通道对不上（或有没存下的隐藏输入）；修订 5 起只是监测，不影响 H1（§13.14）"))
    for key, what in (("input_code_guard", "输入层代码指纹守卫"), ("buzz_v1_self_proof", "buzz_v1 自证"),
                      ("buzz_v1_bridge", "buzz_v1 桥接核对")):
        if not isinstance(d.get(key), dict) and st != "cannot_judge":
            # 执行器 `run()` 走完全程的返回都带这两个键；读不到 = 形状变了 / 白名单漏了 / 桩没带 ⇒ 前提核对会无声消失，
            # 单列一条。cannot_judge 豁免：`run()` 找不到 / 读不出库的两条早退不带这两个键，执行器没加载起来也不带——
            # 那时 cannot_judge 那条已在报。
            out.append(item(f"{iid}.{key}_unknown", "warn",
                            f"{name}：读不到{what}的结果（{key}={d.get(key)!r}）—— 这道 H1 前提没有核对"))
    return out


def _boundary_attention(bev: Dict, dim: Dict) -> List[Dict]:
    """世代边界核对报警 ⇒ 每条报警的边界一条 alarm（逐条结果在 `per_version`），id = `ic_rerun.boundary_evidence.<版本>`。

    id 带版本：同日可有多条边界同时报警（09-28 就登记了三条），而 id 是消费方去重 / 路由的键、同一外壳内必须
    唯一（`step_contract.validate` 查）。v0.45.355 初版每条都叫 `ic_rerun.boundary_evidence` ⇒ 按 id 保留首条的
    消费方会丢掉后面的——带截止日 2026-10-12 的 v0.45.340 那条恰好排在 v0.45.334 之后。

    该条恰是维度 IC 协议 H1 的锚点版本时带截止日 `forward_start`：锚点日期写错要**追加更正**，
    而更正须早于窗口起点进表，否则 H1 回退（协议 §13.4；`_COHORT_HISTORY` 里 v0.45.340 条原文
    「须早于 2026-10-12」）。锚点版本与窗口起点取自执行器的结构化结果，不在这里抄常量。
    """
    anc = dim.get("h1_anchor")
    anchor_version = anc.get("version") if isinstance(anc, dict) else None
    fs = dim.get("forward_start")
    per = bev.get("per_version")
    entries = [e for e in per if isinstance(e, dict)] if isinstance(per, list) and per else [bev]
    out = []
    for i, e in enumerate(entries):
        if not e.get("alarm"):
            continue
        deadline = fs if (anchor_version and fs and e.get("version") == anchor_version) else None
        msg = e.get("line") or f"世代边界 {e.get('version')} / {e.get('boundary')} 核对未通过：{e.get('verdict')}"
        msg += " —— 按本文件顶部「更正条目」流程**追加**一条更正（新标签 + _CORRECTS），不改写原条目"
        if deadline:
            msg += f"；该条是维度 IC 协议 H1 的锚点，更正须早于 {deadline} 进表，否则 H1 回退（协议 §13.4）"
        # 同日各条的版本互不相同（`_COHORT_HISTORY` 的 (日期, 版本) 唯一，有测试钉着）；缺版本时退回表序号
        out.append(step_contract.attention_item(
            f"ic_rerun.boundary_evidence.{e.get('version') or f'#{i}'}", "alarm", msg, deadline=deadline))
    if bev.get("alarm") and not out:
        # 顶层说报警、逐条却一条都没有 ⇒ 两处不一致；照顶层报，不让它因为形状不对而消失
        out.append(step_contract.attention_item(
            "ic_rerun.boundary_evidence.inconsistent", "alarm",
            f"{bev.get('line') or bev.get('verdict')}（per_version 里没有对应的报警条目，形状不一致）"))
    return out


def _pooled_recheck_due(today: Optional[str]):
    """`signal_archive.DELIBERATELY_POOLED` 里到了复检日的条目 ⇒ `([(信号, 记录), …], 读不到时的原因 | None)`（v0.45.565）。

    刻意池化是「已知某条边界改了这个信号、先不切」的取舍，到期没人复检它就永远池化下去——这里就是「谁会红」。
    按业务日 `today` 判（不读真实钟：测试传固定 `--today`，拨钟审计看不到它）；`today=None` ⇒ 不判。
    读不到登记表不抛（本工具有只带 step_contract 的最小运行环境），原因交给两个出口各自显示。
    """
    if not today:
        return [], None
    try:
        import signal_archive
        pooled = dict(signal_archive.DELIBERATELY_POOLED)
    except Exception as e:  # noqa: BLE001 —— 核不了就说核不了（同本文件各前瞻检验段），不让整个工具退出码 3
        return [], f"signal_archive.DELIBERATELY_POOLED 读不到：{type(e).__name__}: {e}"
    return [(sig, rec) for sig, rec in sorted(pooled.items()) if today >= rec["recheck_on_or_after"]], None


def _pooled_recheck_text(sig: str, rec: Dict) -> str:
    return (f"{sig} 跨 {rec['boundary']} 刻意池化，已到复检日 {rec['recheck_on_or_after']}：先核条件「{rec['recheck_when']}」"
            f"是否满足，再按 signal_archive.DELIBERATELY_POOLED 的 how 复检、决定维持还是切（结论记进 CHANGELOG）")


def _pooled_recheck_attention(today: Optional[str]) -> List[Dict]:
    """到期条目 ⇒ 外壳 `attention[]` 每条一个 warn（每日扫描 Step 11 经 `--out` 读，进日志与 status.json 的 Step 11 片段）。"""
    due, err = _pooled_recheck_due(today)
    if err:
        return [step_contract.attention_item("ic_rerun.deliberately_pooled.unavailable", "warn",
                                             f"刻意池化复检核对不了（{err}）")]
    return [step_contract.attention_item(f"ic_rerun.deliberately_pooled.{sig}", "warn", _pooled_recheck_text(sig, rec))
            for sig, rec in due]


def _pooled_recheck_segment(today: Optional[str]) -> Optional[str]:
    """到期条目 ⇒ `--quiet` 摘要行末尾的一段（v0.45.589）；没到期 ⇒ None（不加段，同 🚨 段「只在要人看时出现」）。

    周度任务只跑 `--quiet`、不读 `attention[]`——v0.45.565 声称「周度任务经 attention 看得到」是错的，这一段才是它看得到的出口。
    以 ⏰ 开头：周度任务 SKILL 规定 ⏳ 以外的图标一律在周报里显著标出并附原文。
    """
    due, err = _pooled_recheck_due(today)
    if err:
        return f"⚠️ 刻意池化复检核对不了（{err}）"
    if not due:
        return None
    return "⏰ 刻意池化复检到期：" + "；".join(_pooled_recheck_text(sig, rec) for sig, rec in due)


def build_attention(res: Dict, bev: Dict, fwd: Dict, fg: Dict, dim: Dict,
                    today: Optional[str] = None) -> List[Dict]:
    """本工具的全部 `attention` 条目。`fwd` / `fg` / `dim` 是三个执行器的结构化结果（`_take_detail`）。
    `today` = 外壳业务日，给刻意池化的复检提醒和情绪检验的用户期限用。"""
    item = step_contract.attention_item
    out = []
    if res.get("ready"):
        out.append(item("ic_rerun.ready", "info",
                        f"IC 重跑已就绪：世代内已攒 {res.get('weeks_accrued')}/{res.get('weeks_required')} 个不重叠周"
                        f"（{res.get('n_ripe_samples')} 条已回填样本）—— 该跑（需人看结果，刻意不自动跑）："
                        f"{res.get('next_step')}"))
    if res.get("pool_note"):
        out.append(item("ic_rerun.pool_note", "warn",
                        f"样本世代已被标的池变动打断：{res['pool_note']} —— 需人决定是否重设 _COHORT_HISTORY 的世代边界"))
    out += _boundary_attention(bev or {}, dim)
    out += _forward_test_attention("resonance_forward", fwd)
    out += _forward_test_attention("fg_exposure_gate_forward", fg)
    out += _dim_ic_attention(dim)
    out += _h1_user_deadline_attention(dim, today)
    out += _pooled_recheck_attention(today)
    return out


def contract_envelope(res: Dict, date: str, attention: List[Dict]) -> Dict:
    """`--json` / `--out` 的外壳：`res` 原样作顶层 payload（编排器 Step 11 读的键一个不动）。

    `status`：有任何条目 ⇒ `attention`（含 info 级的「已就绪 / 已到检视点」——那也是要人去做的事），否则 `ok`。
    `res` 的顶层键与外壳保留键不重名（实测；`step_contract.envelope` 撞名即抛，不会静默覆盖）。
    """
    return step_contract.envelope("ic_rerun_readiness", date, "attention" if attention else "ok",
                                  attention=attention, payload=res)


def _write_out_only(path: str, env: Dict) -> None:
    """`--out` 原子写（tmp + replace：被杀在半途也只会留下上一份完整文件，不会是半截 JSON）。
    写不出去不改变判定（判定在写盘之前就完成了）、只打 stderr——消费方那边是「文件缺失」，照样会红。"""
    try:
        step_contract.write_out(path, env)
    except OSError as e:
        print(f"⚠️  无法写入 {path}: {e}", file=sys.stderr)


def _emit(args, env: Dict) -> None:
    """`--out` 原子写 + `--json` 打印同一份外壳。写不出去不改变判定（判定在写盘之前就完成了）。"""
    if args.out:
        _write_out_only(args.out, env)
    if args.json:
        print(json.dumps(env, indent=2, ensure_ascii=False))


def main() -> int:
    t0 = time.monotonic()   # F&G 时间预算的起点（模块导入实测 <0.2s，不另算）
    ap = argparse.ArgumentParser(description="IC 重跑就绪度")
    ap.add_argument("--db", default=None, help="pheromone.db 路径（默认走 PATHS.db）")
    ap.add_argument("--target-ic", type=float, default=DEFAULT_TARGET_IC,
                    choices=sorted(_WEEKS_REQUIRED),
                    help=f"要检出的真实 |IC|（默认 {DEFAULT_TARGET_IC}=系统综合分实测）")
    ap.add_argument("--today", help="覆盖今天的日期（YYYY-MM-DD；编排器 v0.45.385 起传扫描日 DATE_STR，过零点也评估扫描那天）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", help=(
        "把 JSON 结果写到该文件（供编排器读）。"
        "刻意提供此参数而不让调用方重定向 stdout："
        "编排器的 log() 用 `tee -a` **会写 stdout**，"
        "`> file` 捕获会在脚本缺失/权限被拒等路径上把日志行混进 JSON。"
        "（与 scan_continuity.py 同一理由）"
    ))
    ap.add_argument("--quiet", action="store_true", help="只输出一行摘要")
    ap.add_argument("--budget-seconds", type=_budget_seconds, default=FG_BUDGET_SECONDS_DEFAULT, help=(
        "F&G 敞口门前瞻检验子状态的时间预算，从进程开始计（默认 0 = 不限时；有看门狗的调用方自己给，"
        "如编排器 Step 11 传 45 以放进它的 60s 超时）。到点 ⇒ 终止 F&G 子进程，该段报「超出时间预算」，其余各项照常"))
    args = ap.parse_args()

    # 外壳的 `date`：这次运行服务的业务日（v0.45.355）。消费方拿它与自己的 DATE_STR 比，
    # 读到上一次留下的文件时就知道不是今天的（此前 JSON 里没有日期，超时后会无声读到旧文件）。
    # 缺省是洛杉矶当日，**不等于**编排器本机时区的 DATE_STR（2026-11-01 起冬令时每天有一小时差一天）——
    # 所以消费方要显式传 --today（见 step_contract.business_today）。
    date = args.today or step_contract.business_today()
    db = Path(args.db) if args.db else _db_path()
    if not db.exists():
        msg = f"找不到 {db} —— 无法判定"
        print(f"❌ {msg}", file=sys.stderr)
        if args.out or args.json:
            # 此前这条路不写 --out ⇒ 编排器读到的是「文件不存在」（或同名旧文件），与「没跑」分不开
            _emit(args, step_contract.envelope(
                "ic_rerun_readiness", date, "undetermined", payload={"reason": msg},
                attention=[step_contract.attention_item(
                    "ic_rerun.undetermined", "warn", f"IC 重跑就绪度无法判定：找不到 {db}（退出码 3）")]))
        return 3

    # v0.45.392：F&G 子状态（唯一慢、要出网的一项）放进子进程、**现在就起**，与下面各项并行；
    # 其余各项先算完并写检查点，最后才在截止时刻前等 F&G（见模块 docstring「时间预算与检查点」）。
    # `with` 退出——含 SIGTERM 转来的 SystemExit——时子进程若还活着一律终止。
    deadline = None if args.budget_seconds == 0 else t0 + args.budget_seconds
    with _start_fg_sub_status(args.today, deadline) as fg_run:
        # v0.45.705：ETA 要分「在路上 / 逾期」，今天是哪天会改结果 ⇒ 与外壳同一个业务日（此前缺省读本机日期）
        res = assess(db_path=db, target_ic=args.target_ic, today=date)
        fwd = resonance_forward_status(db.parent, db, today=args.today)
        fwd_detail = _take_detail(fwd)      # 取走私有细节后 fwd 只剩 {status, line}，payload 形状不变
        dim_fwd = dim_ic_forward_status(db, today=args.today)
        dim_detail = _take_detail(dim_fwd)
        # 归档与 DB 同处一个安装 ⇒ 用 --db 的所在目录，别用代码目录（见 cohort_boundary_evidence docstring）。
        # 放在 --out / --json / --quiet 之前：三种输出都要带上它（v0.45.334，见 boundary_evidence_status）
        bev = boundary_evidence_status(db.parent)
        # 按 v0.45.391 的键序赋值（共振 → F&G → 维度 IC → 世代边界）：F&G 先放显式占位，之后原位替换——
        # 对已有键赋值不改变它在 dict 里的位置，所以 `--json` / `--out` 的键序与改动前相同。
        fg_fwd = _fg_checkpoint_placeholder()
        fg_detail = _take_detail(fg_fwd)
        res["resonance_forward_test"] = fwd
        res["fg_exposure_gate_forward_test"] = fg_fwd
        res["dim_ic_forward_test"] = dim_fwd
        res["cohort_boundary_evidence"] = bev
        if args.out:
            # 检查点：进程之后被杀，消费方读到的就是这一份（F&G 段是「进程在 F&G 重放结束前终止」，不是空、不是旧文件）。
            # 只写 --out：--json 打 stdout，打两份会让读 stdout 的人拿到两个 JSON 文档。
            _write_out_only(args.out, contract_envelope(
                res, date, build_attention(res, bev, fwd_detail, fg_detail, dim_detail, today=date)))
        try:
            fg_fwd = fg_run.result()
        except Exception as e:  # noqa: BLE001 —— v0.45.485（F2）：等 F&G 的意外异常只判 F&G 段，不崩溃——
            # 崩了 run_tool 会写错误外壳，盖掉上面已写出的检查点（世代边界核对随之丢失）。子进程照样由 `with` 退出时终止。
            fg_fwd = _fg_runner_result("child_failed", f"等待 F&G 子进程时出错（{type(e).__name__}: {e}）")
    fg_detail = _take_detail(fg_fwd)
    res["fg_exposure_gate_forward_test"] = fg_fwd

    if args.out or args.json:
        # 只在要外壳时才列条目：`--quiet` 单跑（周度任务）的路径与 v0.45.355 之前评分与标签逐项相同
        _emit(args, contract_envelope(res, date, build_attention(res, bev, fwd_detail, fg_detail, dim_detail, today=date)))

    if args.json:
        return 0 if res["ready"] else 1
    if args.quiet:
        # 同一行：周度任务的约定是「把那一行摘要原样写进周报」，另起一行可能被漏抄。
        # ⚠️ 段的**顺序**是契约，**段数不是**：周度任务 SKILL.md 自 2026-09-28 起按段首的名字 / 图标认段
        # （不再按「第三段 = F&G」），`tests/test_dim_ic_forward_test.py` 也改成钉「已知段按序出现、
        # 新段只许追加在末尾」。已知段不许挪位、不许删；新段只许追加在末尾。
        # 第五段（v0.45.334）= 世代边界的数据证据，**只在要人看时出现**（`bev["alarm"]`：日期与
        # 印记不符 / 核不了），以 🚨 开头；正常时（✅ / ⏳ / —）不加段 —— 恒在的段会被当成背景噪音。
        # 完整判别结果不论好坏都在 `--json` / `--out` 的 `cohort_boundary_evidence` 键里；
        # 「要人看」的机读清单在 `--json` / `--out` 的 `attention` 里（v0.45.355，带截止日）。
        line = summary_line(res) + "｜" + fwd["line"] + "｜" + fg_fwd["line"] + "｜" + dim_fwd["line"]
        if bev["alarm"]:
            line += "｜" + bev["line"]
        # 第六段（v0.45.589）= 刻意池化到了复检日，**只在到期时出现**，以 ⏰ 开头；按业务日 `date` 判（同外壳）
        pooled = _pooled_recheck_segment(date)
        if pooled:
            line += "｜" + pooled
        # 第七段（v0.45.882）= 情绪检验过了用户定的期限仍没结论，**只在过期后出现**，同样以 ⏰ 开头、按业务日判
        for late in _h1_user_deadline_attention(dim_detail, date):
            line += "｜⏰ " + late["message"]
        print(line)
        return 0 if res["ready"] else 1

    c = res["cohort"]
    print("━" * 72)
    print("🐝 Alpha Hive · IC 重跑就绪度")
    print("━" * 72)
    print(f"  样本世代: 自 {c['date']} 起（{c['version']}）")
    print(f"            {c['reason']}")
    print(f"            世代总数 {c['n_generations']}（只追加，不改写）")
    print()
    print(f"  判据: 检出 |IC|={res['target_ic']:.3f} 需 "
          f"**{res['weeks_required']} 个不重叠周**（80% 功效，30 只标的口径）")
    print("        来源 experiments/ic_power_report.md")
    print()
    print(f"  世代内已回填 T+7 样本: {res['n_ripe_samples']} 条"
          f"（世代内总样本 {res['n_all_samples']} 条，其余未到期）")
    print(f"  已攒不重叠周:          {res['weeks_accrued']} / "
          f"{res['weeks_required']}   还差 {res['weeks_remaining']}")
    print(f"  边界日期的数据证据:    {bev['line']}")
    print(f"  世代内有扫描的周:      {res['scan_weeks_in_cohort']}"
          f"（已过完 {res['calendar_weeks_elapsed']} 个整周，其中 {res['completed_weeks_scanned']} 周有扫描"
          + ("；还没有过完的周，按每周都扫描算"
             if res["pace_basis"] == "assumed_every_week" and res["eta_date"] else "")
          + f"；在路上 {res['weeks_in_pipeline']} 周、逾期 {res['weeks_overdue']} 周）")
    if res["eta_date"]:
        print(f"  预计到位:              ≈{res['eta_date']}"
              f"（{res['eta_calendar_weeks']} 周后，第 {res['weeks_required']} 周到 T+7）")
    print()
    if res["pool_note"]:
        print(f"  ⚠️ {res['pool_note']}")
        print()
    print("━" * 72)
    print(summary_line(res))
    print(fwd["line"])
    print(fg_fwd["line"])
    print(dim_fwd["line"])
    if res["ready"]:
        print()
        print("  该跑:")
        print(f"    {res['next_step']}")
    print("━" * 72)
    return 0 if res["ready"] else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == _FG_CHILD_FLAG:
        # F&G 子进程（由 `_FgChild` 拉起）：不走 run_tool / 外壳——结果是给父进程的 stdout JSON，
        # 崩了就是退出码非 0，由父进程渲染成 child_failed。**不装** `_install_sigterm_exit`：SIGTERM 保持系统默认
        # （立刻终止）——抛 SystemExit 会被 curl_cffi 的 C 回调吞掉（实测），临时目录由父进程删（见 `_FgChild`）。
        sys.exit(_fg_child_main(sys.argv[2:]))
    # v0.45.392：SIGTERM → SystemExit(143)。编排器 `run_step` 超时只 TERM 本进程（不是进程组）——
    # 转成 SystemExit 后 `main()` 的 `with` 才能连带终止 F&G 子进程；143 原样作退出码，编排器照旧记超时（124）。
    _install_sigterm_exit()
    if step_contract is None:
        # 没有 step_contract 就写不出外壳：只打 stderr，退出码 3（「无法判定」），不写 --out
        print(f"ic_rerun_readiness: 无法导入 step_contract（{_STEP_CONTRACT_IMPORT_ERROR}）—— 退出码 3，"
              "按「无法判定」处理；本次不写 --out", file=sys.stderr)
        sys.exit(3)
    # v0.45.355：未捕获异常 ⇒ 退出码 3（「无法判定」）+ `--out` 照样写出 status=error 的外壳。
    # 此前是 Python 默认的 1 = 本工具的「未就绪（正常，继续攒）」⇒ 崩溃被编排器记成正常
    # （实测：`--db <坏库>` rc=1、不写 --out、stdout 为空）。
    sys.exit(step_contract.run_tool("ic_rerun_readiness", main))
