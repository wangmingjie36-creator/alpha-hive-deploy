#!/usr/bin/env python3
"""F&G 组合层敞口控制门 前瞻检验（预注册，v0.45.262，2026-09-15）

问题
----
`BuzzBeeWhisper` 把 F&G 当逐标的情绪信号用（当天全池同一常数加进逐标的连续分数，
再过类别阈值判方向）已实测证据不支持——顺周期（生产现状）明显是"顺周期/去掉/逆周期"
三种处理里最差的，去掉和逆周期几乎没有差距，且全部差距远未过检验（15 周，
本仓功效标准要 ~25 周，见 [[alpha-hive-power-analysis]]）。更根本的问题是结构性的：
F&G 是当天全池唯一一个常数，加到逐标的连续分数上不改变横截面排序（秩相关对同一常数
平移不变），它唯一的效应来自"谁卡在类别阈值附近被推过还是推不过"——本质是往阈值分类
里注入噪音，跟顺/逆周期无关。CNN 官方把 Fear & Greed Index 设计成大盘/组合择时工具，
不是逐标的选股信号——用错了层次。完整推导见 auto-memory `alpha-hive-fear-greed-dead-wire.md`。

`paper_portfolio.CONFIG["fg_exposure_gate"]`（v0.45.262 新增，默认 `enabled=False`）把
F&G 挪到它真正适用的层次：组合层的仓位敞口控制——极度贪婪日新开多头减仓、极度恐惧日
新开空头减仓（只收紧顺势方向，不给逆势方向加仓），完全不触碰任何标的的评分或方向判定。

为什么是前瞻而不是直接改
------------------------
这个假设至今**一次都没有真实运行过**（`enabled` 从落地起就是 `False`），没有任何样本内
证据可用——不像共振加成那次还有半年生产数据可供事后分析（v0.45.242）。唯一诚实的验证
方式是让它先在沙盒里跑一段真实前瞻期，而不是凭理论推导直接把 `enabled` 改成 `True`。

────────────────────────────────────────────────────────────────────
预注册（2026-09-15 写死，早于任何前瞻样本；改动须在 CHANGELOG 标「事后」并写理由）
────────────────────────────────────────────────────────────────────
样本  前瞻窗口 = [FORWARD_START, 今天)（`FORWARD_START` = 登记次日 2026-09-16）内，
      `paper_portfolio` 真实产出过 `report_snapshots/*.json` 的交易日
      （`paper_portfolio._all_snapshot_dates()`）。
变体  A（baseline）= `run_replay({}, ...)`，即当前生产默认配置（`fg_exposure_gate.enabled=False`）；
      B（treatment）= `run_replay(FG_GATE_TEST_CONFIG, ...)`，`enabled=True`，其余参数逐字节等于
      `paper_portfolio.CONFIG["fg_exposure_gate"]` 落地时写的默认值（`extreme_fear=25` /
      `extreme_greed=75` / `long_size_mult=0.5` / `short_size_mult=0.5`）——测的是"把默认参数
      打开会怎样"，不是另找一组参数调优（调参本身需要更多证据支撑，不在这次范围内）。
      两者都用**真实** `paper_portfolio.run_replay`，各自独立沙盒 state_dir，不碰生产状态。
      【事后修订 v0.45.410，2026-10-04 —— 改的是重放读到的行情**从哪来**，不是判定规则】
      重放用的日线原先每次运行都向 Yahoo 现取（v0.45.391 起每个标的整段一次）。行情是本检验唯一每次现取的输入
      （种子与锚点已冻结），也是唯一慢、会失败的环节：10-03 实测 `run()` 13.7s 里 13.35s 是 22 个标的串行下载，
      重放本身约 0.2s；Yahoo 拒绝整段请求时退回逐次直连，次数与快照天数成正比（10-03：182 次 / 11 个快照日，
      终期约 2,500 次）⇒ Step 11 给 F&G 的 45s 预算越往后，任何降级日都越不可能跑完（09-21/24/30、10-01 已被
      60s 看门狗杀过）。修订 = 前瞻 `run()` 的日线来自回放行情库（`replay_ohlc_store`，`PATHS.replay_ohlc_state`）：
      某天的日线在两次**不同美东日期**的下载里逐字段相同、且早于较早那次下载的日期 ⇒ 落定，此后从库里读；每次只
      补下最近一段（与已落定段重叠 10 天）。已落定后 Yahoo 又改了（拆股回溯复权 / 数据修订）⇒ 沿用库里的值、报出
      次数（用户 10-04 定）；「改了」同样要两次不同美东日期的观察一致才算（同版二次检查补，防单次响应漏一天被永久
      误报）。下载失败时，完全落在已落定段内的请求照样由库回答，直连只剩最近几天。
      与改动前唯一的差别：首次落定之后被 Yahoo 改过的日线，现在读首次落定的值、原先读运行当天的值。A 与 B 读同一份，
      两者之差的定义不变；库里的值是生产跑完约一天内下载的，比几周后重取更接近生产当时的输入（拆股后重取拿到的是
      全段复权价，生产当时看到的是复权前的）。⚠️ 拆股时还没落定的最近 1~3 天会按复权价落定，在已落定段末端留一个
      假跳空（不在拆股日、生产没见过）；拆股会以修订出现在进度行里，届时需人看（`replay_ohlc_store` docstring 有细节）。
      `--rehearse` / `--insample` 照旧现场下载。
      **未动**：窗口、变体、统计量、检视点、α、盲化、自证（阈值、分母、四元组、逐日重锚）、种子、锚点。修订依据是
      计时剖析与取数计数（`run()` 的输出只看了进度行与取数计数），没有算或看任何周度差 / 效应量（`decide()` 从未走到
      出统计量的分支，2/15 个合格周）。
      【事后修订 v0.45.415，2026-10-05 —— 改的是重放读到**哪一天版本**的行情，不是判定规则】
      v0.45.410 把首次落定的日线冻结；二次检查实测拆股时它与生产、与现取都对不上：生产 `_check_exit` 每天重扫入场以来的
      全部日线、对比复权前的止损止盈价，拆股后第一天把多头记成假止损（−7%）、空头记成假止盈（+15%），出场日倒填到入场后
      第一天（生产自己的 bug，另立任务修）；冻结的库在落定段末端留一个假跳空、提前几天假出场；现取把拆股前每一笔都按复权价
      重放。修订 = **时点数据**：每根已落定的日线带版本，生效日 = 第一次下载到新值的美东日期（用户 10-05 定，拆股与数据
      更正通用）；重放第 d 天用生效日 ≤ d 的最新版本，没有就用首次落定的值（`run_replay` 逐日把 d 告诉回放窗口）。「改了」
      仍要两次不同美东日期的观察；有嫌疑当天整段补下、之后整段直到确认，窗口里每个日期都得到新版本；拆股时还没落定的缺口日，
      旧版本取嫌疑出现前最后一次下载（只有一次观察，用户 10-05 接受——不可能再有第二次复权前的观察）。效果：A 逐笔复现生产
      （包括生产那笔假交易），B 在生产当时的数据下做反事实。没有任何修订时与 v0.45.410 逐字节相同；08-01 起 30 个标的
      没有拆股（10-05 查），已有历史不受影响。
      **未动**：窗口、变体、统计量、检视点、α、盲化、自证、种子、锚点。修订依据是读代码与合成世界的拆股模拟（自证率与取数
      计数），没有算或看任何周度差 / 效应量。
      【事后修订 v0.45.852，2026-12-03 —— 改的是生产的**仓位规模**（按日期生效），不是判定规则，本文件代码未动】
      用户 12-03 定：纸面组合新仓规模自 2026-12-04 起 ×0.5（`paper_portfolio.CONFIG["size_scale_schedule"]`，
      理由与回放依据在该键上方注释与 `changelog.d/0.45.852.md`）。直接改 `vol_target` 的三个数会让窗口内已发生的
      每一笔仓位金额都对不上、自证恒红，所以做成按开仓日生效：重放 12-04 之前的日期逐字节不变（改动前后两次沙盒
      重放 09-04~12-02 逐行相同），12-04 起 A、B 两臂与生产同乘 0.5（同一个 `run_for_date`）。
      对本检验的影响：12-04 之后的周，A − B 的周收益差随仓位同比缩小约一半（门的乘数作用在更小的基数上），
      合格周照常累计、判定规则不变，但**同样的真实效应更难过线**——这是用户接受的代价，不为此调 α、检视点或统计量。
      **未动**：窗口、变体、统计量、检视点、α、盲化、自证（阈值、分母、四元组、逐日重锚）、种子、锚点。
      修订依据是纸面账本的已平仓交易与仓位规模的沙盒回放（`fg_exposure_gate.enabled` 始终为 False），
      没有运行本检验，没有算或看任何周度差 / 效应量。
自证  （前提，不满足即"无法判定" exit 3）A（baseline）重放出的"窗口内新开仓位"集合
      （`(ticker, entry_date, direction, round(size_usd,2))` 四元组）与生产**实际记录**的
      `paper_portfolio_state/`（`closed_trades.jsonl` ∪ 仍在场的 `positions.jsonl`，
      entry_date 落在窗口内的那些）重合比例 >= SELFPROOF_MIN_RATE=0.95。
      ⇒ 若评分链、`paper_portfolio.CONFIG` 其它参数、或本身的重放机制在期间被改动，
      这里会红，而不是静默算出一个没意义的数。
      【事后修订 v0.45.297，2026-09-21 —— 改的是自证的**前提**，不是判定规则】
      原设计里 A/B 沙箱从**空状态**（本金 5 万、无持仓、无历史平仓）起跑，而生产在窗口首日
      已带着累计已实现盈亏、在场持仓与历史平仓记录。仓位基数 `nav = cash + Σ size_usd`
      是**状态**，所以空沙箱重放的 `size_usd` 与生产逐分对不上：首次拿到真实前瞻样本
      （09-16~09-18，3 个快照日）就报「精确 0/8」，而决策层 (ticker, date, direction) 实为 8/8。
      这是自证的**设计缺陷**，不是评分链变动——播种后前瞻窗口 8/8、历史窗口 5/5 与 13/13，
      故意改 A 的配置则全部变红（数据见 CHANGELOG v0.45.297）。
      修订 = A/B 两个沙箱都从「生产在窗口首日前一交易日收盘」的状态起跑：
      `experiments/fg_gate_forward_seed/` 冻结了 meta / positions / closed_trades 三个文件
      （逐字节取自 `SEED_SOURCE.json` 记录的提交，附 sha256）。`equity_curve.jsonl` 刻意不播——
      它只写不读，播进去会让窗口前的周也进统计量。
      **未动**：窗口、变体 A/B、统计量、检视点（15/30）、α、盲化、SELFPROOF_MIN_RATE、四元组键。
      修订时前瞻样本仅 3 个快照日，且从未计算或查看任何效应量，修订不受结果影响。
      【事后修订 v0.45.396，2026-10-03 —— 改的是四元组第四元的**取法**，不是判定规则】
      第四元原文写 `round(size_usd,2)`。`ClosedTrade` 没有 `size_usd`，实现对已平仓取 `shares × entry_price`、
      对在场仓位读 `size_usd`，假定两者对同一笔相等——不相等：下单时 `shares = round(size_usd/entry_price, 4)`，
      取整误差 × entry_price 让两者差 1~6 分。同一笔一边已平、一边仍在场时键就错开，而这每天都会发生：
      Step 11 在生产当天扫描**之后**跑，生产已把当天到期的仓位平掉，A 的重放窗口 [FORWARD_START, today)
      不含当天。09-30 12/13、10-01 14/15、10-02 13/16 的精确层失败**全部**是这一类——10-02 那 3 笔
      （ABBV/MU/NVDA 当天 TIME 止损）两边 `shares`、`entry_price` 逐位相同，只是一边读 `size_usd`
      4062.39/1016.64/1176.80、一边算出 4062.40/1016.61/1176.81；次日 A 重放到那天、两边都已平仓，键又对上
      （today=10-03 时 19/19）。`--rehearse` 同因：历史窗口的仓位在生产里早已平仓、在演练里仍在场
      （09-09~16 2/5、09-14~19 5/13、09-16~19 3/8；v0.45.297 当时双方都在场，所以是 5/5、13/13、8/8）。
      修订 = 两边一律取 `round(shares × entry_price, 2)`：两种记录都有的两个字段、同一个算式，键与仓位是否
      已平仓无关。分辨率是 max(1 分, entry_price × 1e-4)（$1000 的票约 10 分）——账本里 `shares` 只存 4 位
      小数，已平仓那一行本来就只有这个精度，原实现对已平仓一直如此，只是在场仓位从 1 分降到同一水平；没有
      容差参数，两边仍是精确相等。修订后上面三个演练窗口回到 5/5、13/13、8/8，10-02 的前瞻窗口 16/16。
      同版只增诊断、不进判定：自证另报 `a_only_entries`（A 开了、生产没开的仓位数，决策层三元组）——
      09-24 生产被 yfinance 限流、当天不出场也不开仓，A 开了 CVX/NFLX/TMUS/VZ 四笔空头；召回式的自证
      看不见它们，但它们（最迟 10-08）平仓后会把已实现盈亏带进 A 的仓位基数，金额层届时会**真实地**掉下来。
      **未动**：窗口、变体、统计量、检视点、α、盲化、SELFPROOF_MIN_RATE、分母（仍只数生产记录）、决策层定义。
      修订是在**只重放 A** 的基础上定的（诊断脚本与 `--rehearse`）；修订后用 `run()` 核对时输出按盲化只有进度
      与自证率，没有算或看任何周度差 / 效应量；`decide()` 自 FORWARD_START 起从未走到出统计量的分支（修订时
      2/15 个合格周）。修订不受结果影响。
      【事后修订 v0.45.408，2026-10-03 —— 改的是自证里 A 的**产生方式**，不是判定规则】
      连续重放的 A 一旦与生产在某天良性分歧，就再也追不回来：09-24、09-25 生产 paper_portfolio 被 yfinance
      限流（`_fetch_ohlc` 成批失败），当天不出场也不开仓，A 照常开了 CVX/NFLX/TMUS/VZ 四笔空头。按 10-02 收盘
      盯市 +$239，它们（最迟 10-08）平仓后 A 的仓位基数比生产多出这笔盈亏，此后每一笔偏 $3.6~19（≫ 分辨率
      $0.10）⇒ 精确层永久低于 95%，检视点上出不了结论；自 08-27 有日志以来这样的生产故障日已有 2 天，不是一次性。
      修订 = 自证的 A 改为**逐日重锚**：每个快照日从生产在那天之前最后留下的状态起跑、只跑那一天，各天的开仓
      并起来照原样（四元组、阈值、分母只数生产记录）与生产账本比。锚点 = 冻结种子（第 1 段）+ 冻结锚点
      （`fg_gate_forward_seed/anchors/`：代码仓库时代 09-16~09-25 的 6 个状态，那段历史已不会再变，冻结理由同
      v0.45.297）+ 数据备份仓库（`PATHS.data_backup_repo`，阶段 5 之后生产状态只提交到这里，编排器 Step 14 在
      Step 11 之后跑，Step 11 用到的最晚锚点总在库里）。同一日期出现在多个来源里必须逐字节相同，否则无法判定
      ——不一致说明状态被改过（用户 10-03 定）；备份仓库缺失 / 浅克隆同样无法判定，**绝不退回连续重放**。
      备份某天没提交 ⇒ 那几天从更早的锚点连续重放（只会更严）；生产某天根本没跑组合（净值曲线里没有那天）⇒
      那天不重放、不比对；锚点状态坏了（现金 NaN 等）⇒ 不当锚点。三种缺口都报出来。
      （同版二次检查补：备份仓库与冻结锚点**零重叠**——历史丢了被重建——⇒ 无法判定，所有重叠日每次都逐字节核；
      状态历史出现**回退**（恢复 / 回滚 / 乱序补跑，`last_run_date` 比之前出现过的还早）⇒ 无法判定，因为「每个日期
      取最后一个状态」此后会取到生产已弃用的状态；单日段的锚点比生产前一次运行还旧也报出来；失败原因带上锚点缺口。
      ⚠️ 人工修复生产状态后要**立刻**跑一次数据备份：修复若落在当天 Step 14 之后、下一次运行之前，修复后的状态
      永远不会入库，修复后第一天会从修复前的锚点起跑、对不上。）
      **统计量用的 A / B 仍从冻结种子连续重放**：逐日把 B 拉回生产状态会每天抹掉门的累积效应，等于换了估计量
      （`tests/test_fg_exposure_gate_forward_test.py::TestTheStatisticStaysContinuous` 钉住）。连续 A 的复现率
      降为诊断（`selfproof_continuous`），照报不判。
      09-23 约定的启用条件（精确层 <95% 且决策层 ≥95%）在修订时**尚未实测成立**（v0.45.396 后为 16/16）：是按机制
      推算必然成立，用户 10-03 决定立即启用。自证每次都从头重算整个窗口，启用时点不改变任何判定。
      原型实测（只重放 A）：前瞻窗口 19/19；09-08~15 8/8；09-01~04（09-03~05 七次组合行为改动 + NaN 现金状态）
      精确 0/7、决策 2/7——逐日重锚照样会红，不是恒绿。
      **未动**：窗口、变体、统计量、检视点、α、盲化、SELFPROOF_MIN_RATE、分母、四元组、种子。修订只基于 A 的重放，
      没有算或看任何周度差 / 效应量（`decide()` 从未走到出统计量的分支，2/15 个合格周）。
      【事后修订 v0.45.503，2026-10-16 —— 改的是**样本里少一天**，不是判定规则】
      2026-10-12 生产扫描遇本机出站故障、30/30 只全源 FALLBACK；生产纸面组合当天读的是零价 / 样本链上的快照，
      0 开 0 平。10-13 该日由事后整日重放补算并**覆盖**了 `report_snapshots/*_2026-10-12.json`（v0.45.484）——
      此后重放读到的是生产当天从没见过的快照：A 会开出生产没开的 VKTX 空单（a_only 诊断随之变动），B 同理。
      修订 = 前瞻 `run()` 的快照日剔除 `signal_archive.FORWARD_TEST_EXCLUDED_DAYS`（目前只有 10-12），两臂的连续
      重放与逐日重锚自证都不跑那天；输出 `forward_test_excluded_days` 照实列出。逐日重锚不受影响：10-13 那段的
      锚点是生产 10-12 跑完后的状态（不比生产前一次运行旧）。维度 IC / 共振加成两份预注册已在 v0.45.484 同样排除。
      **未动**：窗口、变体、统计量、检视点、α、盲化、自证（阈值、分母、四元组、逐日重锚）、种子、锚点。
      修订依据是写回前后的自证对照（判定用的 26/26 不变、只有不进判定的 a_only 12 → 9）；按盲化只看了进度与自证率，
      `decide()` 从未走到出统计量的分支（修订时 4 个合格周），修订不受结果影响。用户 2026-10-16 决定。
      【事后修订 v0.45.509，2026-10-16 —— 改的是自证里 A 在**故障日**的行情输入，不是判定规则】
      10-14 生产纸面组合的 `_fetch_ohlc` 全部被限流（YFRateLimited）：当天 0 出场、11 只持仓按入场价估值，4 笔新仓
      （ENPH/TMUS/T/QCOM 空）按没扣掉 DELL/NEE/NVDA/SNOW 四笔出场（−$444.53）的净值基数 50506.04 定额。逐日重锚的 A
      有日线，当天就把那四笔平掉、基数 50061.51 ⇒ 四笔金额恰为生产的 0.99120 倍，标的 / 日期 / 方向全对：28/32、
      决策层 32/32，无法判定。生产按代码照常执行了一个没有数据的日子，重放用了生产当时没有的数据——两边都没错，但这样
      的自证在检验「重放能否复现生产」之外，还在检验「生产那天有没有行情」，而后者不是本检验要问的。09-24/25 是同一
      形状（生产 0 平 0 开，A 多开 4 笔，进 a_only）。
      修订 = 自证的逐日重锚段在生产日线取不到的那天，对那几只（或全部）标的按「没有日线」重放
      （`paper_portfolio.replay_ohlc_mask`：`_fetch_ohlc` 返回 `{}`，与生产那天直连失败拿到的一样）。遮哪天只认两个来源：
      ① 生产净值行的 `ohlc_unavailable`（v0.45.509 起生产自己写：本轮每次请求都抛异常的标的）；② 此前的故障日，
      由日志取证登记在 `HISTORICAL_OHLC_OUTAGES`（09-24、09-25、10-14，一律全部标的；10-12 已整天排除，不重复登记）——
      登记表封闭，之后的故障日只能由生产净值行自己说。取到过也失败过的标的（`ohlc_partial`）**不遮**、只报；
      净值行有故障形状（有持仓、未实现盈亏恰为 0）却两处都没记的日子也只报、不遮，失败原因里点名。
      **统计量用的连续 A / B 不遮**：它们估计的是「门开 / 关」在真实行情下的差，遮掉等于换估计量
      （`tests/test_fg_selfproof_ohlc_outage.py::test_statistic_arms_are_never_masked` 钉住）。
      修订前实测（只重放 A，用户 10-16 先看了诊断再批）：10-14 段遮掉后 4/4 逐笔复现、净值行逐字节同生产；09-24/25
      两段 0/0 且净值行逐字节同。修订后 `run()`：自证 32/32、决策层 32/32、a_only 11 → 0；状态 not_ready（4/15 合格周）。
      **未动**：窗口、变体、统计量、检视点、α、盲化、SELFPROOF_MIN_RATE、分母、四元组、种子、锚点。按盲化只看了进度与
      A 的复现计数，`decide()` 从未走到出统计量的分支（修订时 4 个合格周），修订不受结果影响。
      （v0.45.535 起生产纸面组合在「每一只持仓日线都取不到」时整天跳过、不写净值行 ⇒ 这类日子自证按「生产没处理」不重放
      （`production_unprocessed_dates`）；遮罩只剩部分标的取不到、且生产照常跑了的日子。历史三天早于该规则，重放里经
      `replay_ohlc_mask` 豁免、照当时的行为复刻。不是对本检验的修订：没有改任何规则，只是生产行为变了。）
统计量 两个变体各自的 `equity_curve.jsonl` 按 ISO 周取"本周首个交易日 NAV"，相邻两个
      取值点间的百分比变化即该周收益率；ΔNAV_pct = B周收益率 − A周收益率。
      非极端 F&G 日两个变体的仓位应逐笔相同 ⇒ 多数周 ΔNAV_pct=0——这是**预期正常**，
      不是异常，会稀释均值、需要更多周才能检出效应，不代表实现有问题。
      对周序列做单侧 t 检验（H1：均值 > 0，即敞口门让组合更好）。不用横截面 IC——
      敞口门改的是仓位大小、不改排序，横截面秩相关在这里没有意义。
      【事前实现对齐 v0.45.323，2026-09-23 —— 不改任何规则】
      上一句写的是「单侧 t 检验」，实现却用 `ic_diagnostics.normal_two_sided_p`（正态近似）换算 p。
      现改为 t(n−1)（`scipy.stats.t.sf`，与共振加成姊妹检验同一实现）。窗口、变体、统计量的定义、
      检视点（15/30）、α、盲化、自证全部未动。修订时离中期检视（15 个合格周，最早 2026-12-28）
      还远；同日另一 session 实测本检验为 `cannot_judge`（自证 8/10，见 auto-memory
      `alpha-hive-fear-greed-dead-wire`），`decide()` 从未走到出统计量的分支，修订人也未计算或查看任何
      效应量，修订不受结果影响。
      影响（两次检视合计误报率，Monte Carlo 30 万次）：iid 正态周差 0.066 → 0.055；多数周为 0 的
      零膨胀情形 0.057 → 0.046。结论翻转只发生在 t 落在 z 与 t 临界值之间的窄带（有效应时约 0.1–3%）。
检视  成组序贯两次，按**时间顺序最先攒到的**前 N 个合格周计算：
        中期  N=15  单侧 p < 0.02   → 确认
        终期  N=30  单侧 p < 0.045  → 确认；否则 → 未确认（结案）
      两次合计单侧 α ≈ 0.06。**N 高于共振加成那次（10/20）是明确写出的估计，不是算出来的**：
      极度恐惧/贪婪日历史约占 15% 交易日（CNN 141 天 21 天 <25，[[alpha-hive-fear-greed-dead-wire]]），
      远比共振加成"天天都有效应"稀疏，多数周 delta=0 会拉长检出所需的周数——没有做严格功效分析
      （本身就没有先验效应量可供估计），这里选的是"比共振加成更保守"的直觉调整，如实记录，
      不假装精确。
盲化  未到检视点时只报进度（合格周数、自证率），**不输出任何效应量**；中期未过线同样
      只报"未过中期界，继续"。
结论  确认 → 评估把 `fg_exposure_gate.enabled` 改 `True`（这会改变纸面组合的真实交易，
      需要 paper_portfolio 自己的 `run_replay` 对比新旧参数、用户拍板，不是本脚本自动执行）。
      未确认 → 保持默认关闭，登记结案，勿再拿这轮样本内证据提议打开。
附带  （不参与判定）敞口门实际调整过的仓位笔数与调整方向分布、这些笔已平仓部分的
      已实现盈亏对比（仅描述，非统计检验）。
      【事后修订 v0.45.300，2026-09-21 —— 让实现对齐上面「盲化」一条，不改任何规则】
      这条附带统计原先在 `evaluate()` 里于 `decide()` **之前**就写进了返回字典，未出结论时也会随
      `--json` 或直接调用 `run()` 带出（`decide()` 的 docstring 早写明「盲化在数据结构上，不在打印上」，
      `evaluate()` 自己没守）。它不是无害的描述：平仓盈亏 = `size_usd × net_pct` 与仓位严格成正比，
      门只缩仓、不动方向和出场，所以 B 在每笔被调整单上的盈亏恒为 A 的一半，`pnl_sum_b − pnl_sum_a`
      就是这部分效应的方向与大小——正是「盲化」要藏的东西。现在只在出结论（confirmed / not_confirmed）
      时才放进返回字典；样本内（`--insample`，本就不盲化）不变。信息只减不增，不影响任何判定。
      修订时窗口内 F&G 读数为 26/29/29（都在 25~75 之间），门从未触发、B ≡ A，该字段此前必然是
      0 笔 / 0.00——没有效应量经这个出口泄漏过。
      【二次检查 v0.45.308，2026-09-22 —— 上一版两处描述不精确，更正如下，机制结论不变】
      ⚠️ 「B 在每笔被调整单上的盈亏恒为 A 的一半」不精确：门直接调整的那一笔上确实约为一半
      （成本模型对名义本金的百分比与仓位无关，pnl=size×net_pct 严格成正比）；但 `_adjusted_trades`
      判据是「同一笔的 shares×entry_price 在两变体不同」，一旦 A/B 因**更早**一笔被门调整过的仓位
      而现金基数分叉，之后「正常」（未被门调整）的仓位大小也会因基数不同而产生残余差异，
      同样被计入「被调整」——这些笔的盈亏比不是精确的 1:2。方向与量级仍指向效应，只是不精确。
      ⚠️ 「`equity_curve.jsonl` 只写不读」不精确：`run_for_date` 会先读入已有行再去重追加重写
      （避免同日重跑产生重复行），只是**不参与任何开仓/出场决策**。不播种它的理由不变：
      带着窗口前的净值行会让窗口前的周也进入统计量。

样本内复核：`--insample` 在 `FORWARD_START` 之前的历史窗口上跑同一套 A/B 重放
（此时 A 的自证对象是"整个历史"而非"前瞻窗口"）。**它就是生成假设的那份数据，
只供复核报告数字与检查代码机制，不能拿来确认**——F&G 敞口门此前从未真正运行过，
这不像共振加成还有"半年生产分数"可供样本内探索，这里的 `--insample` 更多是自证脚本
本身没写错，而不是提前偷看效应。

用法
----
    /usr/local/bin/python3 experiments/fg_exposure_gate_forward_test.py            # 前瞻（默认）
    /usr/local/bin/python3 experiments/fg_exposure_gate_forward_test.py --json
    /usr/local/bin/python3 experiments/fg_exposure_gate_forward_test.py --insample
    /usr/local/bin/python3 experiments/fg_exposure_gate_forward_test.py --rehearse 2026-09-09 2026-09-16
    /usr/local/bin/python3 experiments/fg_exposure_gate_forward_test.py --build-seed   # 一次性；拒绝覆盖
    /usr/local/bin/python3 experiments/fg_exposure_gate_forward_test.py --build-anchors   # 一次性（v0.45.408）；拒绝覆盖

`--rehearse SINCE BEFORE`（v0.45.297；v0.45.408 起同样逐日重锚，锚点 = 代码仓库历史 + 数据备份仓库）：自证演练。对任一窗口，从 git 现取「窗口首日前」的生产状态播种，
**只重放 A**、报复现率。不跑 B、不算周度差、不出任何统计量，因此没有泄漏效应量的风险。
任何人改了 `paper_portfolio` 或评分链之后，一条命令即可确认「A 还能不能复现生产」——这正是
本检验预注册前缺失的那个「先见过绿」的动作。需要完整 git 历史（浅克隆会明确报错，不会给假结果）。
⚠️ 在没有 `pheromone.db` 的 worktree 里跑，波动率查找会全部退回 `tier_fallback`，得到
「决策层对、金额层错」的假红——请在主 checkout 或设 `ALPHA_HIVE_DB_PATH` 指向真库。

种子核验（独立于本脚本）：`git show <SEED_SOURCE.json 里的 commit>:paper_portfolio_state/<文件> | shasum -a 256`
应与清单里该文件的 sha256 一致。

承载物：`ic_rerun_readiness.py` 每周被只读诊断任务调用，其摘要行会带上本检验的进度
（`status_line`），攒够周数时显著提示来跑本脚本。

退出码：0 = 已到检视点并给出结论（`--rehearse`：自证通过）/ 1 = 未就绪（正常）/ 3 = 无法判定
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# v0.45.323：模块级导入，不放进函数里——scipy 缺失时 `ic_rerun_readiness` 每个交易日加载本脚本
# 都会渲染出「无法判定：ModuleNotFoundError」那一行；放进函数则要等到检视点当天才炸。
from scipy import stats as _scipy_stats

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 代码锚点：import 仓内模块

from ic_diagnostics import basic_stats  # noqa: E402

# ── 预注册常量（改动 = 事后，须在 CHANGELOG 说明；测试钉住）──────────────────
FORWARD_START = "2026-09-16"
LOOKS: Tuple[Tuple[int, float, str], ...] = ((15, 0.02, "中期"), (30, 0.045, "终期"))
SELFPROOF_MIN_RATE = 0.95
FG_GATE_TEST_CONFIG: Dict = {
    "fg_exposure_gate": {
        "enabled": True,
        "extreme_fear": 25,
        "extreme_greed": 75,
        "long_size_mult": 0.5,
        "short_size_mult": 0.5,
    },
}

STALE_DAYS = 21  # 登记后这么多天仍无前瞻样本 ⇒ 不是"还在攒"，是扫描停了或路径错了

# ── 窗口起点状态的种子（v0.45.297 事后修订，见文件头「自证」段）──────────────────
SEED_DIRNAME = "fg_gate_forward_seed"
SEED_MANIFEST_NAME = "SEED_SOURCE.json"
# 只播这三个。`equity_curve.jsonl` 不参与任何决策，但会被读入去重重写——播进去会让窗口前的周也进统计量。
SEED_STATE_FILES: Tuple[str, ...] = ("meta.json", "positions.jsonl", "closed_trades.jsonl")
SEED_GIT_STATE_DIR = "paper_portfolio_state"  # 状态文件在 git 里的仓库相对路径（数据根迁移阶段 5 之前）
_SANDBOX_STATE_FILES: Tuple[str, ...] = SEED_STATE_FILES + ("equity_curve.jsonl",)


class SeedError(Exception):
    """窗口起点种子不可用（缺文件 / 校验和不符 / 起点日期不对 / 状态含非有限值 / git 历史取不到）。

    调用方**必须**把它变成「无法判定」，不许退回空沙箱——那正是 v0.45.297 修掉的设计缺陷：
    空沙箱起点会让自证在真实数据上必红，且文案还把原因指向别处。
    """


# ── 种子：加载 / 校验 / 从 git 生成 ────────────────────────────────────────────
def _seed_dir(seed_dir: Optional[Path] = None) -> Path:
    """冻结种子目录。**调用时求值**；`__file__` 锚点——它是随预注册协议发布的代码同址资源
    （同 `templates/`、`prompts/`），不是运行时数据，改成 `PATHS.home` 反而会在测试把 HOME
    指向 tmp 后找不到文件。"""
    return Path(seed_dir) if seed_dir is not None else Path(__file__).resolve().parent / SEED_DIRNAME


def _sha256(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def _jsonl_rows(blob: bytes, name: str) -> List[Dict]:
    """按行解析 JSONL。**任何不符抛 `SeedError`**——非法 UTF-8、非法 JSON、行不是对象（list/null/
    数字/字符串）都算，不能让后续消费者（`Position(**r)`、`r.get(...)`）自己去撞出别的异常类型
    （v0.45.308 独立审查实测：list/null 行会在异常处理器自己的 `r.get('ticker')` 里撞出
    `AttributeError`，逃出 `SeedError` 契约）。"""
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError as e:
        raise SeedError(f"{name} 不是合法 UTF-8：{e}") from e
    rows = []
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as e:
            raise SeedError(f"{name} 第 {i} 行不是合法 JSON：{e}") from e
        if not isinstance(row, dict):
            raise SeedError(f"{name} 第 {i} 行不是 JSON 对象（是 {type(row).__name__}）")
        rows.append(row)
    return rows


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _validate_seed_state(files: Dict[str, bytes], *, before: str) -> Dict:
    """种子内容自洽性检查；返回摘要。`before` = 窗口首日，种子的 `last_run_date` 必须严格早于它。

    这里挡的是「静默地把坏状态当起点」：`cash` 非有限（v0.45.97 的 NaN 事故让 08-28~09-02 的
    状态里 cash 就是 NaN）、持仓记录构造不出 `Position`、起点晚于窗口……任何一项都会让整个
    窗口的每个仓位继承同一个错，且看起来只是「复现率低」。
    """
    missing = [n for n in SEED_STATE_FILES if n not in files]
    if missing:
        raise SeedError(f"种子缺文件：{missing}")
    try:
        # 解码方式与消费者 `paper_portfolio._load_meta`（`read_text("utf-8")` 再 `json.loads(str)`）
        # 保持一致——v0.45.308 独立审查实测：`json.loads(bytes)` 会自动探测并剥掉 UTF-8 BOM，
        # `json.loads(str)` 不会；两条路径解码方式不一致时，带 BOM 的 meta.json 能骗过这里的校验，
        # 却在消费者那边 `JSONDecodeError` 崩溃——「校验过了、重放崩」。`UnicodeDecodeError` 是
        # `ValueError` 子类，非法 UTF-8 同样落进下面这个 except。
        meta = json.loads(files["meta.json"].decode("utf-8"))
    except ValueError as e:
        raise SeedError(f"meta.json 不是合法 JSON（或不是合法 UTF-8）：{e}") from e
    if not isinstance(meta, dict):
        raise SeedError(f"meta.json 不是 JSON 对象（是 {type(meta).__name__}）")
    lrd = meta.get("last_run_date")
    try:
        dt.date.fromisoformat(lrd)
    except (TypeError, ValueError):
        raise SeedError(f"meta.json 的 last_run_date={lrd!r} 不是 YYYY-MM-DD") from None
    if not lrd < before:
        raise SeedError(f"种子 last_run_date={lrd} 不早于窗口首日 {before}——起点必须是窗口开始「之前」的状态")
    if not _finite(meta.get("cash")):
        raise SeedError(f"种子 cash={meta.get('cash')!r} 非有限值——坏状态不能当起点（v0.45.97 的 NaN 事故形状）")

    import paper_portfolio as pp
    positions = _jsonl_rows(files["positions.jsonl"], "positions.jsonl")
    for r in positions:
        try:
            pp.Position(**r)
        except TypeError as e:
            raise SeedError(f"positions.jsonl 里有构造不出 Position 的记录（{r.get('ticker')}）：{e}") from e
        if not all(_finite(r.get(k)) for k in ("size_usd", "entry_price", "shares")):
            raise SeedError(f"positions.jsonl 里 {r.get('ticker')} 的 size_usd/entry_price/shares 含非有限值")
        if not str(r.get("entry_date", "")) <= lrd:
            raise SeedError(f"positions.jsonl 里 {r.get('ticker')} 的 entry_date={r.get('entry_date')} 晚于种子 last_run_date={lrd}")
    closed = _jsonl_rows(files["closed_trades.jsonl"], "closed_trades.jsonl")
    for r in closed:
        if not _finite(r.get("pnl_usd")):
            raise SeedError(f"closed_trades.jsonl 里 {r.get('ticker')} 的 pnl_usd 非有限值")
    return {"last_run_date": lrd, "cash": float(meta["cash"]),
            "n_positions": len(positions), "n_closed": len(closed)}


def load_seed(seed_dir: Optional[Path] = None, *, forward_start: str = FORWARD_START) -> Dict[str, bytes]:
    """加载并校验冻结种子。任何不符抛 `SeedError`——**不静默降级**。

    校验链：清单存在 → 清单的 `window_start` 等于 `forward_start`（改了起点没重建种子会红）→
    三个文件齐全且 sha256 与清单一致 → 内容自洽（见 `_validate_seed_state`）→
    清单的 `seed_last_run_date` 与 meta.json 里的一致。
    """
    d = _seed_dir(seed_dir)
    manifest_path = d / SEED_MANIFEST_NAME
    if not manifest_path.is_file():
        raise SeedError(f"种子清单不存在：{manifest_path}（种子没提交进仓库？）")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise SeedError(f"种子清单不是合法 JSON（或不是合法 UTF-8）：{e}") from e
    if not isinstance(manifest, dict):
        raise SeedError(f"种子清单不是 JSON 对象（是 {type(manifest).__name__}）")
    if manifest.get("window_start") != forward_start:
        raise SeedError(f"种子对应的窗口起点 {manifest.get('window_start')!r} ≠ FORWARD_START={forward_start!r}"
                        "——改了起点却没重建种子")
    files: Dict[str, bytes] = {}
    for name in SEED_STATE_FILES:
        p = d / name
        if not p.is_file():
            raise SeedError(f"种子缺文件：{p}")
        blob = p.read_bytes()
        want = ((manifest.get("files") or {}).get(name) or {}).get("sha256")
        if _sha256(blob) != want:
            raise SeedError(f"{name} 的 sha256 与清单不符（种子被改动过？）：实际 {_sha256(blob)[:16]}… ≠ 清单 {str(want)[:16]}…")
        files[name] = blob
    summary = _validate_seed_state(files, before=forward_start)
    if summary["last_run_date"] != manifest.get("seed_last_run_date"):
        raise SeedError(f"清单 seed_last_run_date={manifest.get('seed_last_run_date')!r} 与 meta.json 的 "
                        f"{summary['last_run_date']!r} 不一致")
    return files


_GIT_DIR_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def _clean_git_env() -> Dict[str, str]:
    """去掉 git 钩子会注入的定位变量。v0.45.308 独立审查：若本函数（经 `--rehearse` /
    `--build-seed` / `ic_rerun_readiness` 的每周只读诊断）从 pre-commit/pre-push 钩子或
    `git rebase -x` 里被拉起，继承的 `GIT_DIR` 等会让下面每条 `git -C <repo>` 命令打到
    **真仓库**而不是 `-C` 指向的那个（本仓 `changelog_guard.py` 与另外 4 个测试文件已记录
    同一形状）。本模块此前没有这道防线，只在真被那种环境拉起时才会触发，实测未见过。"""
    return {k: v for k, v in os.environ.items() if k not in _GIT_DIR_VARS}


def _git(repo: Path, *args: str) -> bytes:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=120,
                           env=_clean_git_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SeedError(f"git 不可用（{type(e).__name__}: {e}）") from e
    if r.returncode != 0:
        raise SeedError(f"git {' '.join(args)} 失败（exit {r.returncode}）：{r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout


def _state_commits(repo: Path) -> List[str]:
    """按时间顺序列出改动过**任一**状态文件的提交（`--diff-filter=AM`：排除删除提交，阶段 5 会 `git rm --cached`）。

    v0.45.408 二次检查：此前只列改动过 `meta.json` 的提交。生产每次运行都重写 meta（现金 / 日期 / 配置快照），
    所以至今两个仓库里「改账本必改 meta」（代码仓库 71/71、备份仓库 10/10）；但一次只改 `positions.jsonl` 的
    人工修复会被漏掉，「同一日期取最后一个状态」就会拿到修复前的那份。"""
    return _git(repo, "log", "--reverse", "--diff-filter=AM", "--format=%H", "--",
                *[f"{SEED_GIT_STATE_DIR}/{n}" for n in SEED_STATE_FILES]).decode().split()


def build_seed_from_git(since: str, repo_root: Optional[Path] = None) -> Tuple[Dict[str, bytes], Dict]:
    """从 git 历史取「生产处理窗口首日 `since` 之前」的状态；返回 (三个文件的原始字节, 清单)。

    定位规则：按时间顺序遍历改动过 `meta.json` 的提交，找**第一个** `last_run_date >= since` 的提交
    （生产在此首次处理了窗口内的日期），种子取它的**前一个**提交。
    ⚠️ 不能写成「`last_run_date < since` 的最新提交」——那会被窗口之后的回滚/还原提交带偏
    （状态倒退到更早日期的提交在 newest-first 遍历里会被先命中）。

    只信完整历史：浅克隆里最老的可见提交可能已是窗口之后，会把「历史被截断」误判成
    「窗口前没有状态」，故浅克隆直接报错。`--diff-filter=AM` 排除「已删除」的提交
    （数据根迁移阶段 5 会 `git rm --cached`），否则 `git show` 在删除提交上会失败。
    """
    if repo_root is None:
        from hive_logger import PATHS
        repo_root = PATHS.git_repo_root
    repo = Path(repo_root)
    if _git(repo, "rev-parse", "--is-shallow-repository").decode().strip() == "true":
        raise SeedError(f"{repo} 是浅克隆，git 历史不完整，取不到窗口起点状态（先 `git fetch --unshallow`）")
    rel_meta = f"{SEED_GIT_STATE_DIR}/meta.json"
    commits = _state_commits(repo)
    if not commits:
        raise SeedError(f"git 历史里没有 {SEED_GIT_STATE_DIR}/ 的任何状态提交")
    prev: Optional[str] = None
    crossing: Optional[str] = None
    for h in commits:
        try:
            lrd = json.loads(_git(repo, "show", f"{h}:{rel_meta}")).get("last_run_date")
        except (ValueError, AttributeError, SeedError):   # SeedError：那个提交里没有 meta.json（只改了别的文件）
            continue  # 该提交的 meta.json 不可解析：不当作任何一侧的锚点；被选中的种子之后还会整体校验
        if isinstance(lrd, str) and lrd >= since:
            crossing = h
            break
        if isinstance(lrd, str):
            prev = h
    if crossing is None:
        raise SeedError(f"git 历史里没有 last_run_date >= {since} 的状态提交——窗口内生产尚未运行，无从确定种子")
    if prev is None:
        raise SeedError(f"窗口首日 {since} 之前生产没有任何状态提交——起点就是空状态，不需要（也没法）播种")
    files = {n: _git(repo, "show", f"{prev}:{SEED_GIT_STATE_DIR}/{n}") for n in SEED_STATE_FILES}
    summary = _validate_seed_state(files, before=since)
    info = _git(repo, "log", "-1", "--format=%cI%x09%s", prev).decode().strip().split("\t", 1)
    manifest = {
        "schema": 1,
        "purpose": "F&G 敞口门前瞻检验（预注册）的窗口起点状态种子；v0.45.297 事后修订引入，见脚本文件头「自证」段",
        "window_start": since,
        "seed_last_run_date": summary["last_run_date"],
        "source": {"commit": prev, "commit_iso": info[0], "subject": info[1] if len(info) > 1 else "",
                   "git_path": SEED_GIT_STATE_DIR},
        "files": {n: {"sha256": _sha256(b), "bytes": len(b)} for n, b in files.items()},
        "verify": f"git show {prev}:{SEED_GIT_STATE_DIR}/<文件> | shasum -a 256",
    }
    return files, manifest


def write_seed_dir(out_dir: Path, files: Dict[str, bytes], manifest: Dict) -> None:
    """把种子写成冻结目录。**拒绝覆盖**已有内容——冻结的意义就是它不会被悄悄换掉。"""
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} 已有内容，拒绝覆盖（冻结种子不许悄悄替换；确需重建请先人工核对并删除）")
    out.mkdir(parents=True, exist_ok=True)
    for name, blob in files.items():
        (out / name).write_bytes(blob)
    (out / SEED_MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# ── 逐日重锚（v0.45.408 事后修订，见文件头「自证」段）────────────────────────────────
#
# 自证用的 A 不再从冻结种子连续重放整个窗口：每个快照日从生产在**那天之前**最后留下的状态起跑。
# 连续重放一旦与生产在某天良性分歧（09-24/25 生产被 yfinance 限流、当天没出场没开仓，A 照常开了 4 笔），
# 之后就再也追不回来——它们平仓后 A 的仓位基数偏离生产，此后每一笔金额都对不上。
# **统计量用的 A / B 不重锚**：逐日把 B 拉回生产状态会每天抹掉门的累积效应，等于换了估计量。
#
# 锚点来源（同一日期出现在多个来源里必须逐字节相同，否则无法判定——用户 10-03 定）：
#   冻结种子（第 1 段）/ 冻结锚点（代码仓库时代：状态提交止于 2026-09-25，`fg_gate_forward_seed/anchors/`）/
#   数据备份仓库（`PATHS.data_backup_repo`，阶段 5 之后生产状态只提交到这里）。演练另读代码仓库历史。
ANCHORS_DIRNAME = "anchors"
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
ANCHORS_MANIFEST_NAME = "ANCHORS_SOURCE.json"
SOURCE_SEED = "种子"
SOURCE_FROZEN_ANCHORS = "冻结锚点"
SOURCE_DATA_BACKUP = "数据备份仓库"
SOURCE_CODE_REPO = "代码仓库"


def _next_day(d: str) -> str:
    return (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat()


def _git_cat_batch(repo: Path, specs: List[str]) -> Dict[str, Optional[bytes]]:
    """一个 `git cat-file --batch` 进程读完全部 `<提交>:<路径>`，不存在的给 None。

    逐个 `git show` 实测每个提交 ~0.19s（3 个文件），到终期约 140 个状态提交 ≈ 27s——Step 11 的 F&G 预算是 45s。"""
    if not specs:
        return {}
    try:
        r = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                           input=("\n".join(specs) + "\n").encode(), capture_output=True,
                           timeout=120, env=_clean_git_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SeedError(f"git 不可用（{type(e).__name__}: {e}）") from e
    if r.returncode != 0:
        raise SeedError(f"git cat-file --batch 失败（exit {r.returncode}）：{r.stderr.decode(errors='replace').strip()[:300]}")
    out: Dict[str, Optional[bytes]] = {}
    buf, pos = r.stdout, 0
    try:
        for spec in specs:
            nl = buf.index(b"\n", pos)
            header = buf[pos:nl].decode("utf-8", "replace").split()
            pos = nl + 1
            if len(header) == 2 and header[1] in ("missing", "ambiguous"):
                out[spec] = None
                continue
            size = int(header[2])
            out[spec] = bytes(buf[pos:pos + size])
            pos += size + 1
    except (ValueError, IndexError) as e:
        raise SeedError(f"git cat-file --batch 的输出解析不了（{type(e).__name__}: {e}）") from e
    return out


def _state_history(repo: Path) -> Tuple[Dict[str, Tuple[str, Dict[str, bytes]]], int, List[Tuple[str, str, str]]]:
    """git 历史里的生产状态：`{last_run_date: (提交, {文件: 字节})}`；返回 (表, 读不出来的提交数, 回退列表)。

    回退 = 某个提交的 `last_run_date` 早于它之前出现过的最大日期（恢复 / 回滚 / 乱序补跑）：`(提交, 回退到, 回退前最大)`。
    「同一日期取最后一个状态」只在历史单调时成立——回退之后，回退前那几天的状态已被生产弃用，却仍是表里那天的
    最后一个状态。调用方按窗口决定要不要拒绝（`_refuse_rollbacks`）。

    同一 `last_run_date` 取**按时间顺序最后**一个提交——生产同日重跑 / 人工修复后接着往下用的是它。
    这与 `build_seed_from_git` 的「首个越过窗口首日的提交的前一个」不同：那条规则给单一起点防回滚提交带偏；
    这里要的是每个日期生产**最终**留下的状态。读不出来的提交（缺文件 / meta 坏）不当锚点，只计数——
    缺掉的那天会让下一段变长（见 `_anchor_plan`），段数里看得见。
    仓库不存在 / 不是 git 仓库 / 浅克隆 ⇒ SeedError：历史不完整时不许装作完整。"""
    repo = Path(repo)
    if not repo.is_dir():
        raise SeedError(f"{repo} 不存在——取不到生产状态历史")
    if _git(repo, "rev-parse", "--is-shallow-repository").decode().strip() == "true":
        raise SeedError(f"{repo} 是浅克隆，生产状态历史不完整（先 `git fetch --unshallow`）")
    commits = _state_commits(repo)
    blobs = _git_cat_batch(repo, [f"{h}:{SEED_GIT_STATE_DIR}/{n}" for h in commits for n in SEED_STATE_FILES])
    out: Dict[str, Tuple[str, Dict[str, bytes]]] = {}
    unreadable = 0
    regressions: List[Tuple[str, str, str]] = []
    high = ""
    for h in commits:
        files = {n: blobs.get(f"{h}:{SEED_GIT_STATE_DIR}/{n}") for n in SEED_STATE_FILES}
        try:
            if any(b is None for b in files.values()):
                raise ValueError("缺文件")
            lrd = json.loads(files["meta.json"].decode("utf-8")).get("last_run_date")
            dt.date.fromisoformat(lrd)
        except (ValueError, TypeError, AttributeError):
            unreadable += 1
            continue
        if lrd < high:
            regressions.append((h, lrd, high))
        high = max(high, lrd)
        out[lrd] = (h, files)
    return out, unreadable, regressions


def _refuse_rollbacks(source: str, regressions: List[Tuple[str, str, str]], seed_lrd: str) -> None:
    """窗口里（回退前的最大日期不早于种子）出现过回退 ⇒ SeedError：逐日锚点会取到生产已弃用的状态，
    算出来的复现率指向错误原因（v0.45.408 二次检查实测：恢复 09-16 后跑 09-18，锚点却取被弃用的 09-17）。
    要人工核对后决定怎么接续，不在这里猜。"""
    hit = [r for r in regressions if r[2] >= seed_lrd]
    if hit:
        h, to, frm = hit[0]
        raise SeedError(f"{source}的生产状态在提交 {h[:8]} 从 {frm} 回退到了 {to}（恢复 / 回滚 / 乱序补跑），共 {len(hit)} 处"
                        "——回退之后「每个日期取最后一个状态」不成立，逐日锚点无法确定，需人工核对后再决定怎么接续")


def build_frozen_anchors_from_git(since: str, repo_root: Optional[Path] = None) -> Tuple[Dict[str, Dict[str, bytes]], Dict]:
    """一次性：从代码仓库取 `last_run_date >= since` 的每个日期的最终生产状态，供冻结（`--build-anchors`）。

    为什么冻结而不在运行时读代码仓库：理由同 v0.45.297 的种子——检验要跑约 7 个月，浅克隆 / 无 `.git` 的环境 /
    阶段 5 的 `git rm --cached` 都会发生。代码仓库的状态提交止于 2026-09-25，这段历史已不会再变。"""
    if repo_root is None:
        from hive_logger import PATHS
        repo_root = PATHS.git_repo_root
    hist, unreadable, regressions = _state_history(Path(repo_root))
    _refuse_rollbacks(SOURCE_CODE_REPO, regressions, since)
    picked = {lrd: v for lrd, v in hist.items() if lrd >= since}
    if not picked:
        raise SeedError(f"{repo_root} 的历史里没有 last_run_date >= {since} 的生产状态提交")
    anchors: Dict[str, Dict[str, bytes]] = {}
    entries: Dict[str, Dict] = {}
    for lrd, (h, files) in sorted(picked.items()):
        _validate_seed_state(files, before=_next_day(lrd))
        anchors[lrd] = files
        entries[lrd] = {"commit": h, "files": {n: {"sha256": _sha256(b), "bytes": len(b)} for n, b in files.items()}}
    manifest = {
        "schema": 1,
        "purpose": "F&G 敞口门前瞻检验（预注册）逐日重锚的冻结锚点（代码仓库时代）；v0.45.408 事后修订引入，见脚本文件头「自证」段",
        "window_start": since,
        "git_path": SEED_GIT_STATE_DIR,
        "rule": "每个 last_run_date 取按时间顺序最后一个提交",
        "unreadable_commits": unreadable,
        "anchors": entries,
        "verify": f"git show <commit>:{SEED_GIT_STATE_DIR}/<文件> | shasum -a 256",
    }
    return anchors, manifest


def write_frozen_anchors(out_dir: Path, anchors: Dict[str, Dict[str, bytes]], manifest: Dict) -> None:
    """写冻结锚点目录。**拒绝覆盖**（同 `write_seed_dir`）。"""
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} 已有内容——拒绝覆盖冻结锚点（真要重建请先人工确认并删除）")
    for lrd, files in anchors.items():
        (out / lrd).mkdir(parents=True, exist_ok=False)
        for name, blob in files.items():
            (out / lrd / name).write_bytes(blob)
    (out / ANCHORS_MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_frozen_anchors(seed_dir: Optional[Path] = None, *, forward_start: str = FORWARD_START) -> Dict[str, Dict[str, bytes]]:
    """加载并校验冻结锚点 `{last_run_date: {文件: 字节}}`。任何不符抛 SeedError——同 `load_seed`，不静默降级。

    校验链：清单存在且是对象 → `window_start` 等于 `forward_start` → 目录里的日期与清单逐个对上（多一个少一个都红）→
    每个文件 sha256 与清单一致 → 内容自洽（`_validate_seed_state`）且 meta 的 `last_run_date` 等于目录名。"""
    d = _seed_dir(seed_dir) / ANCHORS_DIRNAME
    mp = d / ANCHORS_MANIFEST_NAME
    if not mp.is_file():
        raise SeedError(f"冻结锚点清单不存在：{mp}（没提交进仓库？）")
    try:
        manifest = json.loads(mp.read_text(encoding="utf-8"))
    except ValueError as e:
        raise SeedError(f"冻结锚点清单不是合法 JSON（或不是合法 UTF-8）：{e}") from e
    if not isinstance(manifest, dict) or not isinstance(manifest.get("anchors"), dict):
        raise SeedError("冻结锚点清单不是 JSON 对象，或缺 `anchors` 表")
    if manifest.get("window_start") != forward_start:
        raise SeedError(f"冻结锚点对应的窗口起点 {manifest.get('window_start')!r} ≠ FORWARD_START={forward_start!r}")
    # 只认日期名的目录：本仓在 iCloud 同步的 ~/Desktop 下，会冒出「2026-09-16 2」这类重名副本（CLAUDE.md「环境」节），
    # 它们不可能是锚点（只按清单读），不该让检验天天无法判定；**日期名**的多余目录照样红（那才可能是被塞进来的锚点）。
    on_disk = {p.name for p in d.iterdir() if p.is_dir() and _ISO_DAY.fullmatch(p.name)}
    if on_disk != set(manifest["anchors"]):
        raise SeedError(f"冻结锚点目录与清单对不上：多出 {sorted(on_disk - set(manifest['anchors']))}，"
                        f"缺 {sorted(set(manifest['anchors']) - on_disk)}")
    out: Dict[str, Dict[str, bytes]] = {}
    for lrd, ent in sorted(manifest["anchors"].items()):
        try:
            dt.date.fromisoformat(lrd)
        except (TypeError, ValueError):
            raise SeedError(f"冻结锚点清单里的日期 {lrd!r} 不是 YYYY-MM-DD") from None
        if lrd < forward_start:
            raise SeedError(f"冻结锚点 {lrd} 早于窗口首日 {forward_start}——那是种子的事")
        if not isinstance(ent, dict):
            raise SeedError(f"冻结锚点清单里 {lrd} 的条目不是对象")
        files: Dict[str, bytes] = {}
        for name in SEED_STATE_FILES:
            p = d / lrd / name
            if not p.is_file():
                raise SeedError(f"冻结锚点缺文件：{p}")
            blob = p.read_bytes()
            want = ((ent.get("files") or {}).get(name) or {}).get("sha256")
            if _sha256(blob) != want:
                raise SeedError(f"冻结锚点 {lrd}/{name} 的 sha256 与清单不符（被改动过？）")
            files[name] = blob
        summary = _validate_seed_state(files, before=_next_day(lrd))
        if summary["last_run_date"] != lrd:
            raise SeedError(f"冻结锚点目录 {lrd} 里的 meta.json 写的是 last_run_date={summary['last_run_date']}")
        out[lrd] = files
    return out


def _production_processed_dates() -> set:
    """生产**实际处理过**的日期 = 生产净值曲线里的日期（`run_for_date` 跑完才写，同日重跑去重）。

    逐日重锚靠它分开两种「缺锚点」：生产处理了那天、只是备份没提交（⇒ 从更早的锚点把那天一起重放）；
    生产根本没处理那天（快照有、组合没跑 ⇒ 那天不重放，下一天直接从生产真实的前一状态起跑）。"""
    import paper_portfolio as pp
    return {r["date"] for r in pp._load_jsonl(pp.EQUITY_FILE) if isinstance(r, dict) and isinstance(r.get("date"), str)}


# v0.45.509 事后修订：生产纸面组合「整轮日线取不到」的故障日，自证按生产当时拿到的输入（没有日线）重放。
# v0.45.509 起生产净值行自己带 `ohlc_unavailable`（那天一次都没取到日线的标的）；之前的故障日由日志 + 净值行取证，
# 登记在这里（一律视为**全部标的**）。10-12 也是这种日子，但已整天排出前瞻窗口（v0.45.503），不重复登记。
HISTORICAL_OHLC_OUTAGES: Dict[str, str] = {
    "2026-09-24": "orchestrator-2026-09-24.log：_fetch_ohlc 失败 87 次 / 21 个标的；净值行持仓 14、unrealized=0.0、"
                  "0 平 0 开",
    "2026-09-25": "orchestrator-2026-09-25.log：_fetch_ohlc 失败 310 次 / 21 个标的；净值行持仓 14、unrealized=0.0、"
                  "0 平 0 开",
    "2026-10-14": "orchestrator-2026-10-14.log：_fetch_ohlc 失败 36 次 / 16 个标的（11 只持仓 + 4 只新仓，各两轮，"
                  "YFRateLimited）；净值行持仓 15、unrealized=0.0、0 平 4 开",
}


def _outage_signature(row: Dict) -> bool:
    """净值行的「整轮没取到日线」形状：有持仓、未实现盈亏恰为 0（每只都按入场价估值）。只用来**提醒**没登记、
    也没带 `ohlc_unavailable` 的日子，不用来决定遮哪天（09-01 起恰好命中 09-24/25、10-12、10-14 四天）。"""
    return (row.get("unrealized") == 0 and isinstance(row.get("positions_count"), int)
            and row["positions_count"] > 0)


def _production_ohlc_mask(dates: List[str]) -> Tuple[Dict[str, Optional[frozenset]], Dict]:
    """自证要遮的日线：`{日期: None（全部标的）| frozenset(标的)}` + 报告用的信息。

    来源只有两个：生产净值行的 `ohlc_unavailable`（v0.45.509 起生产自己写）与 `HISTORICAL_OHLC_OUTAGES`。
    `ohlc_partial`（取到过也失败过）**不遮**——生产那天对它是时有时无，没法逐次复刻——只报；
    有故障形状却两处都没记的日子也只报（`ohlc_outage_signature_unmarked`），复现率掉下来时原因里会点名。"""
    import paper_portfolio as pp
    rows = {r["date"]: r for r in pp._load_jsonl(pp.EQUITY_FILE)
            if isinstance(r, dict) and isinstance(r.get("date"), str)}
    mask: Dict[str, Optional[frozenset]] = {}
    partial: Dict[str, List[str]] = {}
    unmarked: List[str] = []
    for d in dates:
        row = rows.get(d) or {}
        if d in HISTORICAL_OHLC_OUTAGES:
            mask[d] = None
        elif row.get("ohlc_unavailable"):
            mask[d] = frozenset(str(t) for t in row["ohlc_unavailable"])
        elif row and _outage_signature(row):
            unmarked.append(d)
        if row.get("ohlc_partial"):
            partial[d] = sorted(str(t) for t in row["ohlc_partial"])
    info = {"ohlc_outage_days": {d: ("全部" if m is None else sorted(m)) for d, m in sorted(mask.items())},
            "ohlc_partial_days": partial,
            "ohlc_outage_signature_unmarked": unmarked}
    return mask, info


def _seed_last_run_date(seed: Optional[Dict[str, bytes]]) -> str:
    """种子的 last_run_date；空种子（只给合成测试用）记成 ""，排在任何日期之前。"""
    if not seed or "meta.json" not in seed:
        return ""
    return str(json.loads(seed["meta.json"].decode("utf-8")).get("last_run_date") or "")


def _anchor_plan(seed: Optional[Dict[str, bytes]], sources: List[Tuple[str, Dict[str, Dict[str, bytes]]]],
                 dates: List[str], processed: Optional[set] = None) -> Dict:
    """种子 + 各历史来源 ⇒ 逐日重锚的分段方案 `{"segments": [(锚点日期, [日期…]), …], "anchors": {…}, "info": {…}}`。

    - 第 1 个锚点恒为 `seed`（前瞻：冻结种子；演练：`build_seed_from_git(since)`）。
    - 只看 [种子 last_run_date, 窗口末日) 之间的状态。同一日期出现在多个来源（含种子）里必须**逐字节相同**，
      否则抛 SeedError：不一致本身就说明状态被改过，静默挑一份等于把失败改写成「没发生过」。
    - 历史状态过不了 `_validate_seed_state`（现金 NaN 等）⇒ 不当锚点，记进 `invalid_anchors`。
    - `processed`（生产净值曲线里的日期）：不在其中的快照日 = 生产没处理那天 ⇒ 不重放、不比对（记进
      `production_unprocessed_dates`）。`None` = 不知道 ⇒ 按全部处理过（只给合成测试用；`run()` / `rehearse()` 必传）。
    - 每个要比对的快照日 d 的锚点 = `last_run_date < d` 的最近一个可用状态；锚点相同的连续日期成一段。
      缺锚点（生产处理了、备份那天没提交）⇒ 段变长，那几天从更早的锚点连续重放（记进 `multi_day_segments`）。"""
    seed_lrd = _seed_last_run_date(seed)
    last = max(dates) if dates else ""
    merged: Dict[str, Dict[str, bytes]] = {seed_lrd: seed or {}}
    origin: Dict[str, str] = {seed_lrd: SOURCE_SEED}
    for name, idx in sources:
        for lrd, files in idx.items():
            if not seed_lrd <= lrd < last:
                continue
            if lrd in merged:
                diff = [n for n in SEED_STATE_FILES if merged[lrd].get(n) != files.get(n)]
                if diff:
                    raise SeedError(f"{origin[lrd]}与{name}在 last_run_date={lrd} 的生产状态不一致（{', '.join(diff)}）——"
                                    "状态被改过，不挑其中一份")
                continue
            merged[lrd], origin[lrd] = files, name
    usable: Dict[str, Dict[str, bytes]] = {seed_lrd: merged[seed_lrd]}
    invalid: Dict[str, str] = {}
    for lrd in sorted(merged):
        if lrd == seed_lrd:
            continue
        try:
            _validate_seed_state(merged[lrd], before=_next_day(lrd))
        except SeedError as e:
            invalid[lrd] = str(e)
            continue
        usable[lrd] = merged[lrd]
    keys = sorted(usable)
    segments: List[Tuple[str, List[str]]] = []
    unprocessed: List[str] = []
    for d in dates:
        if processed is not None and d not in processed:
            unprocessed.append(d)
            continue
        before_d = [k for k in keys if k < d]
        if not before_d:
            raise SeedError(f"快照日 {d} 之前没有任何锚点（种子 last_run_date={seed_lrd!r}）")
        k = before_d[-1]
        if segments and segments[-1][0] == k:
            segments[-1][1].append(d)
        else:
            segments.append((k, [d]))
    # 段首那天的锚点比生产在它之前最后一次运行还旧 ⇒ 那次运行（常是没有快照的日子）的状态没入库，
    # 段首从更早的状态起跑。多日段已单独报；这里补「单日段但锚点旧」（v0.45.408 二次检查）。
    stale: List[List[str]] = []
    if processed is not None:
        for k, seg_dates in segments:
            prev = max((p for p in processed if p < seg_dates[0]), default=None)
            if prev is not None and k < prev:
                stale.append([seg_dates[0], k, prev])
    info = {
        "segments": len(segments),
        "multi_day_segments": [[s[1][0], s[1][-1]] for s in segments if len(s[1]) > 1],
        "stale_anchor_segments": stale,
        "invalid_anchors": invalid,
        "production_unprocessed_dates": unprocessed,
        "anchor_sources": dict(collections.Counter(origin[k] for k, _ in segments)),
    }
    return {"segments": segments, "anchors": usable, "info": info}


def _segmented_entries(plan: Dict, sandbox_root: Path) -> set:
    """按分段方案逐段重放 A（默认配置 `{}`，**从不**用 B 的配置），收集每段自己那几天开的仓位（四元组）。

    v0.45.509：`plan["ohlc_mask"]` 里的日子按生产当时拿到的输入重放——那几只（或全部）标的那天没有日线
    （`paper_portfolio.replay_ohlc_mask`）。每天实际挡下的请求数写回 `plan["info"]["ohlc_masked_requests"]`。"""
    import paper_portfolio as pp
    out = set()
    with pp.replay_ohlc_mask(plan.get("ohlc_mask") or {}) as hits:
        for i, (k, seg_dates) in enumerate(plan["segments"]):
            r = _replay_variant({}, Path(sandbox_root) / f"A_seg_{i:03d}", seg_dates, seed=plan["anchors"][k])
            days = set(seg_dates)
            out |= {_entry_key(t) for t in r["closed"] + r["open_positions"] if t.get("entry_date") in days}
        if "info" in plan and plan.get("ohlc_mask"):
            plan["info"]["ohlc_masked_requests"] = dict(sorted(hits.items()))
    return out


def _attach_ohlc_mask(plan: Dict, dates: List[str]) -> Dict:
    """v0.45.509：把生产故障日的日线遮罩挂到分段方案上（只给自证用；统计量的连续 A / B 不读它）。"""
    plan["ohlc_mask"], info = _production_ohlc_mask(dates)
    plan["info"].update(info)
    return plan


def _forward_anchor_plan(seed: Dict[str, bytes], dates: List[str]) -> Dict:
    """前瞻模式：冻结种子 + 冻结锚点 + 数据备份仓库（必需；缺失 / 浅克隆 ⇒ SeedError ⇒ 无法判定）。
    **不读代码仓库**：它在前瞻窗口里的那段历史已冻结进 `anchors/`。"""
    from hive_logger import PATHS
    frozen = load_frozen_anchors()
    hist, unreadable, regressions = _state_history(PATHS.data_backup_repo)
    _refuse_rollbacks(SOURCE_DATA_BACKUP, regressions, _seed_last_run_date(seed))
    backup = {k: v[1] for k, v in hist.items()}
    # v0.45.408 二次检查：备份仓库「在、是 git 仓库、不浅」还不够——历史丢了被重建（`run_backup` 会重新 init）
    # 时它返回空表，09-25 之后的日子就全部从最后一个冻结锚点连续重放，等于静默退回。与冻结锚点**至少要有一个
    # 重叠日**，且所有重叠日（不限本次窗口）都逐字节相同。
    overlap = sorted(set(frozen) & set(backup))
    if not overlap:
        raise SeedError(f"数据备份仓库 {PATHS.data_backup_repo} 与冻结锚点（{min(frozen)}~{max(frozen)}）没有一个重叠日"
                        "——备份历史丢了或被重建，不能拿它当锚点来源")
    bad = [d for d in overlap if any(frozen[d][n] != backup[d][n] for n in SEED_STATE_FILES)]
    if bad:
        raise SeedError(f"冻结锚点与数据备份仓库在 {bad} 的生产状态不一致——状态被改过，不挑其中一份")
    plan = _anchor_plan(seed, [(SOURCE_FROZEN_ANCHORS, frozen), (SOURCE_DATA_BACKUP, backup)],
                        dates, processed=_production_processed_dates())
    plan["info"]["unreadable_state_commits"] = unreadable
    plan["info"]["overlap_days_checked"] = len(overlap)
    return _attach_ohlc_mask(plan, dates)


def _rehearse_anchor_plan(seed: Dict[str, bytes], dates: List[str], repo_root: Optional[Path],
                          backup_repo: Optional[Path]) -> Dict:
    """演练：起点种子来自代码仓库（`build_seed_from_git`），其余锚点 = 代码仓库历史 + 数据备份仓库（都必需）。"""
    from hive_logger import PATHS
    seed_lrd = _seed_last_run_date(seed)
    code_hist, u1, r1 = _state_history(Path(repo_root) if repo_root is not None else PATHS.git_repo_root)
    back_hist, u2, r2 = _state_history(Path(backup_repo) if backup_repo is not None else PATHS.data_backup_repo)
    _refuse_rollbacks(SOURCE_CODE_REPO, r1, seed_lrd)
    _refuse_rollbacks(SOURCE_DATA_BACKUP, r2, seed_lrd)
    plan = _anchor_plan(seed, [(SOURCE_CODE_REPO, {k: v[1] for k, v in code_hist.items()}),
                               (SOURCE_DATA_BACKUP, {k: v[1] for k, v in back_hist.items()})],
                        dates, processed=_production_processed_dates())
    plan["info"]["unreadable_state_commits"] = u1 + u2
    return _attach_ohlc_mask(plan, dates)


def _apply_seed(state_dir: Path, seed: Dict[str, bytes]) -> None:
    """把种子写进一个**全新**的沙箱目录。`run_replay` 对已存在的 state_dir 是「续跑」语义，
    往有状态的目录里再播种会与它混在一起，所以非空即拒。"""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    clash = [n for n in _SANDBOX_STATE_FILES if (state_dir / n).exists()]
    if clash:
        raise FileExistsError(f"沙箱 {state_dir} 已有状态文件 {clash}，播种会与「已存在则续跑」混在一起")
    unknown = [n for n in seed if n not in SEED_STATE_FILES]
    if unknown:
        raise ValueError(f"种子里有不许播的文件 {unknown}（只播 {list(SEED_STATE_FILES)}；"
                         "equity_curve.jsonl 不参与决策但会被读入重写，播进去会让窗口前的周也进统计量）")
    for name, blob in seed.items():
        (state_dir / name).write_bytes(blob)


# ── 重放（全部调真实 paper_portfolio 代码）─────────────────────────────────────
def _replay_variant(config_overrides: Dict, state_dir: Path, dates: List[str],
                    seed: Optional[Dict[str, bytes]] = None) -> Dict:
    """跑一个变体，返回 `run_replay` 原样结果 + 该沙盒里最终仍持有的仓位。

    `seed`：生产在窗口起点的状态（`{文件名: 原始字节}`）。`None`/`{}` = 空起点。
    """
    import paper_portfolio as pp
    if seed:
        _apply_seed(state_dir, seed)
    result = pp.run_replay(config_overrides, state_dir, dates=dates)
    result["open_positions"] = pp._load_jsonl(state_dir / "positions.jsonl")
    return result


def _entry_key(t: Dict) -> Tuple[str, str, str, float]:
    """建仓市值 = `round(shares × entry_price, 2)`，**在场仓位与已平仓一律这么取**（v0.45.396 事后修订）。

    `ClosedTrade` 没有 `size_usd`，只能用 `shares × entry_price`；`Position` 两者都有。原实现对在场仓位读
    `size_usd`、对已平仓读 `shares × entry_price`，以为同一笔会给出同一个数——不会：下单时
    `shares = round(size_usd / entry_price, 4)`，取整误差 × entry_price 让两者差 1~6 分（MU 1016.64 vs
    1016.61）。于是同一笔仓位一边已平、一边仍在场时键错开，而这每天都会发生：Step 11 在生产当天扫描
    **之后**跑，生产已把当天到期的仓位平掉，A 的重放窗口不含当天（见文件头「事后修订 v0.45.396」）。

    现在键只读两种记录都有的两个字段、用同一个算式 ⇒ 与仓位是否已平仓无关。分辨率是 max(1 分,
    entry_price × 1e-4)——账本里 `shares` 只存到 4 位小数，已平仓那一行本来就只有这个精度，任何键都不可能
    比它更细；原实现对已平仓一直就是这个分辨率。**不许读 `size_usd`**（`tests/test_fg_exposure_gate_forward_test.py`
    的 `TestEntryKeyIgnoresOpenOrClosed` 钉住）。"""
    size = float(t["shares"]) * float(t["entry_price"])
    return (t["ticker"], t["entry_date"], t["direction"], round(size, 2))


def _entries_in_window(closed: List[Dict], open_positions: List[Dict],
                       since: str, before: str) -> set:
    """(ticker, entry_date, direction, size_usd) 四元组集合——窗口内所有"曾经开过"的仓位，
    不管现在是已平仓还是还在场（两个来源合并，覆盖"平仓时点晚于检查时点"这一类）。"""
    out = set()
    for t in closed + open_positions:
        ed = t.get("entry_date", "")
        if since <= ed < before:
            out.add(_entry_key(t))
    return out


def _real_recorded_entries(since: str, before: str) -> set:
    """生产**实际记录**的 `paper_portfolio_state/`——自证的比对基准，只读，不碰。"""
    import paper_portfolio as pp
    closed = pp._load_jsonl(pp.CLOSED_FILE)
    open_positions = pp._load_jsonl(pp.POSITIONS_FILE)
    return _entries_in_window(closed, open_positions, since, before)


def _selfproof_stats(real: set, a_entries: set) -> Dict:
    """自证的两层复现：**精确**（四元组含建仓市值，判定用）与**决策**（三元组，仅诊断用）。

    两层分开报是为了一眼看出是哪一层对不上：决策层对、精确层错 ⇒ 开哪只/什么方向都复现了，
    错的是仓位金额（起点状态/波动率来源/仓位参数）；决策层也错 ⇒ 评分链或入场规则变了。
    v0.45.297 之前只报精确层，「0/8」把这两种情形混成一个数，文案还把原因指错了方向。

    v0.45.396：另报 `a_only`——A 开了、生产没开的仓位数（决策层三元组）。**只诊断，不进判定**：分母仍只数
    生产记录（预注册原样）。它非零说明 A 不再是生产的逐笔副本，哪怕两个复现率此刻都是 100%：多开的仓位
    占着 A 的仓位位与部署额度，平仓后又把它们的已实现盈亏带进 A 的仓位基数——之后的金额层会成片对不上。
    报出来是为了那时失败原因指得对。实例：09-24 生产被 yfinance 限流、当天没出场也没开仓，A 开了 4 笔。
    """
    total = len(real)
    exact = len(real & a_entries)
    real_dec, a_dec = {k[:3] for k in real}, {k[:3] for k in a_entries}
    decision = len(real_dec & a_dec)
    missed = collections.Counter(k[1] for k in real - a_entries)
    return {"total": total, "exact": exact, "decision": decision, "a_only": len(a_dec - real_dec),
            "rate": exact / total if total else None,
            "decision_rate": decision / total if total else None,
            "missed_by_date": dict(sorted(missed.items()))}


def _ohlc_unavailable(ohlc: Optional[Dict]) -> bool:
    """回放 OHLC 窗口的计数（`paper_portfolio._ReplayOhlcWindow.stats()`）说明这次重放**一根行情都没拿到**：
    窗口没服务过任何请求（served=0 ⇒ 每个试过整段取数的标的都退回了直连），且直连路径的每次请求也都是空。
    只认这一种全断形状——整段被拒、直连照常（S1 的「宽区间被拒」）时重放拿到的就是改动前那份行情，
    那时自证失败照旧按原文案归因。"""
    # v0.45.410：行情库的已落定段回答过请求（`store.served_from_store` / `served_on_fallback`）——那不是「一根都没拿到」
    st = (ohlc.get("store") or {}) if isinstance(ohlc, dict) else {}
    return (isinstance(ohlc, dict) and ohlc.get("served") == 0
            and (ohlc.get("direct_requests") or 0) > 0
            and ohlc.get("direct_empty") == ohlc.get("direct_requests")
            and not st.get("served_from_store") and not st.get("served_on_fallback"))


def _ohlc_partly_missing(ohlc: Optional[Dict]) -> bool:
    """有请求退回直连后仍一根 bar 都没拿到（`direct_empty > 0`），但不是 `_ohlc_unavailable` 那种全断。
    v0.45.391 二次复审：限流的真实形状常是「只有一两只取到了」——served>0 就不算全断，原先这时自证失败会被
    整句推给评分链 / 配置；现在原因照旧写，但末尾必须说出行情缺失。不设比例阈值：缺一根都可能改出场与仓位。"""
    return (isinstance(ohlc, dict) and (ohlc.get("direct_empty") or 0) > 0
            and not _ohlc_unavailable(ohlc))


def _a_only_note(n: int) -> str:
    """v0.45.396：A 多开了生产没开的仓位时追加在失败原因末尾的一句。

    不含「评分链」「仓位金额」两个词：测试靠它们分辨失败原因走了哪一支（决策层 / 金额层），附注不能冒充分支。"""
    return (f"；另：有 {n} 笔是 A 开了、生产当天没开——生产那天没处理完（日线取不到的故障日已按生产当时没有日线重放，"
            "见 ohlc_outage_days；没登记的故障形状日见 ohlc_outage_signature_unmarked），或 A 的入场条件比生产当时更宽"
            "（入场规则 / 组合层配置被改）。单日段里它们不会带进后面的日子"
            "（跨多天 / 锚点旧的段会，见锚点缺口）；"
            "先查生产那几天日志里的「_fetch_ohlc … 失败」")


def _selfproof_failure_reason(sp: Dict, ohlc: Optional[Dict] = None, segments: Optional[Dict] = None) -> str:
    """v0.45.308 独立审查：旧文案只列了「评分链/组合层配置被改动」，但重放读的是**冻结种子**，
    评分链变动本身影响不到 A 的重放——真正会让这里变红的原因更窄也更具体，两层分别列全。

    v0.45.391 复审（S3）：行情全断（`_ohlc_unavailable`）时先说数据——没有 bar ⇒ 不出场、仓位基数与
    持仓数随之偏离，复现率低是这个，不能据此把原因推给评分链 / 配置 / 漏跑。只改文案，状态不变。"""
    head = f"A（baseline）重放复现生产记录仅 {sp['exact']}/{sp['total']}（< {SELFPROOF_MIN_RATE:.0%}）"
    missed = sp.get("missed_by_date") or {}
    if missed:   # v0.45.408：逐日重锚下没复现的仓位落在哪几天，直接说出来
        head += "（未复现的按入场日：" + "、".join(f"{d}×{n}" for d, n in list(missed.items())[:6]) + \
                ("…" if len(missed) > 6 else "") + "）"
    if _ohlc_unavailable(ohlc):
        sample = next(iter((ohlc.get("fallback_tickers") or {}).items()), None)
        eg = f"，例：{sample[0]} {sample[1]}" if sample else ""
        return (f"{head}——但这次重放**没拿到任何行情（OHLC 不可得）**：回放窗口整段取数 "
                f"{ohlc.get('fallback')}/{ohlc.get('wide_fetches')} 个标的全部失败{eg}；退回逐次直连的 "
                f"{ohlc.get('direct_requests')} 次请求也全是空。没有 bar ⇒ 不出场、仓位基数随之偏离，"
                "复现率低多半由此而来，不能据此判定评分链 / 配置被改或漏跑——等行情源恢复后重跑")
    if sp["decision_rate"] is not None and sp["decision_rate"] >= SELFPROOF_MIN_RATE:
        reason = (f"{head}，但决策层（标的/日期/方向）复现 {sp['decision']}/{sp['total']}——开哪只、开哪个方向"
                  "都对得上，对不上的是仓位金额。先查：种子是否对应窗口起点、历史 K 线是否被回溯修订"
                  "（拆股/数据源修订）、波动率来源（pheromone.db 的 signal_archive 是否被回填/覆盖）"
                  "是否与生产一致、成本模型（trading_costs）或组合层仓位/出场参数是否被改动")
    else:
        reason = (f"{head}，决策层（标的/日期/方向）也仅复现 {sp['decision']}/{sp['total']}——评分链/入场规则/"
                  "组合层配置已被改动、生产某个窗口内日期未被处理（漏跑），或重放机制本身有问题，"
                  "本检验前提不成立")
    if sp.get("a_only"):
        reason += _a_only_note(sp["a_only"])
    gaps = _anchor_gap_note({"selfproof_segments": segments or {}})
    if gaps:   # v0.45.408 二次检查：锚点有缺口的那几天是从更早的状态起跑的，原因要说到这一层
        reason += (f"；⚠️ 逐日锚点有缺口{gaps}：那几天从更早的状态起跑，生产在缺口里的良性分歧（如限流日多开）会带进来"
                   "——先核对数据备份仓库那几天的提交，再按上面的方向查")
    seg = segments or {}
    if seg.get("ohlc_outage_signature_unmarked"):   # v0.45.509
        reason += (f"；⚠️ 生产净值行在 {'、'.join(seg['ohlc_outage_signature_unmarked'])} 有「整轮没取到日线」的形状"
                   "（有持仓、未实现盈亏恰为 0），却既没带 ohlc_unavailable 也没登记进 HISTORICAL_OHLC_OUTAGES——"
                   "先查那几天日志里的「_fetch_ohlc … 失败」")
    if seg.get("ohlc_partial_days"):
        reason += (f"；生产在 {'、'.join(seg['ohlc_partial_days'])} 有标的日线时有时无（ohlc_partial，自证没遮）")
    if _ohlc_partly_missing(ohlc):
        reason += (f"；⚠️ 但这次重放有行情缺失：整段取数 {ohlc.get('fallback')}/{ohlc.get('wide_fetches')} 个标的退回直连，"
                   f"直连 {ohlc.get('direct_requests')} 次请求里 {ohlc.get('direct_empty')} 次一根 bar 都没有——"
                   "缺行情本身就会压低复现率，先等行情源恢复后重跑，再按上面的方向查")
    return reason


def _weekly_nav_returns(equity: List[Dict]) -> Dict[Tuple[int, int], float]:
    """NAV 序列 → 每 ISO 周的收益率（%）：本周首个交易日 NAV 相对上一个"首个交易日"取值点
    的变化。相邻两个取值点之间可能不足严格 7 天（数据有缺口时），这是近似，不强求精确周边界。
    """
    by_day = {e["date"]: e["nav"] for e in equity if e.get("nav") is not None}
    first_of_week: "collections.OrderedDict" = collections.OrderedDict()
    for d in sorted(by_day):
        wk = dt.date.fromisoformat(d).isocalendar()[:2]
        if wk not in first_of_week:
            first_of_week[wk] = by_day[d]
    weeks = list(first_of_week)
    out = {}
    for i in range(1, len(weeks)):
        prev, cur = first_of_week[weeks[i - 1]], first_of_week[weeks[i]]
        if prev and prev > 0:
            out[weeks[i]] = (cur / prev - 1) * 100.0
    return out


# ── 统计：单侧 t 检验（均值 / SE 复用 ic_diagnostics.basic_stats，p 取 t(n−1)）───────────
def one_sided_greater_than_zero(values: List[float]) -> Dict:
    """H1: 均值 > 0 的单侧 t 检验，参考分布 t(n−1)（与共振加成姊妹检验
    `resonance_boost_forward_test.one_sided_t` 同一实现）。

    全部相同（含全 0——多数周没有极端 F&G 触发时的正常形态）时 `se=0`，
    `ic_diagnostics.basic_stats` 给的 t 是 nan，这里按符号显式判 p。

    v0.45.323（事前实现对齐，见文件头）：此前 p 由 `ic_diagnostics.normal_two_sided_p`
    （正态近似）换算，与预注册写的「单侧 t 检验」不符。n=15 时它把单侧 p 低估约 1.5 倍——
    t=2.15 给 0.0158 而非 0.0248，中期门槛 0.02 正好落在这段差里（判别用例见
    `tests/test_fg_exposure_gate_forward_test.py::TestOneSidedStat`）。
    """
    m, se, t, n = basic_stats(values)
    if n < 2:
        return {"n": n, "mean": m, "t": None, "p": 1.0}
    if se == 0 or not (t == t):  # se==0（全同值）或 t 非有限
        return {"n": n, "mean": m, "t": None, "p": 0.0 if m > 0 else 1.0}
    return {"n": n, "mean": m, "t": t, "p": float(_scipy_stats.t.sf(t, n - 1))}


def weekly_deltas(a_equity: List[Dict], b_equity: List[Dict]) -> List[Dict]:
    ra, rb = _weekly_nav_returns(a_equity), _weekly_nav_returns(b_equity)
    common = sorted(set(ra) & set(rb))
    return [{"week": f"{wk[0]}-W{wk[1]:02d}", "ret_a": ra[wk], "ret_b": rb[wk],
             "delta": rb[wk] - ra[wk]} for wk in common]


def decide(weeks: List[Dict], looks=LOOKS) -> Dict:
    """成组序贯判定。**未到结论时返回值里不含任何效应量**（盲化在数据结构上，不在打印上）。"""
    k = len(weeks)
    for n_req, alpha, label in looks:
        if k < n_req:
            break
        st = one_sided_greater_than_zero([w["delta"] for w in weeks[:n_req]])
        if st["p"] < alpha:
            return {"status": "confirmed", "look": label, "alpha": alpha, "stats": st,
                    "weeks_used": [w["week"] for w in weeks[:n_req]]}
        if (n_req, alpha, label) == looks[-1]:
            return {"status": "not_confirmed", "look": label, "alpha": alpha, "stats": st,
                    "weeks_used": [w["week"] for w in weeks[:n_req]]}
    passed = [lab for n_req, _, lab in looks if k >= n_req]
    nxt = next(n_req for n_req, _, _ in looks if k < n_req)
    return {"status": "not_ready", "weeks": k, "next_look_at": nxt,
            "looks_passed_without_verdict": passed}


# ── 编排 ──────────────────────────────────────────────────────────────────────
def _adjusted_trades_summary(a_closed: List[Dict], b_closed: List[Dict],
                             since: str, before: str) -> Dict:
    """附带统计（不参与判定）：哪些笔的仓位大小被敞口门改了，改完已平仓的那部分盈亏对比。

    ⚠️ 这是效应量（B 的盈亏恒为 A 的一半 ⇒ 两者之差即效应的方向与大小），`evaluate()` 只许在
    **出结论之后**（或样本内）把它放进返回字典，见文件头「事后修订 v0.45.300」。"""
    a_by_key = {(t["ticker"], t["entry_date"]): t for t in a_closed if since <= t["entry_date"] < before}
    b_by_key = {(t["ticker"], t["entry_date"]): t for t in b_closed if since <= t["entry_date"] < before}
    # "被调整"的判据：同一笔（ticker, entry_date）的建仓市值（shares × entry_price）在
    # 两个变体里不同——直接比 shares 也行（同一 entry_price 下等价），用市值更直观。
    adjusted = [(k, a_by_key[k], b_by_key[k]) for k in a_by_key
               if k in b_by_key and round(a_by_key[k]["shares"] * a_by_key[k]["entry_price"], 2)
               != round(b_by_key[k]["shares"] * b_by_key[k]["entry_price"], 2)]
    return {
        "adjusted_closed_trades": len(adjusted),
        "pnl_sum_a": round(sum(t[1]["pnl_usd"] for t in adjusted), 2),
        "pnl_sum_b": round(sum(t[2]["pnl_usd"] for t in adjusted), 2),
    }


def evaluate(dates: List[str], since: str, before: str, sandbox_root: Path,
            *, insample: bool = False, seed: Optional[Dict[str, bytes]] = None,
            plan: Optional[Dict] = None, ohlc_store=None) -> Dict:
    """`seed`：生产在窗口起点的状态（见 `load_seed`）。**前瞻模式必传**——没有它就是 v0.45.297 之前的
    设计缺陷（空沙箱起点，自证必红）；`{}` 是显式的「生产当时也是空状态」，只给合成测试用。
    样本内模式从 `bootstrap_date` 起，生产当时本来就是空状态，**不许**传种子。"""
    if not insample and seed is None:
        raise ValueError("前瞻模式必须显式传 seed（生产窗口起点状态，见 load_seed）：空沙箱起点会让自证在真实数据上必红")
    if insample and seed:
        raise ValueError("样本内模式从 bootstrap_date 起，生产当时是空状态，不许传 seed")
    if insample and plan:
        raise ValueError("样本内模式没有生产记录可比，不许传逐日重锚方案")
    if insample and ohlc_store is not None:
        raise ValueError("回放行情库只给前瞻 run() 用（v0.45.410）；样本内照旧现场下载")
    # v0.45.408：`plan` = 逐日重锚的分段方案（`_forward_anchor_plan`）。`run()` 必传；不传 = 只有种子一个锚点
    # （一段到底，等同连续重放）——**只给合成测试用**，`TestRunSeedWiring::test_the_loaded_seed_is_handed_to_evaluate`
    # 钉住 `run()` 真的传了。
    if not insample and plan is None:
        plan = _anchor_plan(seed, [], dates)
    # v0.45.410：`ohlc_store` = 回放行情库（已落定的日线从库里读），`run()` 前瞻模式传；None = 照旧每次整段下载
    with _replay_ohlc_scope(dates, seed, extra_seeds=(plan["anchors"].values() if plan else ()),
                            store=ohlc_store) as win:
        res = _evaluate_replays(dates, since, before, sandbox_root, insample=insample, seed=seed, ohlc_window=win,
                                plan=plan)
    if win is not None:
        res["ohlc_window"] = win.stats()   # 复审 S1：降级要有机读出口（见 `_replay_ohlc_scope`）
    return res


def _seed_held_entry_dates(seed: Optional[Dict[str, bytes]]) -> List[str]:
    """种子里在场仓位的 entry_date——只用来定回放 OHLC 窗口的左端（v0.45.391）。

    **绝不抛**：种子合法性由 `load_seed` / `_apply_seed` / 重放本身把关，这里解析不了的行跳过。
    窗口因此偏窄时，那几次请求走 `_fetch_ohlc` 原直连路径并记 WARNING，结果不变——
    若在这里抛，会在重放开始前改变 `evaluate()` 对坏种子的异常形状。
    """
    blob = (seed or {}).get("positions.jsonl")
    if not isinstance(blob, (bytes, bytearray)):
        return []
    out = []
    for line in bytes(blob).decode("utf-8", "replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("entry_date"), str):
            out.append(row["entry_date"])
    return out


def _replay_ohlc_scope(dates: List[str], seed: Optional[Dict[str, bytes]], extra_seeds=(), store=None):
    """v0.45.391（实现层，不是事后修订）：一次检验里的全部重放共用**一个**回放 OHLC 窗口
    （`paper_portfolio.replay_ohlc_window`）——每个标的整段只向 yfinance 取一次，之后按区间切片。

    改动前每个快照日对每个在场仓位各取一次（键里带 as_of，缓存挡不住），窗口 8 个快照日即
    124 次调用 / ~45s，Step 11 在 09-30 被 60s 超时杀掉；且窗口只增不减。
    **不改**窗口、变体、统计量、α、盲化、自证：同一份行情下 `run()` 的输出逐字节相同
    （CHANGELOG 同版有真实数据对照）。A、B（及样本内的 A_check）在同一个窗口里跑，B 读到的
    日线与 A 逐根相同——改动前 B 靠复用 A 留在 `_PRICE_CACHE` 里的同键结果做到这一点。

    复审 S1（同版）：窗口的取数计数随结果带出（`evaluate()` / `rehearse()` 返回值的 `ohlc_window` 键，
    `status_line` 在降级时追加一段、段首换 ⚠️，`ic_rerun_readiness` 另列 attention
    `ic_rerun.fg_exposure_gate_forward.ohlc_window_degraded`）。此前整段取数全部退回直连时，机读输出与健康时
    逐字节相同（只有 stderr 的 WARNING），离 Step 11 超时只差几秒也没有任何机读字段会红。它只是取数计数：
    不含价格、净值、收益，盲化不受影响；统计量与判定不读它。
    返回的上下文管理器 yield 窗口对象（不开窗口时 yield None）。

    `store`（v0.45.410，事后修订见文件头「变体」段）：回放行情库，已落定的日线从本地读、每次只补下最近一段；
    None = 照旧整段下载（`--rehearse` / `--insample`）。
    """
    import contextlib

    import paper_portfolio as pp
    # v0.45.408：逐日重锚的每个锚点也会带着仓位起跑——窗口左端要盖住它们全部（否则那几次请求退回直连、变慢）
    held = _seed_held_entry_dates(seed) + [d for s in extra_seeds for d in _seed_held_entry_dates(s)]
    bounds = pp.replay_ohlc_bounds(dates, held)
    return pp.replay_ohlc_window(*bounds, store=store) if bounds else contextlib.nullcontext()


def _evaluate_replays(dates: List[str], since: str, before: str, sandbox_root: Path,
                      *, insample: bool, seed: Optional[Dict[str, bytes]], ohlc_window=None,
                      plan: Optional[Dict] = None) -> Dict:
    """`evaluate()` 的主体（v0.45.391 为套上回放 OHLC 窗口原样拆出，逻辑未改）。
    `ohlc_window`：本次的回放窗口对象（或 None），只给自证失败的文案用（复审 S3）。"""
    a_dir, b_dir = sandbox_root / "A_baseline", sandbox_root / "B_treatment"
    # 统计量用的 A / B：**从种子连续重放整个窗口**，v0.45.408 起也不变（逐日重锚只用于自证，见文件头）
    a = _replay_variant({}, a_dir, dates, seed=seed)
    b = _replay_variant(FG_GATE_TEST_CONFIG, b_dir, dates, seed=seed)

    out: Dict = {"mode": "insample" if insample else "forward", "n_dates": len(dates)}
    if seed and "meta.json" in seed:
        out["seed_last_run_date"] = json.loads(seed["meta.json"]).get("last_run_date")

    # v0.45.308 独立审查：A 定义为「不覆盖任何键」，隐含假设生产默认 `enabled=False`——没有任何
    # 测试钉住这个假设。若它被打破（比如已经有人把默认改成 True 却没退役本脚本），A 会悄悄变成
    # 跟 B 同一回事，ΔNAV≈0 会被误读成「门没有效应」而不是「A/B 的定义已经重合」，是静默失效。
    # 用 A 实际跑出来的 config 快照核对，破了就报 cannot_judge，不静默算出一个没意义的数。
    a_gate_enabled = ((a.get("config") or {}).get("fg_exposure_gate") or {}).get("enabled")
    if a_gate_enabled is not False:
        return {**out, "status": "cannot_judge",
                "reason": (f"A（baseline）实际用的 fg_exposure_gate.enabled={a_gate_enabled!r}，"
                          "不是预期的 False——生产默认配置已经变了，A 不再代表「门关闭」，"
                          "本检验前提不成立")}

    if insample:
        # 样本内没有"生产实际记录"可比——自证换成检查机制本身没写错：
        # A（enabled=False）与"完全不传 fg_exposure_gate 覆盖"必须逐笔相同
        # （这正是 Part 1 落地时的核心前提，这里顺带在真实前瞻脚本路径上再核一遍）。
        a_entries = _entries_in_window(a["closed"], a["open_positions"], since, before)
        a_again = _replay_variant({"fg_exposure_gate": {"enabled": False}}, sandbox_root / "A_check", dates)
        a_again_entries = _entries_in_window(a_again["closed"], a_again["open_positions"], since, before)
        mechanism_ok = a_entries == a_again_entries
        out["mechanism_selfcheck_ok"] = mechanism_ok
        if not mechanism_ok:
            return {**out, "status": "cannot_judge",
                    "reason": "机制自检失败：baseline(默认配置) 与显式 enabled=False 重放结果不一致，"
                             "重放机制本身有问题，不是效应"}
    else:
        real_entries = _real_recorded_entries(since, before)
        # v0.45.408：判定用逐日重锚的 A；连续 A（就是统计量那份）的复现只作诊断
        sp = _selfproof_stats(real_entries, _segmented_entries(plan, sandbox_root))
        sp_cont = _selfproof_stats(real_entries, _entries_in_window(a["closed"], a["open_positions"], since, before))
        out["selfproof"] = {"real_entries": sp["total"], "reproduced": sp["exact"],
                            "decision_reproduced": sp["decision"], "a_only_entries": sp["a_only"]}
        out["selfproof_continuous"] = {"real_entries": sp_cont["total"], "reproduced": sp_cont["exact"],
                                       "decision_reproduced": sp_cont["decision"], "a_only_entries": sp_cont["a_only"]}
        out["selfproof_segments"] = plan["info"]
        out["selfproof_rate"] = sp["rate"]
        out["selfproof_decision_rate"] = sp["decision_rate"]
        if sp["total"] == 0:
            return {**out, "status": "not_ready", "weeks": 0, "next_look_at": LOOKS[0][0],
                    "looks_passed_without_verdict": [],
                    "reason": f"窗口内生产还没有任何真实开仓记录（{since}~{before}）"}
        if sp["rate"] is None or sp["rate"] < SELFPROOF_MIN_RATE:
            ohlc = ohlc_window.stats() if ohlc_window is not None else None
            return {**out, "status": "cannot_judge", "reason": _selfproof_failure_reason(sp, ohlc, plan["info"])}

    weeks = weekly_deltas(a["equity"], b["equity"])
    out["weeks_available"] = len(weeks)

    if insample:  # 样本内不盲化、不走检视：它是生成假设/自检机制的数据
        return {**out, "status": "insample",
                "adjusted_trades": _adjusted_trades_summary(a["closed"], b["closed"], since, before),
                "stats_all_weeks": one_sided_greater_than_zero([w["delta"] for w in weeks]) if weeks else None,
                "weekly_deltas": weeks}

    verdict = decide(weeks)
    out.update(verdict)
    # 盲化在数据结构上（v0.45.300）：附带的「被调整并已平仓的已实现盈亏对比」是效应量，只在出结论时
    # 才放进返回字典。此前它在 `decide()` 之前就写进 `out`，未到检视点也会随 `--json` / 直接调用
    # `run()` 带出——与 `decide()` 自己「未到结论时返回值里不含任何效应量」的约定矛盾。
    if verdict["status"] in ("confirmed", "not_confirmed"):
        out["adjusted_trades"] = _adjusted_trades_summary(a["closed"], b["closed"], since, before)
    return out


def _snapshot_dates_in_window(since: str, before: str) -> List[str]:
    import paper_portfolio as pp
    return sorted(d for d in pp._all_snapshot_dates()
                  if pp.CONFIG["bootstrap_date"] <= d and since <= d < before)


def run(insample: bool = False, today: Optional[str] = None) -> Dict:
    import paper_portfolio as pp

    if not any(pp.SNAPSHOT_DIR.glob("analysis-*-ml-*.json")) and not any(pp.SNAPSHOT_DIR.glob("*_*.json")):
        return {"status": "cannot_judge", "reason": f"{pp.SNAPSHOT_DIR} 下没有任何历史快照（路径错了？）"}

    today_d = today or dt.date.today().isoformat()
    since, before = (pp.CONFIG["bootstrap_date"], FORWARD_START) if insample else (FORWARD_START, today_d)
    dates = _snapshot_dates_in_window(since, before)
    excluded: List[str] = []
    if not insample:
        # 事后修订 v0.45.503：协议排除日（`signal_archive.FORWARD_TEST_EXCLUDED_DAYS`）A / B 两臂与自证都不重放；
        # 前瞻模式的每个返回都带 `forward_test_excluded_days`（见 `_tag`）。
        import signal_archive
        excluded = [d for d in dates if signal_archive.forward_test_excluded(d)]
        dates = [d for d in dates if d not in excluded]

    def _tag(res: Dict) -> Dict:
        if not insample:
            res["forward_test_excluded_days"] = excluded
        return res

    if not insample and not dates:
        days = (dt.date.fromisoformat(today_d) - dt.date.fromisoformat(FORWARD_START)).days
        res = {"status": "not_ready", "weeks": 0, "next_look_at": LOOKS[0][0],
              "looks_passed_without_verdict": [], "mode": "forward", "n_dates": 0,
              "reason": f"尚无 {FORWARD_START} 起的前瞻样本"}
        if days > STALE_DAYS:
            res["stale"] = True
            res["reason"] = f"登记后 {days} 天仍无前瞻样本 —— 扫描停了，或快照不在 {pp.SNAPSHOT_DIR}"
        return _tag(res)

    seed: Optional[Dict[str, bytes]] = None
    if not insample:
        try:
            seed = load_seed()
        except SeedError as e:
            # 绝不退回空沙箱：那会让自证在真实数据上必红，且原因会被读成「评分链被改」。
            return _tag({"status": "cannot_judge", "mode": "forward", "n_dates": len(dates),
                         "reason": f"窗口起点种子不可用：{e}"})
        try:
            plan = _forward_anchor_plan(seed, dates)
        except SeedError as e:
            # v0.45.408：同理绝不退回连续重放——那正是逐日重锚要修掉的东西。
            return _tag({"status": "cannot_judge", "mode": "forward", "n_dates": len(dates),
                         "reason": f"逐日锚点不可用：{e}"})

    with tempfile.TemporaryDirectory(prefix="fg_gate_fwd_") as tmp:
        if insample:
            return evaluate(dates, since, before, Path(tmp), insample=True, seed=None)
        return _tag(evaluate(dates, since, before, Path(tmp), insample=False, seed=seed, plan=plan,
                             ohlc_store=_forward_ohlc_store()))


def _forward_ohlc_store():
    """前瞻 `run()` 用的回放行情库（v0.45.410）。目录 `PATHS.replay_ohlc_state` 调用时求值——测试里跟着
    `ALPHA_HIVE_HOME` 进沙箱。`experiments/replay_ohlc_window_premise.py` 把它换成 `lambda: None`：
    那个脚本核的是「整段切片 ≡ 逐次直连」，行情库会把已落定的日子换成首次落定的值、混淆它要核的东西。"""
    from hive_logger import PATHS
    from replay_ohlc_store import ReplayOhlcStore
    return ReplayOhlcStore(PATHS.replay_ohlc_state)


def rehearse(since: str, before: str, repo_root: Optional[Path] = None,
             backup_repo: Optional[Path] = None) -> Dict:
    """自证演练：任一窗口，从 git 现取「窗口首日前」的生产状态播种，**只重放 A**，报复现率。

    不跑 B、不算周度差、不出任何统计量——只回答「A 还能不能复现生产」，所以没有泄漏效应量的风险。
    这是本检验预注册前缺失的「先见过绿」的动作（v0.45.297）：自证若从没在真实数据上绿过，
    它红的时候你就分不清是被测对象坏了还是自证自己坏了。
    """
    out: Dict = {"mode": "rehearse", "since": since, "before": before}
    # v0.45.408 二次检查：代码仓库的状态提交止于 2026-09-25，之后的窗口起点只在数据备份仓库里
    from hive_logger import PATHS
    seed = manifest = None
    errors = []
    for name, repo in ((SOURCE_CODE_REPO, repo_root),
                       (SOURCE_DATA_BACKUP, backup_repo if backup_repo is not None else PATHS.data_backup_repo)):
        try:
            seed, manifest = build_seed_from_git(since, repo)
            out["seed_source"] = name
            break
        except SeedError as e:
            errors.append(f"{name}：{e}")
    if seed is None:
        return {**out, "status": "cannot_judge", "reason": "无法取窗口起点状态：" + "；".join(errors)}
    out["seed_commit"] = manifest["source"]["commit"]
    out["seed_last_run_date"] = manifest["seed_last_run_date"]
    dates = _snapshot_dates_in_window(since, before)
    out["n_dates"] = len(dates)
    if not dates:
        return {**out, "status": "not_ready", "reason": f"窗口 [{since}, {before}) 内没有快照日"}
    real = _real_recorded_entries(since, before)
    if not real:
        return {**out, "status": "not_ready", "reason": f"窗口 [{since}, {before}) 内生产没有真实开仓记录，无从比对"}
    try:
        plan = _rehearse_anchor_plan(seed, dates, repo_root, backup_repo)
    except SeedError as e:
        return {**out, "status": "cannot_judge", "reason": f"逐日锚点不可用：{e}"}
    with tempfile.TemporaryDirectory(prefix="fg_gate_rehearse_") as tmp, \
            _replay_ohlc_scope(dates, seed, extra_seeds=plan["anchors"].values()) as win:
        a = _replay_variant({}, Path(tmp) / "A_baseline", dates, seed=seed)   # 连续 A：只作诊断
        seg = _segmented_entries(plan, Path(tmp))
    ohlc = win.stats() if win is not None else None
    sp = _selfproof_stats(real, seg)
    sp_cont = _selfproof_stats(real, _entries_in_window(a["closed"], a["open_positions"], since, before))
    out["selfproof"] = {"real_entries": sp["total"], "reproduced": sp["exact"], "decision_reproduced": sp["decision"],
                        "a_only_entries": sp["a_only"]}
    out["selfproof_continuous"] = {"real_entries": sp_cont["total"], "reproduced": sp_cont["exact"],
                                   "decision_reproduced": sp_cont["decision"], "a_only_entries": sp_cont["a_only"]}
    out["selfproof_segments"] = plan["info"]
    out["selfproof_rate"] = sp["rate"]
    out["selfproof_decision_rate"] = sp["decision_rate"]
    if ohlc is not None:
        out["ohlc_window"] = ohlc   # 复审 S1：同 evaluate()
    if sp["rate"] < SELFPROOF_MIN_RATE:
        return {**out, "status": "cannot_judge", "reason": _selfproof_failure_reason(sp, ohlc, plan["info"])}
    return {**out, "status": "rehearsal_ok"}


def ohlc_window_degraded(res: Dict) -> bool:
    """回放 OHLC 窗口降级了吗（`ohlc_window.degraded`：有标的整段取数退回直连 / 有请求落在窗口外）。
    `status_line` 与 `ic_rerun_readiness` 的 attention 都按它判，不各写一份判据。"""
    ow = res.get("ohlc_window")
    return isinstance(ow, dict) and ow.get("degraded") is True


def _ohlc_window_note(res: Dict) -> str:
    """降级时追加在进度行末尾的一句（健康时为空串 ⇒ 进度行与复审前逐字相同）。不含 `｜`（`--quiet` 的段分隔符）。"""
    if not ohlc_window_degraded(res):
        return ""
    ow = res["ohlc_window"]
    st = ow.get("store") or {}
    bits = []
    if ow.get("fallback"):
        bits.append(f"{ow['fallback']}/{ow.get('wide_fetches')} 个标的整段取数失败")
    if ow.get("out_of_window"):
        bits.append(f"{ow['out_of_window']} 次请求落在窗口外")
    slow = bool(bits)
    # v0.45.410：行情库自己的问题——本次结果不受影响，但下次照样整段下载、慢回去
    if st.get("invalid_files"):
        bits.append(f"行情库 {len(st['invalid_files'])} 个文件读不懂（已改名留证、本次重新整段下载）")
    elif st.get("quarantined"):   # 二次检查：以前改名留证的坏文件还在 ⇒ 一直报，人看过删掉才消
        bits.append(f"行情库目录里留着 {len(st['quarantined'])} 个改名留证的坏文件（对应标的的冻结历史已按当时的 Yahoo "
                    "重建；看过后删掉才会消）")
    if st.get("write_errors"):
        bits.append(f"行情库写入失败 {len(st['write_errors'])} 次（下次仍要整段下载）")
    if st.get("as_of_unknown"):   # v0.45.415 二次检查：应恒为 0
        bits.append(f"行情库 {st['as_of_unknown']} 次请求不知道重放日、用了最新版本（有回放没经 run_replay，时点数据在这些"
                    "请求上失效）")
    empty =(f"，其中直连 {ow.get('direct_empty')}/{ow.get('direct_requests')} 次一根 bar 都没拿到"
             if ow.get("direct_empty") else "")
    if not slow:
        tail = ""
    elif st:
        tail = (" ⇒ 这些标的碰到未落定日子的请求退回逐次直连（只是慢，Step 11 可能超时；"
                f"另有 {st.get('served_on_fallback', 0)} 次请求由行情库已落定段回答）")
    else:
        tail = " ⇒ 这些请求退回逐次直连（结果同改动前的逐次取数，只是慢——Step 11 可能超时）"
    return f"；⚠️ 回放行情窗口降级：{'、'.join(bits) or '原因未知'}{tail}{empty}"


def _ohlc_store_alarm(res: Dict) -> bool:
    """近 `revision_alarm_days` 天**确认**了修订（多半是拆股回溯复权）⇒ 段首 ⚠️ + attention `….ohlc_store_revised`。
    v0.45.415 起回放按时点取版本，A / B 如实复现生产当时看到的价格。v0.45.416 起生产遇拆股按日线把在场仓位换到复权口径
    （判不了就当天不碰、记 `split_unresolved`）——这条路径极少走到，且回放里拆股记录取不到而生产取到了会让 A 分叉，需人看。
    过了这几天只陈述（窗口左端固定、修订会一直在窗口里，永久 ⚠️ 会把人训练成无视 ⚠️）。"""
    st = (res.get("ohlc_window") or {}).get("store") or {}
    return bool(st.get("revised_recent"))


def _ohlc_store_note(res: Dict) -> str:
    """v0.45.410 / 415：行情库里有已落定、之后被 Yahoo 改过的日线（拆股回溯复权 / 数据修订）——按时点重放：生效日之前的
    重放日用旧值、之后用新值。只要窗口里有，就每次都报；近几天才确认的另带 ⚠️ 与要人看的理由（`_ohlc_store_alarm`）。"""
    st = (res.get("ohlc_window") or {}).get("store") or {}
    n = st.get("revised_bars")
    if not n:
        return ""
    names = "、".join(st.get("revised_tickers", [])[:5])
    if _ohlc_store_alarm(res):
        recent = "、".join(st.get("revised_recent_tickers", [])[:5])
        return (f"；⚠️ 行情库：{recent} 近 {st.get('revision_alarm_days')} 天确认了 {st['revised_recent']} 根已落定日线被 "
                "Yahoo 改了（多半是拆股回溯复权）——生产纸面组合遇拆股按 v0.45.416 把在场仓位换到复权口径（判不了则当天不碰、"
                f"记 split_unresolved），A / B 按时点数据如实复现；需人看（窗口内共 {n} 根，按时点：生效日之前用旧值、之后用新值）")
    return f"（行情库：{names} 共 {n} 根已落定日线 Yahoo 后来改了，按时点重放：生效日之前用旧值、之后用新值）"


def _ohlc_gap_unobserved_note(res: Dict) -> str:
    """v0.45.415 二次检查：确认修订时有缺口日没有「改之前」的观察（没留住拆股前那次下载、或它没覆盖到——如拆股前一天恰好
    漏数据），只能按新值落定：那几个重放日 A / B 可能与生产不同（自证会报出来）。只要窗口里有就每次都报，不换图标。"""
    st = (res.get("ohlc_window") or {}).get("store") or {}
    n = st.get("unobserved_gap_days")
    if not n:
        return ""
    names = "、".join(st.get("unobserved_gap_tickers", [])[:5])
    return (f"（行情库：{names} 有 {n} 个缺口日没有拆股 / 修订之前的观察，只能按新值——那几个重放日可能与生产不同，"
            "自证会报出来）")


def _anchor_gap_note(res: Dict) -> str:
    """v0.45.408：逐日锚点的缺口（并入前一段的多日段 / 坏锚点 / 生产没处理的快照日）。没有缺口时为空串。
    缺口只会让那几天退回连续重放（更严，不会更松），所以不换图标，但要看得见。"""
    seg = res.get("selfproof_segments") or {}
    bits = []
    if seg.get("multi_day_segments"):
        bits.append(f"{len(seg['multi_day_segments'])} 段跨多天（缺锚点）")
    if seg.get("stale_anchor_segments"):
        bits.append(f"{len(seg['stale_anchor_segments'])} 段锚点比生产前一次运行旧")
    if seg.get("invalid_anchors"):
        bits.append(f"{len(seg['invalid_anchors'])} 个坏锚点")
    if seg.get("production_unprocessed_dates"):
        bits.append(f"生产没处理 {len(seg['production_unprocessed_dates'])} 个快照日")
    return f"（逐日锚点：{'、'.join(bits)}）" if bits else ""


def status_line(res: Dict) -> str:
    """一行进度，供 `ic_rerun_readiness` 摘要行引用。不含效应量。

    回放行情窗口降级时（复审 S1）末尾追加一段，`not_ready` 的段首由 ⏳ 换成 ⚠️（与 attention 的 warn 条目
    对得上，见 `tests/test_step_contract_ic_rerun.py::TestAttentionMatchesRenderedIcons`）；健康时逐字不变。"""
    s = res.get("status")
    note = _ohlc_window_note(res)
    rev = _ohlc_store_note(res) + _ohlc_gap_unobserved_note(res)   # v0.45.410：只陈述、不换图标
    if s == "cannot_judge":
        return f"⚠️ F&G 敞口门前瞻检验无法判定：{res.get('reason')}{rev}{note}"
    if s == "not_ready":
        extra = f"（中期未过界，继续攒到 {res['next_look_at']} 周）" if res.get("looks_passed_without_verdict") else ""
        rate = res.get("selfproof_rate")
        proof = f"，自证 {rate:.0%}" if rate is not None else ""
        # v0.45.396 / 401：统计量那份（连续）A 比生产多开的仓位——它说明统计量的 A 与生产差在哪里。
        # 逐日自证的 `a_only` 不用在这里：同一批多开会在生产连挂的每一天各算一次。图标不变：自证确实过了。
        a_only = (res.get("selfproof_continuous") or {}).get("a_only_entries")
        if a_only:
            proof += f"（统计用的 A 比生产多开 {a_only} 笔）"
        proof += _anchor_gap_note(res) + rev
        why = f"（{res['reason']}）" if res.get("reason") else ""
        icon = "⚠️" if res.get("stale") or note or _ohlc_store_alarm(res) else "⏳"
        return f"{icon} F&G 敞口门前瞻检验：{res.get('weeks', 0)}/{res['next_look_at']} 个合格周{extra}{proof}{why}{note}"
    if s in ("confirmed", "not_confirmed"):
        return (f"🔔 F&G 敞口门前瞻检验已到{res['look']}检视点 —— 跑 "
                "`/usr/local/bin/python3 experiments/fg_exposure_gate_forward_test.py` 看结论"
                f"（需人判断，勿自动改 CONFIG）{rev}{note}")
    return f"⚠️ F&G 敞口门前瞻检验状态未知：{s}{rev}{note}"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="F&G 组合层敞口控制门前瞻检验（预注册）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--today", help="覆盖今天的日期（测试用，YYYY-MM-DD）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--insample", action="store_true", help="样本内复核（生成假设/自检机制，不能用来确认）")
    mode.add_argument("--rehearse", nargs=2, metavar=("SINCE", "BEFORE"),
                      help="自证演练：对窗口 [SINCE, BEFORE) 只重放 A、报复现率（不跑 B、不出统计量）")
    mode.add_argument("--build-seed", action="store_true",
                      help="从 git 历史生成冻结种子（一次性；拒绝覆盖已有种子）")
    mode.add_argument("--build-anchors", action="store_true",
                      help="从代码仓库历史生成逐日重锚的冻结锚点（一次性；拒绝覆盖）")
    args = ap.parse_args(argv)

    if args.build_seed:
        try:
            files, manifest = build_seed_from_git(FORWARD_START)
            write_seed_dir(_seed_dir(), files, manifest)
        except (SeedError, FileExistsError) as e:
            print(f"❌ 生成种子失败：{e}", file=sys.stderr)
            return 3
        print(f"✅ 已冻结种子 → {_seed_dir()}\n   来源提交 {manifest['source']['commit']}"
              f"（last_run_date={manifest['seed_last_run_date']}）")
        return 0

    if args.build_anchors:
        try:
            anchors, manifest = build_frozen_anchors_from_git(FORWARD_START)
            write_frozen_anchors(_seed_dir() / ANCHORS_DIRNAME, anchors, manifest)
        except (SeedError, FileExistsError) as e:
            print(f"❌ 生成冻结锚点失败：{e}", file=sys.stderr)
            return 3
        print(f"✅ 已冻结 {len(anchors)} 个锚点 → {_seed_dir() / ANCHORS_DIRNAME}（{', '.join(sorted(anchors))}）")
        return 0

    # v0.45.308：崩溃（未捕获异常）与「未就绪」共用退出码 1，两者无法区分——`main()` 唯一没有
    # try/except 的分支。`run`/`rehearse` 内部已经把 `SeedError` 之外能预见的失败都渲染成
    # `cannot_judge`（exit 3），这里只兜底真正意外的崩溃（比如库文件损坏），同样报 3，
    # 绝不让它悄悄读成「正常等待」。
    try:
        res = rehearse(*args.rehearse) if args.rehearse else run(insample=args.insample, today=args.today)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        else:
            _print_human(res)
    except Exception as e:
        print(f"❌ 崩溃（不是「未就绪」）：{type(e).__name__}: {e}", file=sys.stderr)
        return 3
    return {"confirmed": 0, "not_confirmed": 0, "insample": 0, "rehearsal_ok": 0,
            "not_ready": 1}.get(res.get("status"), 3)


def _print_selfproof_details(res: Dict) -> None:
    """v0.45.408：逐日重锚的分段情况与连续 A 的复现（诊断）。都只有 A 的计数，没有效应量。"""
    seg, cont = res.get("selfproof_segments"), res.get("selfproof_continuous")
    if seg:
        print(f"  逐日重锚：{seg.get('segments')} 段｜锚点来源 {seg.get('anchor_sources')}｜跨多天的段 "
              f"{seg.get('multi_day_segments') or '无'}｜坏锚点 {list(seg.get('invalid_anchors') or {}) or '无'}"
              f"｜生产没处理的快照日 {seg.get('production_unprocessed_dates') or '无'}")
        print(f"  按生产没有日线重放的故障日：{seg.get('ohlc_outage_days') or '无'}｜挡下的请求 "
              f"{seg.get('ohlc_masked_requests') or '无'}｜日线时有时无（未遮）{seg.get('ohlc_partial_days') or '无'}"
              f"｜有故障形状却未记 {seg.get('ohlc_outage_signature_unmarked') or '无'}")
    if cont:
        print(f"  连续 A（统计量那份，只作诊断）：精确 {cont.get('reproduced')}/{cont.get('real_entries')}｜决策层 "
              f"{cont.get('decision_reproduced')}/{cont.get('real_entries')}｜比生产多开 {cont.get('a_only_entries')} 笔")


def _print_human(res: Dict) -> None:
    print("━" * 72)
    print(f"🐝 F&G 敞口门前瞻检验（{res.get('mode', '?')}）")
    print("━" * 72)
    if ohlc_window_degraded(res):   # 复审 S1：人读输出同样要看得见（演练分支不经 status_line）
        print("  " + _ohlc_window_note(res).lstrip("；"))
    st = (res.get("ohlc_window") or {}).get("store")
    if st:   # v0.45.410
        print(f"  回放行情库：整段 {st['full_fetches']}、补尾 {st['tail_fetches']} 个标的，库直接回答 {st['served_from_store']} 次请求"
              f"｜新落定 {st['settled_days_added']} 天｜已落定后被 Yahoo 改过 {st['revised_bars']} 根（沿用首次落定的值）")
    if res.get("mode") == "rehearse":
        sp = res.get("selfproof") or {}
        print(f"  演练窗口 [{res.get('since')}, {res.get('before')})｜播种提交 {str(res.get('seed_commit'))[:8]}"
              f"（last_run_date={res.get('seed_last_run_date')}）｜日期数 {res.get('n_dates')}")
        if sp:
            print(f"  精确复现 {sp['reproduced']}/{sp['real_entries']}｜决策层复现 "
                  f"{sp['decision_reproduced']}/{sp['real_entries']}（判定只看精确层，阈值 {SELFPROOF_MIN_RATE:.0%}）"
                  f"｜逐日多开 {sp.get('a_only_entries', '?')} 笔次（不进判定）")
        _print_selfproof_details(res)
        print("  结论：" + ("✅ 自证通过 —— A 能逐分复现生产" if res.get("status") == "rehearsal_ok"
                         else f"❌ {res.get('status')}：{res.get('reason')}"))
        return
    print(f"  日期数 {res.get('n_dates')}｜自证 {res.get('selfproof')}｜可用周数 {res.get('weeks_available')}")
    _print_selfproof_details(res)
    s = res.get("status")
    if s in ("confirmed", "not_confirmed"):
        st = res["stats"]
        print(f"  {res['look']}检视（前 {st['n']} 个合格周，单侧 α={res['alpha']}）："
              f"周均 ΔNAV% {st['mean']:+.4f}  t={st['t'] if st['t'] is None else round(st['t'], 2)}  p={st['p']:.4f}")
        print(f"  附带：被调整并已平仓的笔数 {res['adjusted_trades']['adjusted_closed_trades']}｜"
              f"这些笔的已实现盈亏 A={res['adjusted_trades']['pnl_sum_a']:+.2f} "
              f"vs B={res['adjusted_trades']['pnl_sum_b']:+.2f}")
        print("  结论：" + ("✅ 确认 —— 评估把 CONFIG['fg_exposure_gate']['enabled'] 改 True（用户拍板，非自动）"
                         if s == "confirmed" else "❌ 未确认 —— 保持默认关闭，登记结案"))
    elif s == "insample":
        st = res.get("stats_all_weeks")
        if st:
            print(f"  样本内（仅复核，不能确认）：{res['weeks_available']} 周，"
                  f"周均 ΔNAV% {st['mean']:+.4f} 单侧 p={st['p']:.4f}")
        print(f"  机制自检：{'✅ 通过' if res.get('mechanism_selfcheck_ok') else '❌ 失败'}")
    else:
        print("  " + status_line(res))


if __name__ == "__main__":
    sys.exit(main())
