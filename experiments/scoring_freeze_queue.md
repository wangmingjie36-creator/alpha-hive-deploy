# 评分冻结期队列（v0.45.757 起）

冻结声明与守卫：`ic_rerun_readiness._SCORING_FREEZE` / `_FREEZE_EXCEPTIONS`，测试
`tests/test_ic_rerun_readiness.py::TestScoringFreeze`。冻结起点 2026-11-09（v0.45.750），
到 IC 重跑出结果为止（闸门 2026-11-10 估 ≈2027-05-05，缺扫描的周顺延）。解冻由用户决定。

## 什么进这里

在 `final_score` 上游、**作废不为 0 条**、又**不是「当前数据是错的」**的改动——删通道、改权重、
退役 / 新增某蜂、换数据源但旧源没错、改聚合规则。这类改动冻结期内不进 main，记在下面，解冻后
**一次合入、只开一个世代**。

不进这里的：
- 不在 `final_score` 上游（账本、Alpha Bot、展示、期权页）——照常做；
- 能证明作废 0 条——照常做，并进当前世代起点当日（起点从 2026-11-09 出发，获批例外或日期更正会把它挪后；等价判据做法同 10-19 那批）；
- 真 bug（当前写进归档的数据是错的）——先问用户，点头后在 `_FREEZE_EXCEPTIONS` 登记并写明代价
  （「X/25 周 → 0/25，到期日 A → B」）。

## 条目格式

```
### <一句话>（登记日 YYYY-MM-DD，登记者 session / 分支）
- 改什么、动哪些文件：
- 为什么不能证明作废 0 条：
- 预期影响（哪些归档信号后移）：
- 分支 / 草稿位置（若已写好）：
```

## 队列

### 收盘后读到 CBOE 盘中陈旧文件的票，期权链改用 Yahoo（登记日 2026-11-24，登记者 session 07f3aaaf / main；用户当日定「登记冻结队列，解冻后合入」）
- 改什么、动哪些文件：`cboe_stale_intraday`（`cboe_options.official_price` 判出、`data_pipeline` 已拒收其标的价改取 yfinance）的票，其期权链派生量（P/C、`total_oi`、Max Pain、`options_score`、IV 期限结构、`quote_set`）目前仍读同一份陈旧 CBOE 文件。方案：这类票改取 Yahoo 链，OracleBee 与 BearBee 的 `options_bear` 随之变。预计动 `cboe_options.py`、`options_analyzer.py`、`data_pipeline.py`；**只限日报主流程，卖权账本 / 溢价页 / Alpha Bot 账本路径仍只认 CBOE**（预注册数据源，见 auto-memory `alpha-hive-alphabot-yf-fallback.md`）。
- **适用范围（2026-11-27 更正）**：本条只管「**当天**盘中生成、收盘后读到」的陈旧文件（`price_stale_intraday`）。文件隔了一个交易日以上就是另一条路径（`stale_vintage`）：整条 CBOE 链被弃，扫描**现有降级链已经改用 Yahoo**（`chain_source=yfinance`、`quote_set.source=none`），不需要本条改动。实测当天盘中陈旧 / 走 Yahoo 链的票数：11-20 = 9 / 2，11-23 = 16 / 2，11-24 = 0 / 17，11-25 = 0 / 18。
- 为什么不能证明作废 0 条：改的是 Oracle 的输入；上述范围在 11-20、11-23 分别有 9、16 只（共 30 只），输出的 `options_score` ⇒ `final_score` 与 `agent.OracleBeeEcho.*` / `bear.options_bear` 信号都会变。旧 CBOE 链并非「错」（与同一份文件里的价格是同一时刻），只是不是收盘口径，所以不满足「真 bug 例外」的「当前数据是错的」。
- 预期影响：`signal_archive.COHORT_SIGNAL_SCOPE` 需新增一代，范围同 v0.45.765（`agent.OracleBeeEcho.*` + `bear.options_bear`）；这些探索信号的分信号世代起点后移到合入首跑日。
- 解冻时要核实的事（2026-11-27 更新）：
  - ① 限流与耗时：11-24 / 11-25 各 17 / 18 只走 Yahoo 链，两轮扫描内日志无 429；并行阶段 1872 / 2067 秒，此前四个扫描日 847~921 秒（是否全由 Yahoo 链造成**待验证**；Step 2 超时为 30 只 × 180 = 5400 秒）。11-03 手工连取在 281 次后被掐的记录仍有效。
  - ② OI 护栏：生产的 yfinance 链路已带 `oi_check`（`oi_staleness`，v0.45.512 / 542），11-24 / 11-25 这批票全部 `judgeable=True`、`stale=False`，原先「需要加护栏」一句作废。Yahoo 与 CBOE 的 OI / IV 口径差异、同一只票序列是否可比仍**待验证**。
    - **OI 部分的一次实测（2026-11-29，v0.45.828，只读、一天样本）**：Yahoo 在大链上会把一部分合约的 OI 原文发成 `0`。NVDA 12-18：CBOE 有 OI 的 485 个合约里 170 个是 0，间隔 5 秒请求两次是同一批，按看涨 / 看跌、行权价远近、成交日都看不出规律，原因**待验证**。`oi_staleness` 只抓整体陈旧（有值的不到 25%），**抓不到这种部分缺口**。Yahoo 有 OI 的合约，数值与 CBOE 逐个相同。
    - **对评分的影响（11-27 这一场，感恩节后半天市）**：17 只 CBOE 停更、走 Yahoo 主链的票，按生产取链逻辑拉 Yahoo 主链，只把每个合约的 OI 换成 Nasdaq 的（Nasdaq 与 CBOE 在 6 只新鲜票上逐合约对过：5 只完全相同，NVDA 只是多列了合约），重算 `calculate_put_call_ratio` 与 `detect_unusual_activity`：**options_score 差 17/17 为 0**。评分 P/C 最大差 0.04（T 0.45→0.49、TMUS 0.75→0.71、CVX 0.86→0.89），没有一只跨 flow 档；看涨异动条数全部不变。评分链（4 个到期日、0.3～1.7× 行权价）里被记 0 的合约每只 0～21 个，多是成交极少的深度虚值。BILI 有 44 个合约没对上（只取了 Nasdaq 120 天内的到期日），不影响结论。脚本：会话草稿 `score_impact.py`，未入库。
    - **要盯的风险**：① 只测了一天；TMUS 0.71 离 0.7 档线只差 0.01，换一天可能翻档。② 停更票里若出现 NVDA 这类几千个合约的大链，缺口会大得多。③ OI 被记 0 时，异动规则 1（成交量 ÷ OI ≥ 5 且成交量 ≥ 200）会把普通成交判成新建仓、给 options_score 加分；这次被记 0 的合约成交量都够不到门槛，**没有发生**，但没有护栏挡它。
    - **Nasdaq 只能替换 OI**：它的期权接口没有 IV 与 Greeks，替代不了整条链；若解冻后要用，只能是「Yahoo 链 + Nasdaq OI」的混合。不过滤 P/C 的展示量已经这样补（v0.45.823 / 827，不在 `final_score` 上游）。
    - **IV 部分的实测（2026-11-29，v0.45.829，只读）——Yahoo 的 IV 系统性高于 CBOE，而且会经 iv_rank 进分。**
      - 同一合约、同一时刻对照（11-29 周日，14 只 CBOE 新鲜票，生产 fetcher 各取一次 CBOE 链与 Yahoo 链，ATM ±20% 的 call，已剔 Yahoo 求解失败值）：同合约 |差| 中位 2～11 个波动率点；按 `options_analyzer` 的 ATM IV 口径（照抄测量），Yahoo **14/14 偏高**，多数 +4～+6 点（MU +10.5，SPY +0.7）。⚠️ 周末样本：Yahoo 可能按变短的剩余期限重算，会放大差距，所以幅度只作参考，方向以下面交易日证据为准。
      - 交易日证据（生产自攒 IV 历史，按当天 `chain_source` 分组，扣同期一直用 CBOE 的对照组）：11-23→11-24 换到 Yahoo 的 15 只中位 +5.2%，对照组 +0.8%；11-24→11-25 换 Yahoo 的 2 只 +16.0%，对照 +3.9%；反向换回 CBOE 的两次各 −24.5%、−25.8%（对照 +3.9%、−10.7%）。单只差异大：T 29.6→37.9、VZ 26.4→35.1、BRK-B 22.0→27.7（低 IV 的票跳得最多）。
      - **进分路径**：`iv_rank` 的分子是当天 ATM IV、分母是自攒 IV 历史（`iv_history_{T}.jsonl`），这些票的历史几乎全是 CBOE 攒的 ⇒ **拿 Yahoo 的分子去比 CBOE 的历史**，与 v0.43.20 修过的「分子分母不同源」同一类。生产里最干净的自然实验是 VZ：11-24 Yahoo iv_rank 100、11-25 换回 CBOE 46、11-27 又 Yahoo 85。其余换源后刚切到真实 IV 口径的票不少直接顶到上沿：COST 100、JNJ 100、BRK-B 98、CRM 97、T 84（hv_proxy 时 9）。注意这几天与「hv_proxy → 真实 IV 自动切换」（上面 v0.45.821 那条）同时发生，单只票的跳变分不清各占多少；VZ 两种口径都是真实 IV，不受这个混淆。
      - iv_signal 档位（<20 / <40 / ≤70 / ≤85 / >85 ⇒ 1 / 2 / 3 / 2 / 1 分）会随之翻：周末对照里算得出真实 rank 的 9 只，Yahoo 与 CBOE 档位不同的 7 只（AMC、AMZN、META、MSFT、NVDA、TSLA、WMT；WMT rank 4→31）。
      - **还在继续污染**：11-24 起这些票每天把 Yahoo IV（4 位小数那些行）追加进自攒历史，CBOE 恢复后这些行仍在 63 天窗口里。
      - 与 OI 的结论不同：OI 缺口实测对 options_score 为 0；**IV 这条会动分**。解冻前要不要按「真 bug」申请例外（例如 Yahoo 链的日子不算真实 iv_rank、不写自攒历史），由用户决定；IC 重跑时至少按 (日期, 标的) 的 `chain_source` 切一份敏感性分析，同上面 iv_rank 口径那条的做法。脚本：会话草稿 `iv_compare.py`、`iv_jump.py`、`iv_rank_days.py`，未入库。
      - **用户 11-29 定：先不修、不申请例外**，与 11-27「逐行闸，不重置」同一思路：评分端不动；IC 重跑时按 (日期, 标的) 的 `chain_source` 逐行排除或分组做敏感性分析。理由：能想到的修法各带偏差（不算 iv_rank ⇒ iv_signal 回落中性 2 分，同样不真实；换算系数只有一个周末样本），又与 hv_proxy → 真实 IV 切换混在一起；影响面限于 CBOE 停更的票、只是期权维度的一个分项。⚠️ 自攒历史文件只有日期和数值、没有来源列，事后清理要拿 `.swarm_results_*.json` 的 `chain_source` 对日期（**待验证**能对全）。
      - **回看条件**（满足任一就重新评估要不要修）：
        - CBOE 停更连续超过约 10 个交易日（63 天窗口里 Yahoo 值占比过高）；
        - 受影响的票明显多于 11-25 的 17～18 只；
        - CBOE 恢复后：混着 Yahoo 偏高值的历史会让 CBOE 当天的 rank 偏低（如 VZ 11-25 的 46），这段反向偏差持续到 Yahoo 行滚出窗口（约两个月）——届时要决定 Yahoo 写进历史的那些行要不要单独处理。
  - ③「等源站夜里补刷 / 次日补取 CBOE」：11-27 实测，11-23 停在盘中的 16 只里 13 只仍停在 11-23；JNJ、VZ 补过后又停，NEE 恢复。不能指望夜间补刷；这些停住的文件里没有收盘链可补取。
- 分支 / 草稿位置：无，未写代码。证据与成因见 auto-memory `alpha-hive-cboe-stale-intraday.md`。

## IC 重跑时须处理的已知口径混合（不是待合入的改动，不开世代）

### `final_score` 跨 11-20 ~ 12 月初混了两种 iv_rank 口径（登记日 2026-11-27，登记者分支 claude/iv-rank-real-gate / v0.45.821；用户当日定「逐行闸，不重置」）
- 发生了什么：v0.43.18 起自攒的真实 IV 历史（`iv_history.IV_RANK_MIN_DAYS` = 63 条）陆续攒满，`options_analyzer` 按票**自动**从 `hv_proxy`（当前 HV 在 HV 历史里的排名）切到 `real_iv_{N}d`（今日 IV 在自攒 IV 历史里的排名）。没有代码改动，是数据条件触发。生产库只读计数（`options.iv_rank_is_real` = 1 的票数）：11-20 1 只、11-23 4、11-24 11、11-25 22；剩下 8 只（TMUS / BILI / ENPH / NEE / NFLX / SNOW / TMO 差 1~2 条，VKTX 差 4 条）约 12 月初切完。
- 为什么影响 `final_score`：iv_rank 经 `options_analyzer` 的 iv_signal（0~3 分档：<20 / <40 / ≤70 / ≤85 / 其余）进 OracleBee `options_score` ⇒ `final_score`；BearBee 也读它。同一只票切换前后档位口径不同；同一天不同票口径也可能不同。
- 为什么不登日期边界：切换按票陆续发生，没有单一边界日；在冻结期登边界会把 IC 闸 2/25 → 0/25（到期日 ≈2027-05-05 顺延），且边界后几天仍混着 hv_proxy 行。用户 11-27 选不重置。
- IC 重跑时怎么做：主结果照常用当前世代全部样本；**另跑一份敏感性分析**——按同一 (日期, 标的) 的 `options.iv_rank_is_real` 切开（0 / 1 / 缺），看 `final_score` IC 在两种口径下是否同号、量级是否相近。结论不一致时如实报告两种口径，不挑一个。
- 已做的部分：`options.iv_rank` / `options.iv_percentile` 自身的探索性 IC 已由 `signal_archive.REAL_OBSERVATION_GATES` 逐行只用真实 IV 口径（v0.45.821）。
- 各口径在 iv_signal 档位上实际差多少：**待验证**（真实口径生效那天 hv_proxy 值没算，不能逐行对照；要量化须用同一天的 HV 历史重算 hv_proxy，只读、不写回）。

### CBOE 停更且 yfinance 也取不到时，日报期权字段改用纳斯达克全链兜底（登记日 2026-12-07，登记者分支 claude/project-thread-00r0ra；用户当日定「只做告警，兜底进冻结队列」）
- 现状：2026-11-23 起约 16 只票的 CBOE 文件停更一两周（多停在 11-20 / 11-23 / 11-24），走 `stale_vintage` ⇒ 整条 CBOE 链被弃、降级到 Yahoo。12-04 yfinance 20 次请求 19 次 429，降级链也断，`iv_current` / `iv_skew_ratio` / `put_call_ratio` 只有 14/30（day_health 判 CBOE 与 yfinance 同时 `source_outage`）。同日已加「CBOE 停更」P1 与卖权账本不可得占比 P2（只观测，不改分数）。
- 改什么、动哪些文件：CBOE `stale_vintage` 且 Yahoo 链也取不到（429 / 空链）的票，期权链改取 `api.nasdaq.com/api/quote/{T}/option-chain` 全链（`pc_near_nasdaq.fetch_one` 已能取一只票全部到期日、带每轮 canary 与 `AS OF` 交易日核对），喂给现有 P/C、IV、偏度计算。预计动 `cboe_options.py` / `options_analyzer.py` / `data_pipeline.py`，可能复用 `pc_near_nasdaq.py` 的取数与护栏。**只限日报主流程**：卖权行权价账本、溢价页仍只认 CBOE（预注册数据源）；接货账本的纳斯达克范围不变（只盯市 / 盘中买回）。
- 为什么不能证明作废 0 条：这些票此刻的期权字段是缺失，兜底后变成有值 ⇒ OracleBee `options_score`、BearBee `options_bear` ⇒ `final_score` 都会变；缺失并不是「当前数据是错的」，所以不满足真 bug 例外。
- 预期影响：与上面「改用 Yahoo」那条同一批信号（`agent.OracleBeeEcho.*` + `bear.options_bear`）需新开一代，分信号世代起点后移到合入首跑日；两条最好一起合入、只开一个世代。
- 解冻时要核实的事：① 纳斯达克 IV 字段的口径（是否与 CBOE 同为年化隐含波动率、bid/ask 中间价还是成交价）**待验证**——目前只对过 OI（11-28：6 只新鲜票逐合约 5 只完全相同）；② 一只票一个请求，30 只的耗时与是否被封（403 / 429 ⇒ 整步停，同 `pc_near_nasdaq`）；③ 届时 CBOE 停更是否仍在（看「CBOE 停更」P1 是否还天天响）。
- 分支 / 草稿位置：未写代码。
