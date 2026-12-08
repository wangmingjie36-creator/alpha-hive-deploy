#!/usr/bin/env python3
"""
🔔 Alpha Hive 智能告警系统
实时异常检测 + 多渠道通知 + 智能优先级排序
"""

import json
import math
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List, Dict, Optional
from enum import Enum

from hive_logger import PATHS, get_logger
from production_sync import OK_OUTCOMES

#: 扫描前同步非 OK 结局 → 这一轮实际跑的是什么（v0.45.223）
_SYNC_MEANING = {
    "ff_refused": "快进被拒，本轮跑的是 origin/main 之前的旧代码",
    "local_ahead": "生产在跑 main 上没有的提交（本地未推送），不是旧代码",
    "diverged": "既缺 main 的新提交、又含 main 没有的提交",
    "not_on_main": "生产 checkout 不在 main 分支上，跑的是那个分支的代码",
}

_log = get_logger("alerts")

#: v0.45.444：新闻通道「没走配置的主源」的标的占比，超过即 P1（v0.45.445 起主源 Massive）。
#: AV 时代常态是 0.20–0.27（30>25 的结构性本地配额 + 开跑第一秒的每分钟限速），所以 444 定的是 0.40；
#: Massive 无日上限、5 次/分钟远高于扫描节奏（≈1.2 只/分钟）⇒ 常态应接近 0，降到 0.20（30 只里 ≥7 只降级才报）。
#: 降级去的 Yahoo 是另一套分类器，同票系统性低约 27 分（2026-10-08 校准）——比例一高，横截面就是两种量纲混算。
NEWS_NON_PRIMARY_P1_SHARE = 0.20
#: 已知来源的标的少于这个数就不判（Buzz 大面积报错时比例没有意义），改报 P2「无法判定」。
NEWS_MIN_KNOWN = 10

#: v0.45.569：Step 2 用掉**它自己的超时预算**的这个比例即 P1「性能异常」（= 余量 < 25%）。预算是编排器按只数算的
#: `STEP2_TIMEOUT`，经 status.json 的 `step2_budget` 进来 ⇒ 告警线随预算 / 名单长度移动，**不是秒数常数**。
#: 此前是 `total_duration_seconds > perf_baseline_seconds(缺省 5.0，没有任何调用方传过) × 1.5`，而真实扫描 1200–3800 秒
#: ⇒ 每个跑完的扫描日都报「性能下降 24000–76000%」（恒真闸，把人训练成忽略 P1）。
#: 为什么以预算为尺：Step 2 超时 = 全有或全无、无同日重试，整天永久丢失（09-21 / 09-23）；用掉的比例就是「离丢一天还差多远」。
#: 标定（编排器日志「Step 2 预算余量」，09-22…10-20 共 20 个 30 只扫描日，各按当天预算）：正常日用掉 17–68%
#: （3600s 预算时代多在 55–68%，5400s 起 36%）；09-24（yfinance 429 风暴）74% 不响；10-12（余量 13%，唯一擦边）87% 响；
#: 09-23（CBOE 陈旧级联）外推 ≈4900/5400 = 91% 响。⚠️ 75% 是主观取值、未经前向检验。
#: 守卫 `tests/test_alert_step2_budget.py`：真实日回放 + 正常日离告警线 ≥1.25 倍 + 告警线低于超时本身（两头都钉）。
STEP2_BUDGET_USED_P1 = 0.75

#: 2026-12-07：扫描结束时某只票的 CBOE 文件仍落后应有交易日**这么多个交易日**及以上 ⇒ P1「CBOE 停更」（逐票列出）。
#: 2 = 落后 1 个交易日的（早上读到昨天的文件、CDN 晚刷新几十分钟，08-26 TMUS 型）不报；停一整天以上才报。
#: 起因 2026-11-23 起约 16 只票的 CBOE 文件停更一两周：此前只有 day_health 在覆盖率跌破 70% 时才红，停 5 只、10 只都没人知道。
CBOE_STALL_SESSIONS_P1 = 2
#: 2026-12-07：卖权行权价账本某一档本轮不可得行数占比超过它 ⇒ P2。平日 30 只里 1 只不可得（BRK-B 类，3%）是常态；
#: 11-24 起每天 16~20/30（53~67%）。0.30 = 30 只里 ≥ 10 只。
SELL_STRIKE_UNAVAILABLE_P2 = 0.30

#: v0.45.578：partial 兜底告警列「非正常结局的步骤」时视为正常的取值（只影响展示，不影响是否报警）。
_STEP_OK_STATUSES = frozenset({"success", "complete", "skipped", "skipped_builtin", "skipped_manual"})


def _finite_number(x) -> bool:
    """int / float、非 bool、有限值。JSON 里的 null / 字符串 / NaN 都不算。"""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _ran_from_production_clone(scan_timing: Dict) -> bool:
    """本轮扫描的代码目录（扫描启动时 `code_version.repo_dir`）是不是生产独立克隆（v0.45.432）。

    取不到 / 解析不了 ⇒ False（不据此报警：判不了不等于该报）。比较走 `os.path.realpath`，
    不认符号链接 / `..` 的写法差异。
    """
    repo_dir = (scan_timing.get("code_version") or {}).get("repo_dir")
    if not repo_dir:
        return False
    try:
        import production_clone
        return os.path.realpath(repo_dir) == os.path.realpath(production_clone.default_dest())
    except Exception:  # noqa: BLE001 —— 判不了就不报，见 docstring
        return False


class AlertLevel(Enum):
    """告警级别"""
    CRITICAL = "CRITICAL"  # P0: 系统完全失败
    HIGH = "HIGH"          # P1: 关键步骤失败
    MEDIUM = "MEDIUM"      # P2: 性能下降/低分报告
    INFO = "INFO"          # 信息提示


# 中文告警消息
ALERT_MESSAGES_CN = {
    'pipeline_failed': '完整流程失败',
    'step_failed': '步骤失败',
    'performance_degradation': '性能异常',
    'no_report': '未生成报告',
    'low_scores': '机会评分偏低',
    'very_low_top': '最高分过低',
    'deployment_failed': 'GitHub 部署失败'
}


class Alert:
    """告警对象"""

    def __init__(self, level: AlertLevel, message: str, details: Dict = None, tags: List[str] = None):
        self.level = level
        self.message = message
        self.details = details or {}
        self.tags = tags or []
        self.timestamp = datetime.now().isoformat()

    def to_dict(self) -> Dict:
        return {
            "level": self.level.value,
            "message": self.message,
            "details": self.details,
            "tags": self.tags,
            "timestamp": self.timestamp
        }

    def to_slack_format(self) -> Dict:
        """转换为 Slack 消息格式"""
        color_map = {
            AlertLevel.CRITICAL: "#FF0000",
            AlertLevel.HIGH: "#FF9900",
            AlertLevel.MEDIUM: "#FFCC00",
            AlertLevel.INFO: "#0099FF"
        }

        emoji_map = {
            AlertLevel.CRITICAL: "🚨",
            AlertLevel.HIGH: "⚠️ ",
            AlertLevel.MEDIUM: "⏱️ ",
            AlertLevel.INFO: "ℹ️ "
        }

        return {
            "color": color_map[self.level],
            "pretext": f"{emoji_map[self.level]} {self.level.value}",
            "title": self.message,
            "fields": [
                {"title": key, "value": str(value), "short": True}
                for key, value in self.details.items()
            ],
            "ts": int(datetime.fromisoformat(self.timestamp).timestamp())
        }


class AlertAnalyzer:
    """告警分析引擎"""

    def __init__(self, report_dir: Path = None):
        # v0.45.569：删掉 `perf_baseline_seconds=5.0`——性能告警线改由 status.json 的 Step 2 预算导出
        # （见 `STEP2_BUDGET_USED_P1`）。别再加秒数常数基线：没有调用方会传，缺省值就是生产值。
        self.report_dir = report_dir or PATHS.home
        self.alerts: List[Alert] = []
        # v0.45.47：记录**哪些检查没能执行**。
        # 「零告警」有两种完全不同的成因——「查过了，没问题」与「根本没查成」，
        # 而旧实现把两者都渲染成 "No alerts detected - system healthy"。
        # 告警系统自己静默失效，是最不该发生的一种静默失效。
        self.checks_skipped: List[str] = []

    def analyze(self, status_json_path: Path) -> List[Alert]:
        """分析执行结果并生成告警"""
        self.alerts = []
        self.checks_skipped = []

        try:
            with open(status_json_path, 'r', encoding='utf-8') as f:
                status = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            # 无法读取 status.json
            _log.error("Failed to read status.json: %s", e, exc_info=True)
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                "Cannot read status.json",
                {"error": str(e)},
                ["system", "file_io"]
            ))
            return self.alerts

        # 1. 检测 P0: 总体失败
        if status.get('status') == 'failed':
            self.alerts.append(Alert(
                AlertLevel.CRITICAL,
                "🚨 【P0 严重】完整流程失败",
                {
                    "系统状态": "失败",
                    "影响范围": "全部步骤",
                    "建议": "立即查看日志，排查根本原因"
                },
                ["critical", "pipeline"]
            ))
            return self.alerts  # P0 优先返回

        # 2. 检测 P1: 步骤失败
        # v0.45.47：`.get('steps_result', {})` 拿到空 dict 时循环直接不执行，
        # 于是「一个失败步骤都没有」与「编排器没写这个字段」产出完全相同的结果。
        steps_result = status.get('steps_result')
        if not isinstance(steps_result, dict) or not steps_result:
            self.checks_skipped.append("步骤失败检查（status.json 缺 steps_result）")
            _log.warning("status.json 无 steps_result —— **步骤失败检查未执行**，"
                         "本次「无告警」不等于「无失败」")
            steps_result = {}
        for step_name, step_result in steps_result.items():
            if not isinstance(step_result, dict):
                # v0.45.386：此前 .get 直接 AttributeError、整个 Step 6 崩；编排器 B 的兜底恒写对象，
                # 这里只是兜底并留痕（「没查成」不渲染成「查过了没事」）
                self.checks_skipped.append(f"步骤失败检查：{step_name} 不是对象（{type(step_result).__name__}）")
                _log.warning("steps_result.%s 不是对象（%s）—— 该步的失败检查未执行",
                             step_name, type(step_result).__name__)
                continue
            if step_result.get('status') == 'failed':
                self.alerts.append(Alert(
                    AlertLevel.HIGH,
                    f"⚠️ 【P1 高】步骤失败：{step_name}",
                    {
                        "步骤": step_name,
                        "耗时": f"{step_result.get('duration_seconds', 'N/A')}秒",
                        "状态": "失败"
                    },
                    ["step_failure", step_name]
                ))
            elif step_result.get('status') == 'timeout':
                # v0.45.578：编排器对 Step 3 rc=124 记 timeout 并置 partial（Step 2 超时同样有 timeout 这个取值），
                # 此前只认 failed ⇒ 超时那轮零告警；v0.45.569 删掉恒真的性能 P1 之后会报「system healthy」。
                self.alerts.append(Alert(
                    AlertLevel.HIGH,
                    f"⚠️ 【P1 高】步骤超时：{step_name}",
                    {
                        "步骤": step_name,
                        "耗时": f"{step_result.get('duration_seconds', 'N/A')}秒",
                        "状态": "超时被杀",
                    },
                    ["step_failure", step_name]
                ))
            elif step_name == 'step2_hive_analysis' and step_result.get('status') == 'success_with_warning':
                # v0.45.386（编排器 B2）：rc=1 但主流程确实跑完 ⇒ 解释器记 success_with_warning（此前是 failed，
                # 且 step4_dashboard 也记 failed，共两条 P1）。这是 rc=1 跑完的日子（09-24 / 09-25；09-25 是 ML 近常数，
                # 09-24 的 ML 守卫判 ok、退出码 1 的原因待验证）唯一的告警来源，
                # 不许因为标签更准了就消失；warning 取值 ml_model_constant / rc1_after_completion_unexplained 都报。
                self.alerts.append(Alert(
                    AlertLevel.HIGH,
                    f"⚠️ 【P1 高】扫描已跑完但退出码 1：{step_name}（{step_result.get('warning', '原因未记')}）",
                    {
                        "步骤": step_name,
                        "耗时": f"{step_result.get('duration_seconds', 'N/A')}秒",
                        "状态": "已跑完但退出码 1",
                        "原因": step_result.get('warning', '原因未记'),
                        "建议": "ml_model_constant ⇒ /usr/local/bin/python3 ml_model_guard.py --date <当日>；"
                                "其余 ⇒ 查编排器日志 Step 2 行",
                    },
                    ["step_warning", step_name]
                ))
            if step_result.get('interp_fallback'):
                # v0.45.386（编排器 B）：步骤解释器不可用、按退出码兜底记——摘要缺失，本身就是要人看的事（谁会红：这条）。
                # ⚠️ 生产上只有 Step 2/4 走得到这里：Step 6（本分析）跑在 Step 10–15 之前，读的 status.json 里还没有它们的片段；
                # 10–15 的兜底只留编排器日志 ERROR + 最终 status.json 的 interp_fallback，没有告警。
                self.alerts.append(Alert(
                    AlertLevel.MEDIUM,
                    f"【P2】步骤解释器不可用，{step_name} 按退出码兜底记",
                    {
                        "步骤": step_name,
                        "状态": step_result.get('status'),
                        "原因": str(step_result.get('interp_fallback'))[:300],
                    },
                    ["step_interp_fallback", step_name]
                ))

        # 3. 检测 P1: 性能异常——Step 2 逼近它自己的超时预算（v0.45.569；此前 5 秒常数基线比总耗时，恒真）
        self._check_step2_budget(status)

        # 4. 检测 P1: 数据异常 (无报告生成)
        report_file = self.report_dir / f"alpha-hive-daily-{datetime.now().strftime('%Y-%m-%d')}.md"
        if not report_file.exists():
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                "⚠️ 【P1 高】未生成日报",
                {
                    "预期文件": report_file.name,
                    "当前状态": "文件不存在"
                },
                ["data_quality"]
            ))

        # 5. 检测 P2: 低分报告
        try:
            json_report_file = self.report_dir / f"alpha-hive-daily-{datetime.now().strftime('%Y-%m-%d')}.json"
            if json_report_file.exists():
                with open(json_report_file, 'r', encoding='utf-8') as f:
                    report = json.load(f)

                opportunities = report.get('opportunities', [])
                if opportunities:
                    top_score = opportunities[0].get('opp_score', 0)
                    avg_score = sum(o.get('opp_score', 0) for o in opportunities) / len(opportunities)

                    if avg_score < 6.0:
                        self.alerts.append(Alert(
                            AlertLevel.MEDIUM,
                            "📊 【P2 中】机会评分偏低",
                            {
                                "最高分": f"{top_score:.1f}/10",
                                "平均分": f"{avg_score:.1f}/10",
                                "解释": "当前市场交易机会有限"
                            },
                            ["data_quality", "market"]
                        ))

                    if top_score < 5.0:
                        self.alerts.append(Alert(
                            AlertLevel.MEDIUM,
                            "📉 【P2 中】最高分过低",
                            {
                                "top_score": f"{top_score:.1f}/10",
                                "recommendation": "Consider expanding analysis scope or monitoring period"
                            },
                            ["data_quality"]
                        ))
        except (json.JSONDecodeError, OSError, KeyError, ValueError, TypeError) as e:
            # v0.45.47：debug → warning，并记入 checks_skipped。
            # 这个 except 覆盖了 KeyError/ValueError/TypeError —— 日报 JSON 结构
            # 稍有变化（opportunities 从 list 变 dict 等）就会整块跳过 P2 低分检查，
            # 而调用方只看到「零告警」。
            self.checks_skipped.append(f"低分/数据质量检查（报告解析失败：{type(e).__name__}）")
            _log.warning("日报 JSON 解析失败，**低分与数据质量检查未执行**：%s: %s",
                         type(e).__name__, e)

        # 6. 检测 P1: gh-pages 部署失败 / 生产代码没同步到 origin/main（v0.45.214；v0.45.402 起不再含 main 推送）
        self._check_deploy_and_code_sync(status)

        # 7. 检测 P2: 组合 Greeks 用到了不属于当天那一场的标的价 / 因此拒绝成交（v0.45.423）
        self._check_portfolio_greeks_prices(status)
        self._check_portfolio_tail(status)       # v0.45.649：压力最差格 > 告警线 / 尾部预算算不出来
        self._check_paper_portfolio_run(status)
        self._check_ledger_io_failures(status)
        self._check_strangle_shadow(status)
        self._check_sell_put(status)             # v0.45.720：接货型卖 put 账本整轮抛 / 链全取不到 / 结算延期 ≥ 3 天
        self._check_options_paper(status)        # v0.45.804：跨式账本触发平仓后仍在账上超期 ≥ 2 个交易日 / 整轮抛
        self._check_history_fill(status)
        self._check_stock_fetch_legacy(status)   # v0.45.639：P1 行情改走 cache.py 旧回落
        self._check_event_rows(status)           # v0.45.645：P2 日线公司行动空行不在首行（某个交易日的价格缺了）
        self._check_yf_daily_event_rows(status)  # v0.45.652：P2 其他日线读者（yf_daily 入口）最近一场缺了 / 中间的公司行动空行
        self._check_yf_download_integrity(status)  # v0.45.773：P2 yf.download 串数据被丢弃 / 等串行锁超时
        self._check_shared_quotes(status)        # v0.45.775：P2 全局标的（^GSPC / SOXX / 供应链同行）整轮没取到——全体标的都缺那一层
        self._check_price_nonfinite(status)     # v0.45.653：P2 行情三字段算出非有限数、已改缺失（真 K 线缺收盘 / 缺量）
        self._check_macro_snapshot_calls(status)  # v0.45.674：P2 一轮扫描的宏观快照没有恰好取一次（读者绕过快照自己取）
        self._check_cboe_content_encoding(status)  # v0.45.690：P2 CBOE 响应的 Content-Encoding 不认识（那几只期权链没取到）
        self._check_cboe_stall(status)           # 2026-12-07：P1 CBOE 逐票停更 ≥ 2 个交易日
        self._check_sell_strike_coverage(status)  # 2026-12-07：P2 卖权行权价账本不可得占比超线

        # 8. 检测 P1: 新闻通道降级（v0.45.444）
        self._check_news_sources(status)

        # 9. 检测 P2: 云端快照没刷新上 / 落后（v0.45.466）
        self._check_cloud_snapshots(status)

        # 10. 检测 P2: T+N 回填队列没在排空（v0.45.493）
        self._check_outcomes_backlog(status)

        # 11. 检测 P2: 本轮有票判不了财报日 / 观测字段接线断了（v0.45.500）
        self._check_earnings_dates(status)

        # 12. 检测 P2: H1 原始观测溯源不全（v0.45.568，buzz_v1 根治阶段 1）
        self._check_observation_archive(status)

        # 12b. 检测 P1: 数据源整体降级的故障日（v0.45.598）
        self._check_day_health(status)

        # 13. 检测 P1: 标的丢失 / 完整性判不了（v0.45.578）
        self._check_ticker_completeness(status)

        # 14. 兜底 P1: status=partial 却没有任何 P0 / P1 说明原因（v0.45.578）——必须排在所有检查之后
        self._check_partial_explained(status)

        return self.alerts

    def _check_ticker_completeness(self, status: Dict) -> None:
        """编排器标的完整性闸的结局（`steps_result.ticker_completeness`，v0.45.4 起写）→ 告警（v0.45.578）。

        此前本类不读它：丢了几只（incomplete）/ 判不了（unknown）时编排器置 partial、只打 ERROR 日志，alerts 里一条
        都没有——一直被恒真的性能 P1 碰巧遮住，v0.45.569 删掉那条后会报「system healthy」。
        判据是「不等于 complete 就报」，不是逐个列坏取值：编排器将来加的新取值默认会红。零产出写 failed 并置
        status=failed ⇒ 上面 P0 先返回，到不了这里。Step 2 跑了却没有这一项 ⇒ checks_skipped。
        """
        steps = status.get("steps_result")
        if not isinstance(steps, dict):
            return
        tc = steps.get("ticker_completeness")
        if tc is None:
            if "step2_hive_analysis" in steps:
                self.checks_skipped.append("标的完整性检查（steps_result 缺 ticker_completeness）")
            return
        state = tc.get("status") if isinstance(tc, dict) else None
        if state == "complete":
            return
        if state == "incomplete":
            title = f"⚠️ 【P1 高】标的丢失：产出 {tc.get('actual', '?')}/{tc.get('intended', '?')} 只"
        else:
            title = f"⚠️ 【P1 高】标的完整性无法判定（{state if state else tc!r}）"[:120]
        self.alerts.append(Alert(
            AlertLevel.HIGH,
            title,
            {"结局": tc if isinstance(tc, dict) else repr(tc),
             "影响": "缺的标的这一天没有预测 / 快照 / T+7 观测（永久缺口）",
             "建议": "编排器日志「标的丢失」行列出缺哪几只；查 alpha_hive.log 带调用栈的「并行分析失败」"},
            ["ticker_completeness", "data_quality"]
        ))

    def _check_partial_explained(self, status: Dict) -> None:
        """兜底：status=partial 但本轮分析没产出任何 P0 / P1 ⇒ P1（v0.45.578）。

        partial 只由编排器在某一步出问题时置（Step 2 rc≠0、标的丢失 / 判不了、Step 3 超时 / 失败 / 无产出、gh-pages
        失败……）。上面各条按步骤认得出的都会报；这条只接「编排器新加了一个置 partial 的分支、本类还不认识」——
        否则那一轮就是「整体 partial + alerts 为空 + 日志写 system healthy」。
        """
        if status.get("status") != "partial":
            return
        if any(a.level in (AlertLevel.CRITICAL, AlertLevel.HIGH) for a in self.alerts):
            return
        steps = status.get("steps_result")
        odd = {}
        if isinstance(steps, dict):
            # 没有 status 键的片段（如 step2_price_gate 的 attempts / refused）是附带信息，不列
            odd = {k: (v.get("status") if isinstance(v, dict) else repr(v)) for k, v in steps.items()
                   if not isinstance(v, dict) or ("status" in v and v.get("status") not in _STEP_OK_STATUSES)}
        self.alerts.append(Alert(
            AlertLevel.HIGH,
            "⚠️ 【P1 高】整体状态 partial，但没有任何具体告警说明原因",
            {"非正常结局的步骤": odd or "无（steps_result 里每一步都正常——编排器在别处置了 partial）",
             "影响": "本类不认识的那种 partial：先查编排器日志里的 ERROR / set_status partial 来自哪一步",
             "建议": "定位后在 alert_manager 给那一步补一条具体告警，本条兜底才不会再响"},
            ["partial_unexplained", "observability"]
        ))

    def _check_step2_budget(self, status: Dict) -> None:
        """Step 2 用掉了自己超时预算的多少（v0.45.569，`status.step2_budget`，写入者编排器 `write_status`）。

        v0.45.569 前这里比的是 `total_duration_seconds > perf_baseline_seconds × 1.5`，基线缺省 5.0 秒、没有调用方传过；
        09-22 起每个跑完的扫描日都出这条 P1（10-05…10-20 的 alerts-*.json 全有，「性能下降」20000–76000%）。
        现在的判据只有一个：Step 2 耗时 ÷ 它的超时预算 ≥ `STEP2_BUDGET_USED_P1`。全流程总耗时不再是判据——
        非 Step 2 部分 10-20 只有 27 秒。⚠️ v0.45.569 这里原写「其余各步有自己的超时与失败告警」，**不实**：当时只认
        failed，Step 3 超时 / 标的丢失置 partial 却零告警，此前全靠恒真的本条碰巧遮住；v0.45.578 补了 timeout、
        `_check_ticker_completeness` 与 partial 兜底 `_check_partial_explained`。

        - 预算字段可用 ⇒ 照判（不看 Step 2 成没成功：跑到一半崩掉时耗时同样说明问题；超时被杀且零产出那轮
          status=failed，上面 P0 先返回，没走到 P0 的超时余量≈0，在这里响）。
        - Step 2 记在 steps_result 里、预算字段却缺 / 不是有限数 / 预算 ≤0 ⇒ checks_skipped（没查成，不是没问题）。
        - Step 2 根本没跑（steps_result 里没有它）且无预算 ⇒ 无可判，不记。
        """
        b = status.get("step2_budget")
        timeout = b.get("timeout_seconds") if isinstance(b, dict) else None
        used = b.get("duration_seconds") if isinstance(b, dict) else None
        if not (_finite_number(timeout) and _finite_number(used) and timeout > 0 and used >= 0):
            steps = status.get("steps_result")
            if isinstance(steps, dict) and "step2_hive_analysis" in steps:
                self.checks_skipped.append(f"Step 2 预算余量检查（status.json 的 step2_budget 不可用：{b!r}）"[:240])
                _log.warning("step2_budget 不可用（%r）—— **性能（Step 2 预算余量）检查未执行**", b)
            return
        frac = used / timeout
        if frac < STEP2_BUDGET_USED_P1:
            return
        tickers = status.get("tickers")
        n = len(tickers) if isinstance(tickers, list) else "?"
        self.alerts.append(Alert(
            AlertLevel.HIGH,
            f"⚠️ 【P1 高】性能异常：Step 2 用掉超时预算的 {frac:.0%}（告警线 {STEP2_BUDGET_USED_P1:.0%}）",
            {
                "Step 2 耗时": f"{used:.0f}秒",
                "超时预算": f"{timeout:.0f}秒（{n} 只）",
                "余量": f"{timeout - used:.0f}秒",
                "全流程耗时": f"{status.get('total_duration_seconds', 'N/A')}秒",
                "后果": "Step 2 超时 = 全有或全无、无同日重试，整天永久丢失（09-21 / 09-23 先例）",
                "建议": "看 status.json 的 scan_timing.phases 哪段变长；查 counters.yfinance.rate_limited（429）与 "
                        "counters.cboe.stale（09-23 CBOE 陈旧级联、09-24 / 10-12 429 风暴）",
            },
            ["performance"]
        ))

    def _check_day_health(self, status: Dict) -> None:
        """日健康判定（v0.45.598，`scan_timing.extra.day_health`，写入者 `alpha_hive_daily_report.main`，判据 `day_health.classify`）。

        同一数据源族里 ≥2 个字段同时低于覆盖线 ⇒ 该源 `source_outage` ⇒ **每个源一条 P1**（不按字段出，避免一次故障四条告警）。
        起因 2026-10-14：代理探活失败 ⇒ 直连 ⇒ yfinance 从第一个请求起 429，`iv_rank` / `unusual_flow` / `analyst_targets` /
        `catalysts` 同日 0/30。Step 12 抓到了，但 Step 6（本类）在 Step 12 之前跑、读不到它，alerts 里一个字没提。
        单字段降级（`degraded`）不在这里报——那是 Step 12 的 warn，常态太多（`analyst_targets` 单独 0/30 出现过 8 天）。
        判定取值「不等于 ok / degraded 就报」：将来加的新取值默认会红，不会被静默放过。
        """
        if not self._swarm_scan_actually_ran(status):
            return
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        dh = (st.get("extra") or {}).get("day_health")
        if not isinstance(dh, dict) or not dh.get("available"):
            self.checks_skipped.append("日健康判定检查（scan_timing 无可用 day_health）")
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】日健康判定未统计——本轮有没有数据源整体降级未知",
                {"原因": (dh or {}).get("reason") if isinstance(dh, dict) else "scan_timing.extra 无 day_health",
                 "影响": "不是「检查了没故障」，是「没检查」；Step 12 的覆盖率报告仍可看逐字段情况"},
                ["day_health", "observability"]
            ))
            return
        verdict = dh.get("verdict")
        if verdict in ("ok", "degraded"):
            return
        if verdict != "source_outage":
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】日健康判定出现不认识的取值：{verdict!r}",
                {"影响": "无法判断本轮有没有数据源整体降级", "建议": "查 day_health.py 的判定名与本检查是否同步"},
                ["day_health", "observability"]
            ))
            return
        yf = (st.get("counters") or {}).get("yfinance")
        yf = yf if isinstance(yf, dict) else {}
        hints = {
            "yfinance": "先看编排器日志开头的代理探活（失败 ⇒ 直连 ⇒ yfinance 从第一个请求起 429，10-14 先例），"
                        "再看 counters.yfinance.rate_limited 与 Step 12 的限流诊断；单个字段的取数链见 CHANGELOG v0.45.421 / 429",
            "CBOE": "看 counters.cboe（陈旧 / 失败）：09-24 是 CBOE 源站整源停更，09-25 是本机 DNS 解析失败",
        }
        srcs = dh.get("outage_sources")
        if not isinstance(srcs, dict) or not srcs:
            # 判定说「有故障源」却没说是哪个：自相矛盾的记录，循环会零次迭代、什么都不报——默认要红
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】日健康判定为 source_outage，但没有给出故障源（outage_sources 缺失 / 为空）",
                {"影响": "无法说明是哪个数据源整体降级", "原始记录": json.dumps(dh, ensure_ascii=False)[:300],
                 "建议": "查 day_health.classify 的返回结构与 status.json 里 scan_timing.extra.day_health 是否被截断"},
                ["day_health", "observability"]
            ))
            return
        for fam, fields in sorted(srcs.items()):
            fields = fields if isinstance(fields, list) else []
            names = [f.get("field") for f in fields if isinstance(f, dict)]
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                f"⚠️ 【P1 高】{fam} 整源降级：{len(names)} 个字段同时低于覆盖线",
                {
                    "字段（有数/总数）": ", ".join(f"{f.get('field')} {f.get('have')}/{f.get('total')}"
                                              for f in fields if isinstance(f, dict)),
                    "判据": f"同一数据源族 ≥{dh.get('min_outage_fields')} 个字段同时降级（day_health v{dh.get('version')}）",
                    "影响": "这些字段当天是缺失/兜底值：Oracle / Chronos / Buzz 的分数不与正常日同口径"
                            "（异常流取数失败时 Oracle 仍按 5.0 中性混入，v0.45.421）；今天的横截面不要与正常日直接比较",
                    "yfinance 本轮计数": ({"calls": yf.get("calls"), "rate_limited": yf.get("rate_limited")}
                                      if fam == "yfinance" and yf else "（无）"),
                    "建议": hints.get(fam, "看 Step 12 的逐字段覆盖率与对应数据源的日志"),
                },
                ["day_health", "data_quality"]
            ))

    def _check_observation_archive(self, status: Dict) -> None:
        """BuzzBee 四个情绪通道的原始观测溯源是否完整（v0.45.568，`scan_timing.extra.observation_archive`，写入者
        `alpha_hive_daily_report.main`，统计 `observation_archive.summarize`）。

        buzz_v1 根治的阶段 2 要从档案重算通道、桥接期逐位核对且「一条观测都不缺」——缺了不报，桥接就会在某天无声地断：
        链接缺失（取数模块没给地址 / 缓存是旧代码写的）、payload 不在档（缓存由非扫描进程填的）、落盘失败、本进程没开档。
        """
        if not self._swarm_scan_actually_ran(status):
            return
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        oa = (st.get("extra") or {}).get("observation_archive")
        if not isinstance(oa, dict) or not oa.get("available"):
            self.checks_skipped.append("原始观测档案检查（scan_timing 无可用 observation_archive）")
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】原始观测档案未统计——本轮 Buzz 情绪通道的观测是否齐全未知",
                {"原因": (oa or {}).get("reason") if isinstance(oa, dict) else "scan_timing.extra 无 observation_archive",
                 "影响": "不是「检查了都齐」，是「没检查」"},
                ["observation_archive", "observability"]
            ))
            return
        if oa.get("ok"):
            return
        missing = {k: v for k, v in (oa.get("missing_refs") or {}).items() if v}
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            "📊 【P2 中】原始观测档案不全——这一天不能计入 buzz_v1 桥接核对",
            {"已开档": oa.get("enabled"),
             "缺链接（通道: 只数）": missing or "无",
             "payload 不在档": oa.get("missing_payloads"),
             "无溯源块的票": oa.get("n_without_block"),
             "落盘失败": oa.get("failures"),
             "示例": "; ".join((oa.get("examples") or []) + (oa.get("failure_samples") or []))[:300],
             "建议": "缓存由旧代码 / 非扫描进程填的只影响上线头一天；连续出现查 observation_archive 的 failure_samples 与 ledger_io 失败"},
            ["observation_archive", "data_quality"]
        ))

    def _check_outcomes_backlog(self, status: Dict) -> None:
        """T+N 实际价格回填队列（v0.45.493，`scan_timing.extra.outcomes_backlog`，写入者 `alpha_hive_daily_report.main`）。

        0.45.493 之前回填每轮按文件名只取 50 份，字母序靠后的 7 只标的 09 月起一份都没回填过，日志每轮却是
        `updated=50 errors=0`——「每轮都成功」不等于「队列在排空」。判据是最老一格的逾期天数：排空时停在 0~2，
        饿死 / 出网长期失败时只增不减。超过 `max_overdue_days` ⇒ P2（不影响当天评分；影响 self_analyst 月度自诊断、
        risk_engine 历史 VaR 等读 actual_prices 的诊断）。
        """
        if not self._swarm_scan_actually_ran(status):
            return
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        ob = (st.get("extra") or {}).get("outcomes_backlog")
        if not isinstance(ob, dict) or not ob.get("available"):
            self.checks_skipped.append("回填队列检查（scan_timing 无可用 outcomes_backlog）")
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】T+N 回填队列未观测——实际价格有没有在补上未知",
                {"原因": (ob or {}).get("reason") if isinstance(ob, dict) else "scan_timing.extra 无 outcomes_backlog",
                 "影响": "不是「检查了没积压」，是「没检查」"},
                ["outcomes_backlog", "observability"]
            ))
            return
        late, limit = ob.get("oldest_overdue_days"), ob.get("max_overdue_days")
        if not isinstance(late, int) or not isinstance(limit, int):
            self.checks_skipped.append("回填队列逾期检查（outcomes_backlog 缺 oldest_overdue_days / max_overdue_days）")
            return
        if late > limit:
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】T+N 回填积压：最老一格已逾期 {late} 天（允许 {limit}）——队列没在排空",
                {"最老一格": ob.get("oldest_item"),
                 "待回填": f"{ob.get('pending_files')} 份 / {ob.get('pending_offsets')} 格",
                 "影响": "report_snapshots 的 actual_prices 缺口持续：self_analyst 月度自诊断（要求 t7 非空）、"
                         "risk_engine 历史 VaR 等会系统性漏掉这些样本",
                 "建议": "看 alpha_hive.log 里「OutcomesFetcher 完成」的 network / deferred / unresolved：deferred 一直有 ⇒ "
                         "出网配额不够或连续限流；unresolved 一直有 ⇒ 本地快照与 yfinance 都取不到价（标的停牌 / 代码写法）"},
                ["outcomes_backlog", "data_quality"]
            ))

    def _check_earnings_dates(self, status: Dict) -> None:
        """本轮财报日能不能判（v0.45.500，`scan_timing.extra.earnings_dates`，写入者 `alpha_hive_daily_report.main`，
        统计 `earnings_calendar.summarize`）。

        判不了的票：卖权行权价账本记 `unknown`（整单位排出检验）、跨式不出信号。此前唯一的痕迹是一条 warning，
        而那条 yfinance 兜底在需要它的日子（09-24 / 09-25 / 10-12）一次都没被调到——没有任何东西会红。
        `legacy_source` > 0 ⇒ ChronosBee 没写观测字段（接线断了），读者退回旧格式催化剂、当天财报又会被丢。
        回放 09-15 ~ 10-12：正常日 unresolved = 0，只在 09-24 / 09-25（30 只）与 09-30（MU 财报当天，旧格式）非零。
        """
        if not self._swarm_scan_actually_ran(status):
            return
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        ed = (st.get("extra") or {}).get("earnings_dates")
        if not isinstance(ed, dict) or not ed.get("available"):
            self.checks_skipped.append("财报日观测检查（scan_timing 无可用 earnings_dates）")
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】财报日观测未统计——本轮各票财报日能不能判未知",
                {"原因": (ed or {}).get("reason") if isinstance(ed, dict) else "scan_timing.extra 无 earnings_dates",
                 "影响": "不是「检查了都能判」，是「没检查」"},
                ["earnings_dates", "observability"]
            ))
            return
        n_bad, limit = ed.get("unresolved"), ed.get("max_unresolved")
        legacy = ed.get("legacy_source")
        if not isinstance(n_bad, int) or not isinstance(limit, int):
            self.checks_skipped.append("财报日观测检查（earnings_dates 缺 unresolved / max_unresolved）")
            return
        if n_bad > limit:
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】{n_bad}/{ed.get('n')} 只票本轮判不了财报日（允许 {limit}）",
                {"标的": ", ".join(ed.get("unresolved_tickers") or [])[:300],
                 "影响": "卖权行权价账本这些票记 unknown（整单位不进检验）；跨式纸面腿不出信号",
                 "建议": "看 alpha_hive.log 里 ChronosBeeHorizon 的 calendar unavailable：多为 yfinance 限流 / 断网，"
                         "全体判不了时期权取数通常也挂了；个别票则查它的 yfinance calendar 是否没有 Earnings Date"},
                ["earnings_dates", "data_quality"]
            ))
        if isinstance(legacy, int) and legacy > 0:
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】{legacy} 只票的财报日读的是旧格式催化剂——ChronosBee 没写 earnings_calendar 观测",
                {"影响": "旧格式按 datetime.now() 过滤过，财报当天会被丢成「判不了」",
                 "建议": "查 swarm_agents/chronos_bee.py 的 details[earnings_calendar] 是否还在写"},
                ["earnings_dates", "observability"]
            ))

    @staticmethod
    def _swarm_scan_actually_ran(status: Dict) -> bool:
        """区分「早退不部署，`scan_timing` 本来就不该有」与「扫描真跑完了，它却丢了」（v0.45.255）。

        只看 `step2_hive_analysis` 是否成功——它是 `scan_timing.write()` 所在的那条扫描路径
        唯一的先决条件：空扫描护栏 / `--no-swarm` 早退等路径到不了这一步，`scan_timing` 缺失
        对它们是设计内的正常状态，不该被下面新加的 P1 误伤。

        v0.45.386 起 `success_with_warning`（Step 2 退出 1 但主流程跑完）也算：该判定要求本轮
        `scan_timing.json` 带 gh_pages（`orchestrator_steps._step2_rc1_evidence`）——正是 write_status
        并入的那份，故放宽只会增加真阳性。
        """
        step2 = (status.get("steps_result") or {}).get("step2_hive_analysis") or {}
        if not isinstance(step2, dict):
            return False
        return step2.get("status") in ("success", "success_with_warning")

    def _check_deploy_and_code_sync(self, status: Dict) -> None:
        """读 `status.scan_timing` 里两个**真有写入者**的字段。

        v0.45.214 前这里读 `status['deploy_status']` —— 全仓零写入者，规则结构上不可能触发；
        2026-09-01~11 生产 `git push origin main` 六次 non-fast-forward 被拒，零告警。
          - `scan_timing.extra.gh_pages`（v0.45.351）：`alpha_hive_daily_report.main` 写，网站部署结局
            （v0.45.402 起日报不再提交 / 推送 main，原 `git_push` / `git_commit` 两个字段与对应告警已随链退役）
          - `scan_timing.production_sync`：编排器 Step 1 前跑 `production_sync.py` 写
        ⚠️ `scan_timing` 进 status.json 靠编排器 `write_status()` 的 jq 合并，而那一步 09-14~09-25
        每个扫描日都没生效（见 v0.45.351 CHANGELOG：疑为 TCC 拦 /usr/bin/jq 读 ~/Desktop，
        阶段 5 已把文件搬出 Desktop，待验证）。所以 gh-pages 另有一条不经 scan_timing 的路：
        编排器 Step 5 读部署日志（`report_deployer.gh_pages_step_status`）→ `steps_result`。

        v0.45.255：`scan_timing` 整段缺失以前**一律**当「早退未部署，本来就没写」处理——静默
        `checks_skipped` + 一行 WARNING。2026-09-14 14:48 实测反例：蜂群扫描真跑完了（`step2` 成功、
        日报已提交推送、耗时 2889s），`logs/scan_timing.json` 本身数据完整，唯独编排器 `write_status()`
        把它并进 `status.json` 那一步没生效——根因排查了 TCC 权限 / 脚本改动 / 写入时序 / 线程卡死强退
        四个假设，**逐一用 09-10/09-11 两天的日志证伪**（同样的条件那两天都有，合并却都成功），
        真正触发条件仍不明。**不追那个可能永远抓不住的瞬时原因，把这一类失败本身变成可观测的**：
        真扫描跑完了、`scan_timing` 却整段没进 `status.json`，本身就是「不知道自己不知道」——
        比任何一条已知的推送/提交失败都更危险，因为它连「有没有出事」都看不出来。
        判别用 `steps_result.step2_hive_analysis.status` ∈ {"success", "success_with_warning"}（后者 v0.45.386 起，
        见 `_swarm_scan_actually_ran`）——它是 `scan_timing.write()`
        所在的那条扫描路径唯一的先决条件，早退路径（空扫描护栏等）到不了这一步，不会被误伤。
        """
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            self.checks_skipped.append("gh-pages 部署 / 生产代码同步检查（status.json 缺 scan_timing）")
            _log.warning("status.json 无 scan_timing —— **推送与代码同步检查未执行**")
            if self._swarm_scan_actually_ran(status):
                self.alerts.append(Alert(
                    AlertLevel.HIGH,
                    "⚠️ 【P1 高】扫描已完成，但 status.json 缺整段 scan_timing——网站部署 / 生产同步全部失去可观测性",
                    {
                        "现象": "本轮 step2 蜂群分析已成功，scan_timing 却整段没进 status.json",
                        "影响": "本轮 production_sync / gh_pages 部署是否成功完全未知，"
                                "不是「检查了没问题」，是「没检查」",
                        "建议": "查 logs/scan_timing.json 是否存在且日期匹配当天；"
                                "核对编排器日志 write_status() 附近有无异常（2026-09-14 一例未查明根因）",
                    },
                    ["deployment", "observability"]
                ))
            return

        # v0.45.351：gh-pages（= 网站）部署结局。此前 status.json 里根本没有这一项——
        # 2026-09-25 推送失败被重试捷径判成「成功」，网站停在 09-24 两天，零告警。
        ghp = (st.get("extra") or {}).get("gh_pages")
        if ghp is None:
            self.checks_skipped.append("gh-pages 部署检查（scan_timing 无 gh_pages 记录）")
        elif ghp.get("success") is not True:
            probe = ghp.get("transport_probe") or {}
            details = {
                "原因": ghp.get("error") or ghp.get("reason") or ghp.get("skipped") or "（无输出）",
                "尝试次数": ghp.get("attempts"),
                "父提交已校验": ghp.get("parent_verified"),
                "建议": "网络恢复后下一轮扫描会重新 fetch 远端头再提交；急需时人工补推。"
                        "判网站是否最新只认远端（线上 dashboard-data.json 的 _date），不认部署日志",
            }
            if probe:
                details["传输探测"] = f"{probe.get('verdict')}：{probe.get('meaning')}"
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                "⚠️ 【P1 高】gh-pages 部署失败（网站停在上一次成功部署）",
                details,
                ["deployment", "gh_pages"]
            ))

        sync = st.get("production_sync")
        if sync is None:
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】扫描前生产代码同步未执行",
                {
                    "含义": "不知道本轮跑的代码是不是 origin/main（编排器没调 production_sync.py，"
                            "或结果日期对不上）",
                    "代码版本": (st.get("code_version") or {}).get("sha"),
                },
                ["code_sync"]
            ))
        elif sync.get("outcome") not in OK_OUTCOMES:
            outcome = sync.get("outcome")
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                f"⚠️ 【P1 高】生产代码 ≠ origin/main（{outcome}）",
                {
                    # v0.45.223：按结局说清「跑的是什么」——local_ahead 不是「旧代码」，是 main 上没有的提交
                    "含义": _SYNC_MEANING.get(outcome, "本轮沿用同步前的代码（可能是旧代码）"),
                    "详情": sync.get("detail"),
                    "落后/领先": f"{sync.get('behind')} / {sync.get('ahead')}",
                    "影响": "世代边界按日期划分，默认代码落地当天就在跑；本轮样本可能被记进错误世代",
                },
                ["code_sync"]
            ))

        # 阶段 8（v0.45.431）：编排器声明本轮跑在生产独立克隆里（ALPHA_HIVE_PRODUCTION_CLONE=1）时，
        # production_sync 写 `clone_guard`。没有这个键 = 编排器没声明（切换前 / 回退后），不是「检查过没问题」，
        # 但也不是故障，不报。有键而 ok 不是 True ⇒ 守卫缺 / 被改道 / 克隆里有人改了代码 / origin 不对。
        guard = (sync or {}).get("clone_guard")
        # v0.45.432：「没声明」与「声明了但没核」要分开。本轮代码就是从生产克隆跑的（code_version.repo_dir），
        # 却没有 clone_guard ⇒ 编排器丢了声明，或克隆里的 production_sync 太旧不认它——守卫从未被核对。
        # sync 整个缺失时上面已报 P2，这里不重复。
        if sync is not None and guard is None and _ran_from_production_clone(st):
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                "⚠️ 【P1 高】扫描从生产克隆跑，但本轮没有核对克隆守卫（clone_guard 缺失）",
                {
                    "代码目录": (st.get("code_version") or {}).get("repo_dir"),
                    "含义": "编排器没给 production_sync 设 ALPHA_HIVE_PRODUCTION_CLONE=1，或克隆里的 production_sync "
                            "早于 v0.45.431、不认这个声明——钩子没有被补齐，克隆是否被改过本轮没人看",
                    "建议": "核对部署副本里 production_sync 那一行；/usr/local/bin/python3 production_clone.py check",
                },
                ["code_sync"]
            ))
        if guard is not None and guard.get("ok") is not True:
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                "⚠️ 【P1 高】生产克隆不合格（守卫缺失 / 被绕过，或克隆里有未提交改动）",
                {
                    "问题": "；".join(guard.get("problems") or []) or "（无问题清单——核对本身失败）",
                    "钩子": guard.get("hooks"),
                    "本轮补装": guard.get("actions"),
                    "影响": "生产代码可能被直接提交 / 手改而不经 origin/main（本轮扫描照常跑）",
                    "建议": "/usr/local/bin/python3 production_clone.py check --repo <生产克隆> 看详情；"
                            "工作区改动先搬进开发 worktree 再在克隆里 git restore；"
                            "foreign 钩子确认来源后删掉，下一轮自动补装",
                },
                ["code_sync"]
            ))


    def _check_portfolio_greeks_prices(self, status: Dict) -> None:
        """组合 Greeks 的标的价场次核对（v0.45.423；`portfolio_greeks.price_check_stats` 经 scan_timing 进来）。

        v0.45.103~422 同日跑恒拿前一交易日的收盘算 $Delta、SPY 按昨收「收盘成交」，零告警——那个失败被
        「5 个日历日内最后一根」的容差改写成了正常值。现在陈旧价不进计算（当日不对冲），这里让它有人看见：
        有行判陈旧 / SPY 价不是当天那一场 / 有合约报价属于别的场次 / 因 SPY 不是官方收盘而拒绝成交 ⇒ P2。
        v0.45.435：都不是、但对冲决定做不出来（`hedge_undecided`：两源取不到价 / 缺报价 / 缺 β / 缺 NAV）⇒ 另一条 P2
        （「数据不全」）；陈旧那条也把这些缺口挂进「另缺」。旧版扫描的计数没有这个键 ⇒ 不报（不猜）。
        `scan_timing` 整段缺失已由 `_check_deploy_and_code_sync` 报过，这里不重复；
        `counters.portfolio_greeks` 不是对象 ＝ 本轮没跑到组合 Greeks（钩子异常 / 早退 / 旧版扫描）⇒ checks_skipped。
        """
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        pg = (st.get("counters") or {}).get("portfolio_greeks")
        if not isinstance(pg, dict):
            self.checks_skipped.append("组合 Greeks 标的价场次检查（scan_timing 无 portfolio_greeks 计数）")
            return
        if pg.get("error"):
            # v0.45.442：`run_for_date` 抛了（日报当非致命吞掉）——此前这里是 None ⇒ 只进 checks_skipped，覆盖层整轮没跑不红
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】组合 Greeks：{pg.get('as_of')} 这一轮异常中断，对冲决定 / 成交 / 净值快照可能都没落盘",
                {
                    "异常": str(pg["error"]),
                    "影响": "覆盖层这一天没有（完整的）决定；连续几天都这样 = 对冲整段停摆",
                    "建议": "看 alpha_hive.log 里「组合 Greeks 更新失败」那一行与 hedge_state/ 当日文件是否齐全",
                },
                ["portfolio_greeks", "data_quality"]
            ))
            return
        fb = pg.get("nav_fallback")
        if isinstance(fb, dict) and fb.get("from_audit"):
            # v0.45.704：纸面组合账本读不了，NAV 分母里的股票账用审计旧值顶上——跨式对冲照常（用户定），但账本坏了要有人去修。
            # 顶不上（审计里也没有）的那种 NAV 缺失会让对冲做不出来，由下面「数据不全」那条报，这里不重复。
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】组合 Greeks：{pg.get('as_of')} 纸面组合净值读不了，NAV 分母暂用 {fb.get('origin_date')} 的旧值，"
                f"跨式的 SPY 对冲照常",
                {
                    "原因": str(fb.get("reason")),
                    "顶上的值来自": f"{fb.get('from_audit')} 的审计（值读于 {fb.get('origin_date')}）",
                    "影响": "带宽 / 尾部告警线按旧分母折算；纸面组合本身那天可能也没跑或没记账",
                    "建议": "看纸面组合状态目录的 equity_curve.jsonl / positions.jsonl（LedgerCorrupt ⇒ 从备份恢复，"
                            "别删了当新账本——meta.json 里存着现金）",
                },
                ["portfolio_greeks", "data_quality"]
            ))
        dhc = pg.get("delta_hedge")
        if isinstance(dhc, dict) and dhc.get("mode") == "paper" and (dhc.get("n_undecided") or dhc.get("n_blocked")):
            # v0.45.526：逐票 Delta 对冲（纸面成交）：只影响缺数据的那几只，别的照常对冲——但停摆不能无人知道。
            # shadow 下不报（只算不成交，未决只进日志与审计）。独立于下面 SPY 带的告警，两边互不吞。
            und = "；".join(f"{u.get('ticker')}（{u.get('reason')}）" for u in dhc.get("undecided") or []) or "—"
            blk = "；".join(str(v) for v in (dhc.get("blocked") or {}).values()) or "—"
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】逐票 Delta 对冲：{dhc.get('n_undecided', 0)} 只决定做不出来、"
                f"{dhc.get('n_blocked', 0)} 只拒绝成交，这几只今天不对冲",
                {
                    "未决": und,
                    "拒绝成交": blk,
                    "影响": "只影响这几只标的的跨式腿 Delta 没被对冲；别的标的照常。连续几天都这样 = 这几只的 Delta 一直裸着",
                    "建议": "看 hedge_state/greeks_<日期>.json 的 delta_hedge 一节（reason 码：nav_unavailable / "
                            "option_delta_unknown / price_missing / price_stale / held_shares_unknown）",
                },
                ["portfolio_greeks", "data_quality"]
            ))
        spy = pg.get("spy") or {}
        n_stale = int(pg.get("n_stale") or 0)
        n_quote_stale = int(pg.get("n_quote_stale") or 0)
        blocked = pg.get("execution_blocked")
        undecided = pg.get("hedge_undecided")         # v0.45.435：不是陈旧、是缺 ⇒ 对冲决定做不出来
        gaps = "；".join(str(g) for g in pg.get("gaps") or []) or "—"
        if not (n_stale or n_quote_stale or spy.get("stale") or blocked):
            if undecided:
                # 2026-09-15~25 连续 7 天 unknown（BRK-B β 取不到、SPY 价与期权报价取不到），只陈旧会红 ⇒ 零告警
                self.alerts.append(Alert(
                    AlertLevel.MEDIUM,
                    f"📊 【P2 中】组合 Greeks：数据不全，{pg.get('expected_session') or pg.get('as_of')} "
                    f"的对冲决定做不出来（{gaps}），当日不对冲",
                    {
                        "缺口": gaps,
                        "决定": undecided,
                        "SPY": f"{spy.get('price')} @ {spy.get('session')}（{spy.get('source')}）",
                        "影响": "覆盖层今天不动；连续几天都这样 = 对冲整段停摆",
                        "建议": "看 hedge_state/greeks_<日期>.json 的 price_check 与 rows；取不到价 = CBOE 与 "
                                "Twelve Data 都没给，缺 β = 日线不够 60 个共同收益（常见于代码映射 / 新票）",
                    },
                    ["portfolio_greeks", "data_quality"]
                ))
            return
        names = "，".join(dict.fromkeys(f"{x.get('ticker')} {x.get('seen_price')}@{x.get('session')}"
                                        for x in pg.get("stale") or []))
        spy_px = spy.get("seen_price") if spy.get("stale") else spy.get("price")
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】组合 Greeks：标的价不属于 {pg.get('expected_session') or pg.get('as_of')} 这一场"
            f"（陈旧 {n_stale} 行" + ("，SPY 也是" if spy.get("stale") else "")
            + ("，且拒绝成交" if blocked else "") + "），当日不对冲",
            {
                "陈旧行": names or "—",
                "SPY": f"{spy_px} @ {spy.get('session')}（{spy.get('source')}）",
                "报价错场": n_quote_stale,
                "拒绝成交": blocked or "—",
                "另缺": gaps,
                "影响": "这些行不进 $Delta / 净值 / 成交，β·Δ 判 unknown，当日不对冲",
                "建议": "看 hedge_state/greeks_<日期>.json 的 price_check；CBOE 盘中陈旧文件 / 整源停更 / "
                        "过了次日开盘才补跑时会出现",
            },
            ["portfolio_greeks", "data_quality"]
        ))

    def _check_portfolio_tail(self, status: Dict) -> None:
        """组合尾部预算（v0.45.649，`tail_budget` → `portfolio_greeks.compute_day` → `price_check.tail` → scan_timing）。

        为什么要有：2026-10-23 组合压力最差格约 −23% NAV（现货 −10%、IV +20 点），几乎全来自 6 笔卖跨式；而 Gamma / Vega 告警
        按「1% 移动」标度（gamma 线 0.5% NAV / 1%），损失随移动幅度平方放大——10% 移动要损失约 50% NAV 才响，当天两条都静音。
        这里直接看压力格：最差格损失 > 告警线（`tail_budget.CONFIG["alert_pct"]`，主观常数）⇒ P2。**只观测、不改任何交易行为。**
        ⚠️ 当前真实组合就在线之上，所以它会**每个扫描日都响**，直到跨式仓位或告警线变化——这是设计内的（要的就是别再静音）。
        另一条：尾部预算**算不出来**（`exception:<类>`）⇒ P2，不把「没算出来」当成「没有尾部」。NAV 缺 / 压力表空是数据不全，
        已由 `_check_portfolio_greeks_prices` 的「数据不全」覆盖，这里不重复。旧版扫描的计数没有 `tail` 键 ⇒ 不报（不猜）。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        pg = (st.get("counters") or {}).get("portfolio_greeks")
        if not isinstance(pg, dict) or pg.get("error"):
            return                      # 整轮没跑到 / 异常中断：`_check_portfolio_greeks_prices` 已报
        tail = pg.get("tail")
        if not isinstance(tail, dict):
            return
        if not tail.get("available"):
            if str(tail.get("reason") or "").startswith("exception"):
                self.alerts.append(Alert(
                    AlertLevel.MEDIUM,
                    f"📊 【P2 中】组合尾部预算：{pg.get('as_of')} 算不出来（{tail.get('reason')}），压力最差格告警与影子闸这一天没有记录",
                    {"原因": str(tail.get("reason")),
                     "影响": "尾部告警这一天是盲的；连续几天都这样 = 尾部观测整段停摆",
                     "建议": "看 alpha_hive.log 里「尾部预算算不出来」那一行的异常；审计文件 hedge_state/greeks_<日期>.json 的 tail 一节"},
                    ["portfolio_greeks", "tail_budget"]))
            return
        if not tail.get("breach"):
            return
        w = tail.get("worst") or {}
        top = "；".join(f"{t.get('ticker')} {t.get('at_worst_pct'):+.1f}%（{t.get('sector')}）" for t in tail.get("top") or []) or "—"
        sec = "；".join(f"{t.get('sector')} {t.get('at_worst_pct'):+.1f}%" for t in tail.get("top_sectors") or []) or "—"
        skip = tail.get("gate_n_would_skip") or {}
        gate = (f"今天新开 {tail.get('gate_n_entries', 0)} 笔，按 " + " / ".join(f"{k}%" for k in skip)
                + " 预算会跳过 " + " / ".join(str(v) for v in skip.values()) + " 笔（影子记录，没有真跳过）") if skip else "—"
        over, cap = tail.get("over_cap") or [], tail.get("slot_cap_pct")
        slot = (f"{len(over)} 笔超过单仓上限 {cap}% NAV / 笔（= 告警线 ÷ 名额数）："
                + "；".join(f"{o.get('ticker')} {o.get('loss_pct')}%（{o.get('multiple')}×）" for o in over)) if (over and cap) else "—"
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】组合尾部：压力最差格（现货 {w.get('spot_pct', 0):+g}%、IV {w.get('iv_pts', 0):+g} 点）损失 "
            f"{tail.get('loss_pct_nav')}% NAV，超过告警线 {tail.get('alert_pct'):g}%",
            {
                "最差格": f"{w.get('pnl')} 美元（{w.get('pct_nav')}% NAV）",
                "主要来源": top,
                "板块": sec,
                "单仓上限": slot,
                "影子闸": gate,
                "压力表": "有行被剔除，实际损失可能更大" if tail.get("partial") else "完整",
                "影响": "只观测：不改任何交易行为。这是净空 Gamma / Vega 的跨式账的尾部，SPY 股票对冲管不到它",
                "建议": "看 Alpha Bot「对冲」页的尾部贡献表；要不要拦截新开仓是另一个决定（先看影子闸攒的记录）",
            },
            ["portfolio_greeks", "tail_budget"]))

    def _check_news_sources(self, status: Dict) -> None:
        """新闻通道的实际来源（v0.45.444，`scan_timing.extra.news_sources`，写入者 `alpha_hive_daily_report.main`）。

        降级到 Yahoo 不报错、Buzz 的 data_quality.news 两种源都写 `keyword`，所以原来没人会红；
        但 Yahoo 关键词打标与主源（v0.45.445 起 Massive，此前 AV）的逐文章模型标签是两个分类器——2026-10-06 全 30 只
        降级到 Yahoo，同票 news_signal 比各自 AV 日均值平均低 21 分（21/25 更低），Buzz 偏空、Scout consensus_strength 28/30 为 0；
        10-08 同一时刻校准：Yahoo 比 Massive 同票低 28.8 分（25/28）。

        只在扫描真跑完时判（同 `_check_deploy_and_code_sync`）；`scan_timing` 整段缺失那条 P1 已在上一步报过。
        """
        if not self._swarm_scan_actually_ran(status):
            return
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        ns = (st.get("extra") or {}).get("news_sources")
        if not isinstance(ns, dict) or not ns.get("available"):
            reason = (ns or {}).get("reason") if isinstance(ns, dict) else None
            self.checks_skipped.append("新闻通道来源检查（scan_timing 无可用 news_sources）")
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】新闻通道来源统计缺失——本轮新闻是否降级到 Yahoo 未知",
                {
                    "原因": reason or ("scan_timing.extra 无 news_sources" if ns is None
                                     else "news_sources 无已知来源的标的"),
                    "影响": "不是「检查了没降级」，是「没检查」",
                },
                ["data_quality", "news", "observability"]
            ))
            return
        n_known = ns.get("n_known") or 0
        share = ns.get("non_primary_share")
        if share is None or n_known < NEWS_MIN_KNOWN:
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】新闻通道来源无法判定（已知来源仅 {n_known} 只）",
                {"来源分布": ns.get("by_source"), "未知": ns.get("n_unknown")},
                ["data_quality", "news"]
            ))
            return
        if share > NEWS_NON_PRIMARY_P1_SHARE:
            by_source = ns.get("by_source") or {}
            primary = ns.get("primary_source") or "?"
            n_non = n_known - by_source.get(primary, 0)
            msgs = ns.get("refusal_messages") or []
            self.alerts.append(Alert(
                AlertLevel.HIGH,
                f"⚠️ 【P1 高】新闻通道降级：{n_non}/{n_known} 只没走主源 {primary}（阈值 {NEWS_NON_PRIMARY_P1_SHARE:.0%}）",
                {
                    "来源分布": by_source,
                    "主源结局": ns.get("primary_status"),
                    "主源拒绝原文": [f"{m.get('count')}× {m.get('text')}" for m in msgs[:2]] or "（无）",
                    "影响": "降级的标的 news_signal 改用 Yahoo 关键词打标，同票系统性偏低约 20–29 分（10-06 / 10-08 实测）——"
                            "不是缺数据，是换了分类器；今天的 Buzz / 情绪类分数不要与主源日直接比较",
                    "建议": "看主源结局与拒绝原文：limiter_timeout ⇒ 本进程排队太久（同进程别的调用方在抢名额）；"
                            "server_refused ⇒ 看原文（Massive 免费档 5 次/分钟，AV 是每日 25 次 + 每分钟 5 次）；"
                            "network_error ⇒ 出站网络 / 代理",
                },
                ["data_quality", "news"]
            ))

    def _check_cloud_snapshots(self, status: Dict) -> None:
        """云端快照新鲜度（v0.45.466，`scan_timing.extra.cloud_snapshots`，写入者 `alpha_hive_daily_report.main`）。

        补跑过去某天时期权 / IV / 官方收盘取自 `origin/cloud-snapshots`。阶段 8 后生产克隆里没人刷新它，
        routine 自己也三次静默停过——两种情况此前都要等到补跑那天才显形，且那时补跑已降级成用当天数据。
        每天看一眼：刷新失败、或落后超过 `max_lag` 个交易日 ⇒ P2（不影响当天扫描，只影响补跑可信度）。
        """
        if not self._swarm_scan_actually_ran(status):
            return
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        cs = (st.get("extra") or {}).get("cloud_snapshots")
        if not isinstance(cs, dict) or not cs.get("available"):
            self.checks_skipped.append("云端快照新鲜度检查（scan_timing 无可用 cloud_snapshots）")
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                "📊 【P2 中】云端快照新鲜度未观测——补跑时能不能用上快照未知",
                {"原因": (cs or {}).get("reason") if isinstance(cs, dict) else "scan_timing.extra 无 cloud_snapshots",
                 "影响": "不是「检查了没落后」，是「没检查」"},
                ["cloud_snapshots", "observability"]
            ))
            return
        newest, lag, max_lag = cs.get("newest_date"), cs.get("lag"), cs.get("max_lag")
        if not cs.get("refresh_ok"):
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】cloud-snapshots 刷新失败——本地最新只到 {newest}",
                {"错误": cs.get("refresh_error"),
                 "影响": "此后补跑读到的是本地旧 ref：缺的日子会被当成「没快照」、期权 / IV 改用当天数据",
                 "建议": "在生产克隆里 git fetch origin cloud-snapshots 看报错（网络 / 凭据 / iCloud 重名 ref）"},
                ["cloud_snapshots", "data_quality"]
            ))
            return                          # 本地 ref 没刷新上，落后量量的是本地，不另报
        if not isinstance(lag, int) or not isinstance(max_lag, int):
            self.checks_skipped.append("云端快照落后量检查（cloud_snapshots 缺 lag / max_lag）")
            return
        if lag > max_lag:
            missing = cs.get("missing_sessions") or []
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】云端快照落后 {lag} 个交易日（最新 {newest}，允许 {max_lag}）——routine 可能停了",
                {"缺的交易日": ", ".join(missing[:10]) + (" …" if len(missing) > 10 else ""),
                 "影响": "这些日子若要补跑，期权 / IV / 官方收盘拿不到快照，只能用当天数据",
                 "建议": "看 claude.ai routine `alpha-hive-cloud-snapshot` 的最近运行与回复里的代码版本"},
                ["cloud_snapshots", "data_quality"]
            ))

    def _check_paper_portfolio_run(self, status: Dict) -> None:
        """纸面组合这一轮跑没跑完（v0.45.448；`paper_portfolio.run_stats` 经 scan_timing 进来）。

        日报把 `paper_portfolio.run_for_date` 的任何异常当「非致命」吞成一行 WARNING——账本读到坏行
        （`ledger_io.LedgerCorrupt`）、写锁超时、写入被拒（NaN / 非对象）都在这条路上，此前**整轮没跑也不红**。
        error ⇒ P2；计数缺失（钩子没跑到 / 旧版扫描）⇒ checks_skipped，不当「查过了没事」。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        pp = (st.get("counters") or {}).get("paper_portfolio")
        if not isinstance(pp, dict):
            self.checks_skipped.append("纸面组合运行结局检查（scan_timing 无 paper_portfolio 计数）")
            return
        if pp.get("skipped") and not pp.get("error"):
            # v0.45.535：持仓日线全断 ⇒ 整天跳过（不开仓、不写净值）。设计内的跳过，但这一天组合没有记录——要看得见
            details = {
                "跳过原因": str(pp["skipped"]),
                "取不到的持仓": "、".join(pp.get("ohlc_unavailable") or []) or "（未记）",
                "影响": "这一天没有净值行与新仓；下次运行会从入场日起补查出场（出场日照实际触发日记）",
                "建议": "看 alpha_hive.log 里「_fetch_ohlc … 失败」与代理 / yfinance 限流；连续多天跳过要查出站",
            }
            # v0.45.858：编排器 Step 6a 补跑过（补上了计数会被改掉、走不到这里）仍没补上 ⇒ 写明补了几次，别让人以为没试过
            retry = (status.get("steps_result") or {}).get("step6a_paper_portfolio_retry")
            if isinstance(retry, dict) and retry.get("status") == "unrecovered":
                details["已补跑"] = f"{retry.get('tries', '?')} 次仍没补上（最后退出码 {retry.get('last_rc', '?')}；10=仍取不到日线）"
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】纸面组合：{pp.get('as_of')} 持仓日线全部取不到，整天跳过（未开仓、未写净值）",
                details,
                ["paper_portfolio", "data_quality"]
            ))
            return
        if not pp.get("error"):
            return
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】纸面组合：{pp.get('as_of')} 这一轮异常中断，开平仓 / 净值快照可能都没落盘",
            {
                "异常": str(pp["error"]),
                "影响": "纸面组合这一天没有（完整的）记录；账本读到坏行时不会再静默跳过，修好之前每轮都会停在这里",
                "建议": "LedgerCorrupt ⇒ 按报错的文件与行号核对，从每日异地备份恢复该文件；LedgerLockTimeout ⇒ 查是否有"
                        "别的写者卡住；其他 ⇒ 看 alpha_hive.log 里「纸面组合更新失败」那一行",
            },
            ["paper_portfolio", "data_quality"]
        ))

    def _check_ledger_io_failures(self, status: Dict) -> None:
        """账本 / 状态文件读写失败（v0.45.452；`ledger_io.failures()` 经 scan_timing 进来）。

        失败在 `ledger_io` **源头**登记：坏行 / 坏文档（LedgerCorrupt）、写入被拒（NaN / 非对象，LedgerWriteError）、
        写锁超时、磁盘错误。调用方大多把这些包在「非致命」的 except 里吞成一行 WARNING——所以不能指望每个调用方
        各自上报，这里一处兜住全部。n>0 ⇒ P2；计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        lf = (st.get("counters") or {}).get("ledger_io")
        if not isinstance(lf, dict):
            self.checks_skipped.append("账本读写失败检查（scan_timing 无 ledger_io 计数）")
            return
        if not lf.get("n"):
            return
        items = lf.get("items") or []
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】账本 / 状态文件读写失败 {lf['n']} 次：本轮有记录没有落盘，或读到了损坏的文件",
            {
                "明细": "；".join(f"{i.get('op')} {i.get('path')}：{i.get('kind')} {i.get('error')}" for i in items[:5])
                        + (f"（另 {lf['n'] - 5} 次略）" if lf["n"] > 5 else ""),
                "影响": "涉及的账本这一轮没更新（写入被拒时文件一个字节都没动）；读到坏文件的模块停在这里，修好之前每轮都会红",
                "建议": "LedgerCorrupt ⇒ 按报错的文件与行号核对，从每日异地备份恢复；LedgerWriteError ⇒ 找出算出 NaN / 非对象"
                        "的上游（不要在写入端把它改成 null 了事）；LedgerLockTimeout ⇒ 查是否有别的写者卡住",
            },
            ["ledger_io", "data_quality"]
        ))

    def _check_sell_put(self, status: Dict) -> None:
        """接货型卖 put 纸面账本（v0.45.720；`sell_put_wheel.stats()` 经 scan_timing 进来）。

        日报钩子把整轮异常吞成一条 WARNING，账本只是「这天没记」——所以三种情形在源头登记、这里转 P2：
        ① 整轮抛了（run_errors）；② 本轮取过链的每一只都没取到（all_chains_missing：新开仓名单 + 名单外仍有持仓的，v0.45.749 起；接线 / 数据源整批断了）；
        ③ 到期腿拿不到结算那一场的收盘已 ≥ 3 天（deferred_alert，持仓卡在到期状态、现金与持股都没动）；
        ④ v0.45.742：要开 put 的标的一只实际波动率都没算出来（all_rv_missing，yfinance 日线整批取不到 ⇒ 开不出任何一张）。
        个别标的当天取不到链、或结算延期 1~2 天是常态（`_drop_forming_bar`：结算日当晚恒取不到），不在这里报。
        计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        sp = (st.get("counters") or {}).get("sell_put")
        if not isinstance(sp, dict):
            self.checks_skipped.append("接货型卖 put 账本检查（scan_timing 无 sell_put 计数）")
            return
        problems = []
        if sp.get("run_errors"):
            problems.append(f"整轮抛了 {sp['run_errors']} 次")
        if sp.get("all_chains_missing"):
            problems.append(f"取链的 {sp.get('chain_total')} 只一只期权链都没取到")
        if sp.get("deferred_alert"):
            problems.append(f"到期腿结算已延期 {sp.get('max_deferred_days')} 天（拿不到结算那一场的收盘）")
        if sp.get("all_rv_missing"):
            problems.append(f"要开 put 的 {sp.get('rv_total')} 只一只实际波动率都没算出来（选合约规则 v2 离不开它，这天一张都开不出）")
        if sp.get("open_missing"):
            problems.append("今天盘中开仓那一轮没跑成（v0.45.810 起开仓在美东 15:30 的 launchd 任务里：机器没开 / 睡眠后补触发已过窗口 / 抛了 / 开始跑了没跑完（进程被杀 / 提前返回）/ 任务没装）")
        if sp.get("open_chains_missing"):
            problems.append("今天盘中开仓那一轮一只期权链都没取到")
        if not problems:
            return
        items = sp.get("items") or []
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            "📊 【P2 中】接货型卖 put 纸面账本没跑成：" + "；".join(problems),
            {
                "明细": "；".join(f"{i.get('kind')}：{i.get('detail')}" for i in items[:5]) or "（无明细）",
                "影响": "这本账是测量账本、不进评分不进对冲；受影响的是它自己的记录——这天没开仓 / 没结算，"
                        "到期的 put / call 会停在原状态等下一次运行（现金与持股不会被改成错的）",
                "建议": "先看当晚 alpha_hive.log 里「接货型卖 put 账本更新失败」那条的异常；链取不到多半是 CBOE 整体不通；"
                        "结算延期看 Twelve Data 是否给出到期日那一根收盘（`options_paper_leg._default_close` 的 reason）",
            },
            ["sell_put_wheel", "data_quality"]
        ))

    def _check_options_paper(self, status: Dict) -> None:
        """财报跨式纸面账本的状态不变式（v0.45.804；`options_paper_leg.stats()` 经 scan_timing 进来）。

        账本的约定：`post_event` / `expiry_buffer` 一触发，持仓当天就该平掉。平不了的原因很多（一条腿 bid=0 / 没报价 /
        Twelve Data 滞后 / 到期日坏 / 平仓算出非有限值被拒 / 平仓路径自己抛了），此前每个都只在日志里留一行——NVDA 2026-11-18~20 卡了
        两天，是人工核对才发现的。所以这里不按原因报，只按**结果**报：① 有持仓超期 ≥ 2 个交易日（应平日由持久化状态 + 交易日历推出，
        与平仓路径互相独立；超期 1 个交易日不报：到期当晚无定稿收盘延期一天是设计内，历史上也有 1 笔整体报价故障晚了 1 天）；
        ② 有持仓的应平日算不出来（永远不会自动平）；③ 整轮抛了（此时不变式检查本身跑不了）。
        本进程没跑过账本（`runs == 0`）不算故障——半程扫描 / 补跑可以合法地不碰它。计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        op = (st.get("counters") or {}).get("options_paper")
        if not isinstance(op, dict):
            self.checks_skipped.append("跨式账本超期检查（scan_timing 无 options_paper 计数）")
            return
        problems = []
        if op.get("overdue_alert") and op.get("max_overdue_sessions", 0) >= 1:
            problems.append(f"{op.get('overdue_n')} 个持仓触发平仓后仍在账上，最久超期 {op.get('max_overdue_sessions')} 个交易日")
        if op.get("undeterminable_n"):
            problems.append(f"{op.get('undeterminable_n')} 个持仓的应平日算不出来（不会自动平）")
        if op.get("run_errors"):
            problems.append(f"整轮抛了 {op['run_errors']} 次（账本这天没记，超期检查也没跑成）")
        if not problems:
            return
        items = op.get("items") or []

        def _line(i: Dict) -> str:
            if i.get("kind") == "overdue":
                return (f"{i.get('ticker')} {i.get('side')}：应平日 {i.get('due')}（{i.get('due_reason')}）"
                        f"超期 {i.get('overdue_sessions')} 个交易日，到期 {i.get('expiry')}；{i.get('reason')}")
            return f"{i.get('ticker') or '整轮'}：{i.get('kind')}；{i.get('reason')}"

        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            "📊 【P2 中】跨式纸面账本有持仓该平仓却没平：" + "；".join(problems),
            {
                "明细": "；".join(_line(i) for i in items[:5]) or "（无明细）",
                "影响": "只影响这本账自己：预注册样本里这个单位的平仓延迟或可能缺失，持仓照旧按冻结 mark 计 NAV；"
                        "不改任何交易行为、不进评分 / 对冲（见 `options_paper_leg` 模块头「盯市与出场」）",
                "建议": "「原因未知」= 平仓路径根本没走到，先查当晚 alpha_hive.log 里 `[OptionsPaperLeg]` 的 ERROR / WARNING；"
                        "「平不了」看 `exit_blocked_reason`（哪条腿没有可成交的价）；「结算延期」看 Twelve Data 是否给出到期日那一根收盘；"
                        "未到期的单位等不到报价会一直等到到期按内在价值结，别为了让它变绿去改成交口径（预注册样本）",
            },
            ["options_paper_leg", "data_quality"]
        ))

    def _check_strangle_shadow(self, status: Dict) -> None:
        """影子宽跨记录没写成（v0.45.586；`straddle_strangle_shadow.stats()` 经 scan_timing 进来）。

        三处只记录的挂接点（信号行的影子宽跨报价 / 账本开仓的影子记录 / 账本平仓的假想盈亏）都被包在「不得影响主流程」的
        except 里——账本照开照平、扫描照跑，所以记录丢了没人会知道，而预注册检验的样本就这样悄悄少一笔。`errors`（记录没写成的
        次数）> 0 ⇒ P2；不可成交 / 没有信号记录 / 平仓无价是**数据**（协议 §4 如实报告），不在这里报警；计数缺失 ⇒ checks_skipped。

        第二条（v0.45.593）：接线整批断了。快照在、但 25Δ 两腿一个都取不到（上游角色名漂移 / 快照形状变 / CBOE 链整体没有 delta）
        与「这票的 25Δ 腿真的不可成交」在记录里同形、都只是数据，`errors` 恒为 0——所以源头另数「取到 / 缺腿」两个数，
        一整轮缺腿的标的 ≥ 5 个且一个都没取到（`wiring_suspect`）⇒ P2，对标 GEX 影子的「0/N 可用」告警（v0.45.428）。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        ss = (st.get("counters") or {}).get("strangle_shadow")
        if not isinstance(ss, dict):
            self.checks_skipped.append("影子宽跨记录检查（scan_timing 无 strangle_shadow 计数）")
            return
        if ss.get("wiring_suspect"):
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】影子宽跨报价整批取不到：本轮 {ss.get('signal_missing_leg')} 个标的快照在、但 25Δ 两腿缺，"
                f"一个都没取到（预注册检验攒不到单位）",
                {
                    "明细": f"signal_recorded={ss.get('signal_recorded')} signal_available={ss.get('signal_available')} "
                            f"signal_missing_leg={ss.get('signal_missing_leg')}",
                    "影响": "账本本身不受影响；这些信号行的 25Δ 报价是空的，之后开的仓都会记成入场不可成交，检验永远攒不够",
                    "建议": "先看 cboe_options.select_quote_set 的 contracts 键（c25 / p25）还在不在、CBOE 链有没有 delta"
                            "（`missing_reasons`），再看当天信号行里影子宽跨报价的 reason。丢掉的入场时点报价补不回",
                },
                ["strangle_shadow", "data_quality"]
            ))
        if not ss.get("errors"):
            return
        items = ss.get("items") or []
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】影子宽跨记录没写成 {ss['errors']} 次：预注册检验（experiments/straddle_strangle_shadow_prereg.md）"
            f"的样本少了对应的单位",
            {
                "明细": "；".join(f"{i.get('kind')} {i.get('ticker') or '—'}：{i.get('detail')}" for i in items[:5])
                        + (f"（另 {ss['errors'] - 5} 次略）" if ss["errors"] > 5 else ""),
                "影响": "账本本身不受影响（开仓、平仓、现金都照常）；受影响的那笔没有影子记录，不进检验",
                "建议": "看 alpha_hive.log 里「影子宽跨」的 WARNING（带堆栈）。signal_error ⇒ 该标的这一天的信号行没带影子宽跨报价，"
                        "之后若开了仓，单位记成 entry_no_signal_record；entry_error ⇒ 持仓缺影子记录，单位记成 no_record；"
                        "exit_error ⇒ 平仓记录里影子平仓项标 error，单位记成 exit_error。三类都不进检验，"
                        "且入场 / 平仓时点的报价丢了补不回",
            },
            ["strangle_shadow", "data_quality"]
        ))

    def _check_history_fill(self, status: Dict) -> None:
        """momentum_5d / volume_ratio / volatility_20d 过了取数出口的回落仍缺（v0.45.473；volatility v0.45.557；
        `data_pipeline.history_fill_stats` 经 scan_timing 进来）。

        前两项是 BuzzBee 动量 / 量能通道、ScoutBee 背离、BearBee、RivalBee ML 特征的输入；volatility_20d 是 Buzz
        波动率通道与纸面组合波动率目标仓位的输入。三项也是 `signal_archive` 的 `price.*`（维度 IC 协议 H1 输入）。
        缺了下游各自按中性 / 不可用处理、不报错——所以在这里红。计数缺失 ⇒ checks_skipped
        （`--date` 补跑走历史取数、不经 fetcher，本就没有这项）。

        v0.45.625：「仍缺」按**评分用的那份行情取完那一刻**的快照判（`at_scoring`，扫描预取结束时拍）⇒ P2。进程内
        「最近一次」会被评分之后的重取改写：10-22 生成 ML 报告时 12 只票再取一轮撞上断网，把评分阶段完整的 10 只盖成
        「仍缺」，P2 说「signal_archive 缺 price.* 行」而入档 30/30 齐全。比快照多出来的（评分完整、之后的重取才缺）
        另列一条 INFO——照样看得见，不冒充 H1 输入缺失。没有快照（旧代码 / 扫描没走到预取结束）⇒ 退回进程口径并注明。
        """
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        hf = (st.get("counters") or {}).get("history_fill")
        if not isinstance(hf, dict):
            self.checks_skipped.append("历史字段回落检查（scan_timing 无 history_fill 计数）")
            return
        scored = hf.get("at_scoring")
        has_scored = isinstance(scored, dict)
        base = scored if has_scored else hf

        def _missing(d):
            sm = d.get("still_missing") or {}
            return {f: list(sm.get(f) or []) for f in ("momentum", "volume", "volatility")}

        def _names(ts):
            return "、".join(ts[:10]) + (f" 等 {len(ts)} 只" if len(ts) > 10 else "")

        def _paths(by_path):
            return "；".join(
                f"{p}：{v.get('n', 0)} 次"
                + "".join(f"，{f} 缺 {v[f]['needed']} 补上 {v[f]['filled']}"
                          + (f" 出错 {v[f]['errors']}" if v[f].get("errors") else "")
                          for f in ("momentum", "volume", "volatility")
                          if isinstance(v.get(f), dict) and v[f].get("needed"))
                for p, v in sorted((by_path or {}).items()))

        miss = _missing(base)
        if any(miss.values()):
            details = {
                "momentum_5d": _names(miss["momentum"]) if miss["momentum"] else "无",
                "volume_ratio": _names(miss["volume"]) if miss["volume"] else "无",
                "volatility_20d": _names(miss["volatility"]) if miss["volatility"] else "无",
                "各出口": _paths(base.get("by_path")) or "无",
                "影响": "这些标的的动量 / 量能 / 波动率通道按中性处理，signal_archive 当天缺对应的 price.* 行；"
                        "缺波动率的纸面组合退回分档仓位",
                "建议": "出错 > 0 ⇒ 看 alpha_hive.log「出口回落出错」；momentum 缺 ⇒ 查自攒价格索引覆盖"
                        "（price_history.coverage_report）；volume 缺 ⇒ 查 Twelve Data key / 配额（收盘后扫描里拒收是"
                        "常态，见 v0.45.505）；volatility 缺 ⇒ 当天几乎全部标的都缺且无出错 ⇒ 多半是**日历性缺口**（一个月"
                        "窗口只有 18 个交易日，主路径门槛 19 根，2020~2035 共 5 天；看「窗口…只有 N 个交易日」WARNING），"
                        "否则看「波动率回落拒收」WARNING（多半是 CBOE 当场收盘没核实）与 Twelve Data 失败原因"
                        "（status.json twelve_data.failed，复权请求带 adjust=all: 前缀）",
            }
            if not has_scored:
                details["口径"] = ("没有评分时的快照（at_scoring；旧代码或扫描没走到预取结束）——按进程内最后一次取数判，"
                                 "可能把评分之后的重取失败算进来，「影响」一条未必成立：先对 signal_archive 当天的 price.* 行")
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】历史字段回落后仍缺：momentum_5d {len(miss['momentum'])} 只、volume_ratio {len(miss['volume'])} 只、"
                f"volatility_20d {len(miss['volatility'])} 只",
                details,
                ["history_fill", "data_quality"]
            ))

        wb = base.get("window_behind")
        if isinstance(wb, dict) and wb:
            unverified = sorted(t for t, v in wb.items() if not (v or {}).get("verified"))
            verified = sorted(t for t, v in wb.items() if (v or {}).get("verified"))
            ends = sorted({f"{(v or {}).get('as_of')} → 应有 {(v or {}).get('expected')}" for v in wb.values()})
            details = {
                "窗口滞后": _names(sorted(wb)),
                "窗口末端": "；".join(ends),
                "其中没核实收盘": _names(unverified) if unverified else "无",
                "其中核实了收盘却没进窗口": _names(verified) if verified else "无",
                "影响": "这些标的的 momentum_5d 是自攒索引回落给的、窗口末端比应有场次早（通常慢一个场次），"
                        "与窗口对齐的标的混在同一天的横截面里；Buzz 动量通道与 signal_archive 的 price.* 吃的就是这个值",
                "建议": "没核实收盘 ⇒ 多半是 CBOE 熔断 / 断网（看日志「[CB-cboe] closed → open」与「CBOE 拉取 … 失败」）或"
                        "CBOE 文件是盘中生成的（「payload 是盘中生成的」）；核实了却没进窗口 ⇒ 看「当场收盘 … 没进自攒索引窗口」。"
                        "当天要不要补算由人定——补算会改写已被下游用过的记录",
            }
            if not has_scored:
                details["口径"] = "没有评分时的快照（at_scoring）——按进程内最后一次取数判"
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】动量窗口滞后：{len(wb)} 只的 momentum_5d 窗口末端早于应有场次",
                details,
                ["history_fill", "data_quality"]
            ))

        # v0.45.717：yfinance 源末根早于最近一场已收盘交易日（拒给）/ 日历判不了（放行）。
        yt = base.get("yf_tail")
        if isinstance(yt, dict) and yt:
            refused = sorted(t for t, v in yt.items() if (v or {}).get("refused"))
            unjudged = sorted(t for t, v in yt.items() if not (v or {}).get("refused"))
            if refused:
                ends = sorted({f"末根 {(yt[t] or {}).get('last_bar')} → 应有 {(yt[t] or {}).get('expected')}"
                               for t in refused})
                details = {
                    "标的": _names(refused),
                    "日线末端": "；".join(ends),
                    "处置": "yfinance 源这些票当取不到，改用后面的源（Finnhub / Alpha Vantage / CBOE 盘中价）——没有拿前一场收盘当现价",
                    "影响": "这些票的现价不是 yfinance 日线收盘（看 predictions 的 price_source）；动量 / 量能 / 波动率由出口回落给，"
                            "窗口可能慢一个场次（见同日「动量窗口滞后」）",
                    "建议": "整批出现 ⇒ 多半是扫描开跑太早、Yahoo 还没出当天日线（2026-11-03 美东 16:00 开跑，30 只全中）："
                            "看编排器日志开跑时刻与补跑闸；个别票 ⇒ 查该票的 Yahoo 日线是否停更",
                }
                if not has_scored:
                    details["口径"] = "没有评分时的快照（at_scoring）——按进程内最后一次取数判"
                self.alerts.append(Alert(
                    AlertLevel.MEDIUM,
                    f"📊 【P2 中】yfinance 日线缺最近一场：{len(refused)} 只改用其它源（没拿前一场收盘当现价）",
                    details,
                    ["history_fill", "data_quality"]
                ))
            if unjudged:
                self.alerts.append(Alert(
                    AlertLevel.MEDIUM,
                    f"📊 【P2 中】判不了 yfinance 日线是否到最近一场：{len(unjudged)} 只（交易日历不可用，按旧行为放行）",
                    {
                        "标的": _names(unjudged),
                        "影响": "这些票若 Yahoo 还没出当天日线，现价可能是前一场收盘（11-03 那种），本轮无法排除",
                        "建议": "看 alpha_hive.log 里 is_trading_day / bars_integrity 的导入或日历错误",
                    },
                    ["history_fill", "data_quality"]
                ))

        if not has_scored:
            return
        after = _missing(hf)
        later = {f: sorted(set(after[f]) - set(miss[f])) for f in after}
        if not any(later.values()):
            return
        before_paths = scored.get("by_path") or {}
        delta = {}
        for p, v in (hf.get("by_path") or {}).items():
            b = before_paths.get(p) or {}
            d = {"n": v.get("n", 0) - b.get("n", 0)}
            for f in ("momentum", "volume", "volatility"):
                if isinstance(v.get(f), dict):
                    bf = b.get(f) or {}
                    d[f] = {k: v[f].get(k, 0) - bf.get(k, 0) for k in ("needed", "filled", "errors")}
            if d["n"]:
                delta[p] = d
        self.alerts.append(Alert(
            AlertLevel.INFO,
            f"ℹ️ 评分之后的重取历史字段仍缺（评分用的数据不受影响）：momentum_5d {len(later['momentum'])} 只、"
            f"volume_ratio {len(later['volume'])} 只、volatility_20d {len(later['volatility'])} 只",
            {
                "momentum_5d": _names(later["momentum"]) if later["momentum"] else "无",
                "volume_ratio": _names(later["volume"]) if later["volume"] else "无",
                "volatility_20d": _names(later["volatility"]) if later["volatility"] else "无",
                "各出口（评分之后的增量）": _paths(delta) or "无",
                "影响": "评分时这些票的字段是齐的（signal_archive 的 price.* 不受影响）；缺的是预取之后又单独取数的用途"
                        "（v0.45.625 起 ML 报告已改用预取那份——再出现说明有别的步骤在评分后重新取数）",
                "建议": "看 alpha_hive.log 同时段的取数失败（断网 / 限流）；若是新出现的重取方，考虑让它读评分时的预取行情",
            },
            ["history_fill", "data_quality"]
        ))

    def _check_stock_fetch_legacy(self, status: Dict) -> None:
        """行情取数改走了 `swarm_agents/cache.py` 的旧回落（v0.45.639；`cache.legacy_fallback_stats()` 经 scan_timing 进来）。

        只在 data_pipeline 不可用时走到：导入期缺依赖（`import`），或导入成功、取数途中延迟 import 失败（`call`）。两种此前都被一个
        `except ImportError: pass` 吞掉、不留一行日志，而一旦走到，当天**全部**标的绕开 data_pipeline（没有未完成 K 线护栏、没有
        出口回落链、不进 `history_fill` 计数）——上面那条历史字段告警也就看不见它。count > 0 ⇒ P1；计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        lg = (st.get("counters") or {}).get("stock_fetch_legacy")
        if not isinstance(lg, dict):
            self.checks_skipped.append("行情旧回落检查（scan_timing 无 stock_fetch_legacy 计数）")
            return
        if not lg.get("count"):
            return
        tickers = list(lg.get("tickers") or [])
        # 评分那一刻的快照（同 v0.45.625 历史字段回落的 at_scoring）：区分「评分用的就是降级取数」与「评分之后才走到」
        scored = lg.get("at_scoring")
        if isinstance(scored, dict) and scored.get("count"):
            impact = (f"评分用的行情里 {scored['count']} 次来自旧回落（{len(scored.get('tickers') or [])} 只）：只用 yfinance 一个月日线，"
                      "没有未完成 K 线护栏（盘中跑会把形成中的那根当收盘）、没有自攒索引 / Twelve Data 回落、不进 history_fill 计数；"
                      "公式与主路径同一份（price_metrics），但取数链不同 ⇒ 这些标的当天 signal_archive 的 price.* 与评分都来自降级取数")
        elif isinstance(scored, dict):
            impact = ("评分时还没走到（评分用的行情全部经 data_pipeline）；之后的取数才改走旧回落——评分不受影响，"
                      "但 data_pipeline 在本进程里坏了（取数途中的延迟 import 失败），下一轮扫描大概率一开始就走旧回落")
        else:
            impact = ("没有评分时的快照（at_scoring；旧代码或扫描没走到预取结束）——按进程口径报，分不清评分用的行情是否受影响："
                      "先对 signal_archive 当天的 price.* 行。走到旧回落的标的只用 yfinance 一个月日线（无未完成 K 线护栏 / 回落链）")
        self.alerts.append(Alert(
            AlertLevel.HIGH,
            f"⚠️ 【P1 高】data_pipeline 不可用，行情改走 cache.py 旧回落 {lg['count']} 次（{len(tickers)} 只）",
            {
                "阶段": "、".join(f"{k}×{v}" for k, v in sorted((lg.get("stages") or {}).items())) or "—",
                "原因": "；".join(lg.get("errors") or []) or "—",
                "标的": "、".join(tickers[:10]) + (f" 等 {len(tickers)} 只" if len(tickers) > 10 else ""),
                "影响": impact,
                "建议": "import ⇒ data_pipeline 自己或它的顶层依赖导入失败（看「原因」里的模块名，多半是改名 / 删函数没改全）；"
                        "call ⇒ 取数途中有 ImportError 冒出来——data_pipeline 自身未接住的延迟 import 只有 observation_layer，"
                        "它调用的其他模块内部的延迟 import 也会走到这里（未逐一审计）。修好后当天可按补跑流程重扫",
            },
            ["stock_fetch_legacy", "data_quality"]
        ))

    def _check_event_rows(self, status: Dict) -> None:
        """yfinance 日线里的公司行动空行（开高低收全空、量 0、有分红 / 拆股）**不在首行**（v0.45.645；`price_metrics.event_row_stats()`
        经 scan_timing 进来）。

        首行的空行是 `period="1mo"` 窗口外的边界日漏进来的分红（实测唯一一例 META 09-21 就是这种），去掉后窗口恰好是请求的
        (D−1 月, D]——正常，只计数。yfinance 只给越界事件补空行，所以不在首行实际就是**末行**（事件日期晚于末根 K 线：当天没有 K 线，
        或盘前跑、今天还没开盘）——那一路行情已整体当取不到、交给出口回落；窗口中间的位置是防御（yfinance 换版本才可能，去掉后是「缺一根」、
        值照样进评分）。都从没见过，所以要红。按评分那一刻的快照判 P2；评分之后的取数才遇到的另列 INFO；计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        ev = (st.get("counters") or {}).get("event_rows")
        if not isinstance(ev, dict):
            self.checks_skipped.append("日线公司行动空行检查（scan_timing 无 event_rows 计数）")
            return
        scored = ev.get("at_scoring")
        has_scored = isinstance(scored, dict)
        base_d = scored if has_scored else ev

        def _total(d):
            return int(d.get("elsewhere_total", len(d.get("elsewhere") or [])) or 0)

        def _items(xs, total):
            shown = "；".join(f"{x.get('ticker')} {x.get('date')}（第 {x.get('pos')} 行 / 共 {x.get('n')} 行"
                             + ("，末行" if x.get("last") else "") + "）" for x in xs[:10])
            return shown + (f" 等共 {total} 条" if total > min(len(xs), 10) else "")

        n_base = _total(base_d)
        if n_base:
            items = list(base_d.get("elsewhere") or [])
            details = {
                "明细": _items(items, n_base),
                "影响": "末行的：事件日期晚于末根 K 线（当天没有 K 线，或盘前跑），那一路行情已整体当取不到、交给出口回落"
                        "（不拿前一场冒充今天），回落也没有就是缺失；窗口中间的（yfinance 1.2.0 不会产生，出现 = yfinance 行为变了）："
                        "那只票少了一根真实 K 线（动量的 5 根窗口多跨一个交易日、20 日均量少一天），值照样进评分与 signal_archive 的 price.*",
                "建议": "末行的：看是不是当天 Yahoo 迟发 K 线 / 盘前跑；窗口中间的：先查 yfinance 版本与 utils.safe_merge_dfs 是否改了，"
                        "再按维度 IC 协议 §3 判断是否把当天受影响的 price.* 登进 signal_archive.QUARANTINE（须用户定）",
            }
            if not has_scored:
                details["口径"] = "没有评分时的快照（at_scoring）——按进程口径报，可能含评分之后的取数"
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】yfinance 日线有 {n_base} 行公司行动空行不在首行（某个交易日只有分红、没有价格）",
                details,
                ["event_rows", "data_quality"]
            ))
        if not has_scored:
            return
        n_later = _total(ev) - n_base
        if n_later > 0:
            seen = {(x.get("ticker"), x.get("date"), x.get("pos"), x.get("n")) for x in scored.get("elsewhere") or []}
            later = [x for x in ev.get("elsewhere") or []
                     if (x.get("ticker"), x.get("date"), x.get("pos"), x.get("n")) not in seen]
            self.alerts.append(Alert(
                AlertLevel.INFO,
                f"ℹ️ 评分之后的取数遇到 {n_later} 行不在首行的公司行动空行",
                {"明细": _items(later, n_later) or f"明细已满 {len(ev.get('elsewhere') or [])} 条上限，共 {n_later} 条",
                 "影响": "评分用的行情不受影响；之后单独取日线的用途（报告阶段等）少了一根 K 线或那一路取不到"},
                ["event_rows", "data_quality"]
            ))

    def _check_yf_daily_event_rows(self, status: Dict) -> None:
        """行情三字段以外的 yfinance 日线读者经唯一入口 `yf_daily`（`history` / `download`）遇到「**最近一场已收盘的 K 线缺了**」
        或**窗口中间**的公司行动空行（v0.45.652；v0.45.658 起按「这一路要哪天」判末段；`yf_daily.stats()` 经 scan_timing 进来）。

        首段（窗口外边界日漏进来的事件）去掉即恢复成请求的窗口，正常、只计数（摘要行可见）。末段空行且剩下的末根早于最近一场已收盘的
        交易日 = 那一场的 K 线缺了：末行策略登记为 refuse 的调用点（`tests/test_yf_daily.py::POLICY`）（板块轮动 / 宏观报价 / 预取包里的 Rival / Scout / 快照入场价 …）
        已把那一路当取不到，ignore 的（HV 走缺口链、IV-RV 窗口、回测 / 回填按日期用）照用去掉后的日线。末段空行而末根就是最近一场
        （盘前跑、今天那场还没收）不报。中间：yfinance 1.2.0 不会产生，出现 = yfinance 行为变了。都从没见过，所以要红。计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        yd = (st.get("counters") or {}).get("yf_daily")
        if not isinstance(yd, dict):
            # 措辞刻意不含「公司行动空行」：645 那条检查的测试按这个子串认它自己的跳过记录
            self.checks_skipped.append("yf_daily 入口的日线空行检查（scan_timing 无 yf_daily 计数）")
            return
        total = int(yd.get("items_total", len(yd.get("items") or [])) or 0)
        if not total:
            return
        items = list(yd.get("items") or [])
        shown = "；".join(f"{x.get('source')} · {x.get('ticker')} {x.get('date')}（第 {x.get('pos')} 行 / 共 {x.get('n')} 行"
                         + ("，末行" if x.get("last") else "，窗口中间") + "）" for x in items[:10])
        if total > min(len(items), 10):
            shown += f" 等共 {total} 条"
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】yfinance 日线（行情三字段以外的读者）有 {total} 处公司行动空行意味着缺 K 线"
            f"（最近一场缺了 {int(yd.get('last_row', 0) or 0)} 份、中间 {int(yd.get('middle', 0) or 0)} 行"
            + (f"、其中日历判不了按缺了算 {int(yd.get('calendar_unavailable', 0) or 0)} 份"
               if yd.get("calendar_unavailable") else "") + "）",
            {
                "明细": shown,
                "影响": "最近一场缺了的：用末根当今天的调用点（末行策略 refuse，登记在 tests/test_yf_daily.py::POLICY）已把那一路当取不到（板块轮动少这只 ETF、宏观报价缺这个符号、"
                        "预取包里这只票的 Rival 技术面 / Scout 相对强度回到中性、快照入场价不走回退），没有拿前一场冒充今天；"
                        "按日期用的（ignore）照用；窗口中间的（yfinance 1.2.0 不会产生）：那一路少了一根真实 K 线",
                "建议": "末行的：看是不是 Yahoo 当天迟发 K 线 / 盘前跑；窗口中间的：先查 yfinance 版本与 utils.safe_merge_dfs 是否改了。"
                        "调用点名见 yf_daily.SOURCES",
            },
            ["yf_daily", "data_quality"]
        ))

    def _check_yf_download_integrity(self, status: Dict) -> None:
        """`yf.download` 的两个完整性信号（v0.45.773；`yf_daily.stats()` / `yf_gate.stats()` 经 scan_timing 进来）。

        ① `yf_daily.identity_mismatch`：download 返回里混进了没请求的票（请求 VZ 拿到 SOXX）。根因是 yfinance 的 `download` 把结果攒在
        模块级全局字典、并发调用互相串数据（10-13 起每个扫描日都有，10-29 一天 25 次、429×0）；修复是 `yf_gate` 给 `yf.download` 套的
        串行锁，所以**装了锁之后这里应恒为 0**——非 0 = 锁被绕过（闸门没装 / 拿着补丁前的 `download` 引用直调）或 yfinance 行为变了。
        被串的帧已被入口丢弃（那一路当取不到），没有进评分；但丢了就是缺了一路数据，要看是谁。
        ② `yfinance.download_lock_timeouts`：等串行锁超时（持锁的那次下载卡住了），那几次 download 被当成 yfinance 不可用。
        计数缺失 ⇒ checks_skipped（别把「没统计」渲染成「没问题」）。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        counters = st.get("counters") or {}
        yd = counters.get("yf_daily")
        if not isinstance(yd, dict) or "identity_mismatch" not in yd:
            self.checks_skipped.append("yf.download 身份校验（scan_timing 无 identity_mismatch 计数）")
        else:
            n = int(yd.get("identity_mismatch") or 0)
            if n:
                items = list(yd.get("identity_items") or [])
                shown = "；".join(f"{x.get('source')} · 请求 {','.join(x.get('asked') or [])} 却返回 {','.join(x.get('got') or [])}"
                                 for x in items[:10])
                if n > min(len(items), 10):
                    shown += f" 等共 {n} 次"
                by = {k: int(v.get("identity_mismatch") or 0) for k, v in (yd.get("by_source") or {}).items()
                      if isinstance(v, dict) and v.get("identity_mismatch")}
                self.alerts.append(Alert(
                    AlertLevel.MEDIUM,
                    f"📊 【P2 中】yf.download 返回了没请求的票的数据 {n} 次（已丢弃，那几路当取不到）——串行锁没起作用",
                    {
                        "明细": shown,
                        "按调用点": ", ".join(f"{k}×{v}" for k, v in sorted(by.items())) or "（无）",
                        "影响": "被串的帧已在 yf_daily 入口丢弃（请求的票标成缺了），没有拿别家数据冒充；但那几路（政体均线 / 供应链 5 日涨跌 / …）这一轮缺数据",
                        "建议": "先看 scan_timing.counters.yfinance.download_serialized 是否为 0（0 ⇒ 闸门没装，download 没被串行）；"
                                "非 0 ⇒ 有调用点拿着补丁前的 yfinance.download 引用；再不然是 yfinance 升级改了内部实现（tests/test_yf_download_serialized.py 的正对照会先红）",
                    },
                    ["yf_daily", "data_quality"]
                ))
        yg = counters.get("yfinance")
        if isinstance(yg, dict) and int(yg.get("download_lock_timeouts") or 0):
            k = int(yg["download_lock_timeouts"])
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】等 yf.download 串行锁超时 {k} 次（持锁的那次下载卡住了；超时的 download 已当 yfinance 不可用）",
                {
                    "累计排队": f"{float(yg.get('download_lock_wait_s') or 0):.0f}s / 串行 {int(yg.get('download_serialized') or 0)} 次",
                    "影响": "超时的那几次 download 抛 YFDownloadLockTimeout（⊂ YFRateLimited ⊂ ConnectionError），调用方走降级——那几路这一轮缺数据",
                    "建议": "看日志里「等 yf.download 串行锁超过」之前最早的一条 yfinance 请求是哪个调用点、卡了多久（网络挂死 / 代理断流）；"
                            "超时上限 yf_gate.DOWNLOAD_LOCK_TIMEOUT",
                },
                ["yfinance", "data_quality"]
            ))

    def _check_shared_quotes(self, status: Dict) -> None:
        """全局标的「一轮只取一次」的共享表（v0.45.775；`market_intelligence.shared_stats()` 经 scan_timing 进来）。

        `unfilled` 非空 = 有一个键（如 `("ma","SOXX",20,40)`）整轮没成功取到过：政体的宏观 / 板块层或供应链的某个同行**全体标的**都缺。
        这比改动前更要紧——此前一次失败只缺一只票的一层（11-13 ABBV 的 SOXX），现在共享后同一个键整轮取不到就是 30 只票一起缺；而这类缺口
        原本就没有任何告警（不在 day_health / Step 12 字段里）。只有「失败重试」但最终取到了：不报（已被后来的线程补上）。
        没有 `shared_quotes` 计数（共享表没开成 / 老 scan_timing）⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        sq = (st.get("counters") or {}).get("shared_quotes")
        if not isinstance(sq, dict):
            self.checks_skipped.append("全局标的共享表检查（scan_timing 无 shared_quotes 计数）")
            return
        unfilled = list(sq.get("unfilled") or [])
        if not unfilled:
            return
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】全局标的整轮没取到 {len(unfilled)} 个键——所有标的都缺那一层（政体 / 供应链）",
            {
                "没取到的键": "；".join(unfilled),
                "取数统计": f"取到 {int(sq.get('fetches') or 0)} 次、命中 {int(sq.get('hits') or 0)} 次、失败重试 {int(sq.get('failed_attempts') or 0)} 次、"
                            f"放弃 {len(sq.get('gave_up') or [])} 个键（连续失败 {3} 次后本轮不再试）",
                "影响": "键 `ma` = 政体层（^GSPC 宏观层 / SOXX 板块层）：该层按「数据不可用」记 neutral，不参与综合政体的投票；键 `sc` = 供应链同行：少这一个同行，"
                        "供应链信号只用剩下的同行判（可能不到 2 个而判 neutral）。都不拿别家数据冒充",
                "建议": "先看当时 yfinance / 网络（orchestrator 日志里的 `Failed download` / `HTTP Error 401`）；这一层事后可按当天收盘补取（见 memory alpha-hive-known-issues 11-11 条目）",
            },
            ["market_intelligence", "data_quality"]
        ))

    def _check_price_nonfinite(self, status: Dict) -> None:
        """动量 / 量比算出非有限数、已改成缺失（v0.45.653；`price_metrics.nonfinite_stats()` 经 scan_timing 进来）。

        成因是 yfinance 给了真 K 线却缺收盘或成交量（2026-08-28 那种：当天成交了、Yahoo 还没填收盘）落在末根 / 倒数第 5 根。值已经交给出口回落
        （自攒索引 / Twelve Data），此前会变成动量通道满分 100 / 量能通道最低档 20 进评分。从没在实时扫描里见过，所以要红：评分那一刻的快照里有 ⇒ P2，
        评分之后的取数才遇到 ⇒ INFO，计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        nf = (st.get("counters") or {}).get("price_nonfinite")
        if not isinstance(nf, dict):
            self.checks_skipped.append("行情非有限检查（scan_timing 无 price_nonfinite 计数）")
            return
        scored = nf.get("at_scoring")
        has_scored = isinstance(scored, dict)
        base_d = scored if has_scored else nf

        def _n(d):
            return int(d.get("momentum_5d") or 0) + int(d.get("volume_ratio") or 0)

        def _items(xs, total):
            shown = "；".join(f"{x.get('ticker')} {x.get('field')}（末根 {x.get('last_bar')}"
                             + ("，末根收盘缺" if x.get("close_last") is False else "")
                             + ("，倒数第 5 根收盘缺" if x.get("close_5th_last") is False else "")
                             + ("，末根成交量缺" if x.get("volume_last") is False else "") + "）" for x in xs[:10])
            return shown + (f" 等共 {total} 条" if total > min(len(xs), 10) else "")

        n_base = _n(base_d)
        if n_base:
            details = {
                "明细": _items(list(base_d.get("items") or []), n_base),
                "影响": "这些标的的动量 / 量比没用 yfinance 算出的 NaN（此前会让动量通道满分 100 / 量能通道最低档 20），改由出口回落补"
                        "（看 history_fill：补上 ⇒ 来源 price_index / twelvedata；补不上 ⇒ 缺失、通道中性 50）",
                "建议": "对照 Yahoo 网页看那根 K 线是不是收盘 / 成交量还没出（收盘后不久取数、或周末取当周五）；连续出现 ⇒ 查 yfinance 版本与取数时刻",
            }
            if not has_scored:
                details["口径"] = "没有评分时的快照（at_scoring）——按进程口径报，可能含评分之后的取数"
            self.alerts.append(Alert(
                AlertLevel.MEDIUM,
                f"📊 【P2 中】行情三字段算出非有限数、已改缺失：动量 {int(base_d.get('momentum_5d') or 0)} 次、"
                f"量比 {int(base_d.get('volume_ratio') or 0)} 次（yfinance 真 K 线缺收盘 / 成交量）",
                details,
                ["price_nonfinite", "data_quality"]
            ))
        if not has_scored:
            return
        n_later = _n(nf) - n_base
        if n_later > 0:
            later = list(nf.get("items") or [])[len(scored.get("items") or []):]
            self.alerts.append(Alert(
                AlertLevel.INFO,
                f"ℹ️ 评分之后的取数遇到 {n_later} 次行情非有限（已改缺失）",
                {"明细": _items(later, n_later) or f"明细已满 {len(nf.get('items') or [])} 条上限，共 {n_later} 次",
                 "影响": "评分用的行情不受影响；之后单独取日线的用途（报告阶段等）那一项缺失或走了回落"},
                ["price_nonfinite", "data_quality"]
            ))

    @staticmethod
    def _sessions_behind(last_trade: str, expected: str) -> Optional[int]:
        """`last_trade` 之后、到 `expected`（含）为止有几个交易日；日历不可用 / 日期坏了 ⇒ None。"""
        try:
            from is_trading_day import is_trading_day
            d0, d1 = date.fromisoformat(str(last_trade)), date.fromisoformat(str(expected))
        except Exception:  # noqa: BLE001 —— 调用方把 None 记进 checks_skipped
            return None
        if d1 <= d0:
            return 0
        if (d1 - d0).days > 400:             # 坏日期，不逐日数一年多
            return None
        n, d = 0, d0
        try:
            while d < d1:
                d += timedelta(days=1)
                if is_trading_day(d)[0]:
                    n += 1
        except Exception:  # noqa: BLE001
            return None
        return n

    def _check_cboe_stall(self, status: Dict) -> None:
        """CBOE 逐票停更（2026-12-07；`cboe_options.payload_stats()["stale_tickers"]` 经 scan_timing 的 `counters.cboe` 进来）。

        CBOE 的 CDN 对个别票停止重新生成文件：HTTP 200、字段齐全，内容停在某一天。2026-11-23 起约 16 只停更一两周，
        扫描把它们降级到 yfinance（12-04 yfinance 又 429，降级链一起断），卖权账本对这些票记 stale_vintage。
        此前能看到的只有次数 `stale` 和覆盖率跌破 70% 才红的 day_health——是哪几只、停在哪天、停了多久都要翻日志。
        落后 ≥ `CBOE_STALL_SESSIONS_P1` 个交易日的票 ⇒ 一条 P1，逐票列「停在哪天、落后几个交易日」。计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        cb = (st.get("counters") or {}).get("cboe")
        stale = cb.get("stale_tickers") if isinstance(cb, dict) else None
        if not isinstance(stale, dict):
            self.checks_skipped.append("CBOE 停更检查（scan_timing 无 counters.cboe.stale_tickers）")
            return
        stalled, unjudged = [], []
        for t, v in stale.items():
            v = v if isinstance(v, dict) else {}
            n = self._sessions_behind(v.get("last_trade"), v.get("expected"))
            if n is None:
                unjudged.append(str(t))
            elif n >= CBOE_STALL_SESSIONS_P1:
                stalled.append((n, str(t), v.get("last_trade")))
        if unjudged:
            self.checks_skipped.append(f"CBOE 停更检查：{len(unjudged)} 只判不了落后几个交易日（{','.join(unjudged[:10])}）")
        if not stalled:
            return
        stalled.sort(key=lambda x: (-x[0], x[1]))
        tickers = status.get("tickers")
        n_all = len(tickers) if isinstance(tickers, list) else "?"
        self.alerts.append(Alert(
            AlertLevel.HIGH,
            f"⚠️ 【P1 高】CBOE 停更：{len(stalled)} 只票的期权文件落后 ≥ {CBOE_STALL_SESSIONS_P1} 个交易日（共 {n_all} 只）",
            {"停更明细": "；".join(f"{t} 停在 {lt}（落后 {n} 个交易日）" for n, t, lt in stalled[:30]),
             "影响": "这些票的期权字段（IV / 偏度 / P/C / GEX）本轮走 yfinance 降级，yfinance 也取不到就是缺失；"
                     "卖权行权价账本对它们记 stale_vintage（预注册只认 CBOE，不兜底），云端快照也取不到",
             "建议": "CBOE 源站的问题，本地修不了；看 counters.yfinance.rate_limited 判断降级链是否也断了。"
                     "纳斯达克兜底在评分冻结队列里（experiments/scoring_freeze_queue.md），解冻后再定"},
            ["cboe", "data_quality"]
        ))

    def _check_sell_strike_coverage(self, status: Dict) -> None:
        """卖权行权价账本本轮不可得占比（2026-12-07；`sell_strike_ledger.stats()` 由日报钩子经 `scan_timing.note_counter` 推进 `counters.sell_strike`）。

        日报钩子只在某一档 0 行时打 warning；11-24 起每天只记 10~14/30，一半样本悄悄没了，什么都没响。
        任一档不可得占比 > `SELL_STRIKE_UNAVAILABLE_P2` ⇒ 一条 P2（逐档写记了几行、原因分布、哪些票）。
        没跑（本进程 None）⇒ checks_skipped；整档 0 行另有日志 warning，这里同样会报（占比 100%）。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        ss = (st.get("counters") or {}).get("sell_strike")
        pt = ss.get("per_tenor") if isinstance(ss, dict) else None
        if not isinstance(pt, dict) or not pt:
            self.checks_skipped.append("卖权行权价账本覆盖检查（scan_timing 无 counters.sell_strike）")
            return
        bad = []
        for tn, v in pt.items():
            if not isinstance(v, dict):
                continue
            rec, un = int(v.get("recorded") or 0), int(v.get("unavailable_n") or 0)
            tot = rec + un
            if tot and un / tot > SELL_STRIKE_UNAVAILABLE_P2:
                bad.append((tn, rec, un, tot, v))
        if not bad:
            return
        zh = {"monthly": "月度", "weekly": "周度"}
        first = bad[0][4]
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            "📊 【P2 中】卖权行权价账本本轮大量不可得：" + "；".join(
                f"{zh.get(tn, tn)} {un}/{tot} 只没记上（{un / tot:.0%}）" for tn, rec, un, tot, _ in bad),
            {"原因分布": json.dumps({zh.get(tn, tn): v.get("unavailable_reasons") for tn, *_, v in bad}, ensure_ascii=False)[:400],
             "没记上的票": "，".join(f"{t}:{r}" for t, r in list((first.get("unavailable_tickers") or {}).items())[:30]),
             "影响": "这些票这天不进账本，检验样本变少（不会写错行）；stale_vintage 多半就是 CBOE 停更（看同日的「CBOE 停更」P1）",
             "建议": "账本按预注册只认 CBOE，不兜底；原因若是 payload_unavailable / fetch_skipped_* 先查网络与取数熔断"},
            ["sell_strike", "data_quality"]
        ))

    def _check_cboe_content_encoding(self, status: Dict) -> None:
        """CBOE 响应的 Content-Encoding 不认识（v0.45.690；`cboe_options.payload_stats()["bad_encoding"]` 经 scan_timing 的 `counters.cboe` 进来）。

        我们请求 gzip、只认 gzip / 未压缩。回了别的编码 ⇒ 那次 CBOE 下载作废（期权链 / VIX 历史与报价 / SKEW·VVIX CSV，v0.45.692 起全算），
        只有几只时到不了 day_health 的「整源故障」线，没有这条就只剩一行 ERROR 日志。计数缺失 ⇒ checks_skipped。"""
        st = status.get("scan_timing")
        if not isinstance(st, dict):
            return
        cb = (st.get("counters") or {}).get("cboe")
        if not isinstance(cb, dict) or "bad_encoding" not in cb:
            self.checks_skipped.append("CBOE 响应编码检查（scan_timing 无 counters.cboe.bad_encoding）")
            return
        n = int(cb.get("bad_encoding") or 0)
        if n <= 0:
            return
        self.alerts.append(Alert(
            AlertLevel.MEDIUM,
            f"📊 【P2 中】CBOE 有 {n} 次响应的 Content-Encoding 不认识，那几次下载没取到",
            {"影响": "对应的 CBOE 数据本轮没取到、走了降级（期权链 / VIX 历史与报价 / SKEW·VVIX CSV，同「CBOE 拉取失败」）",
             "建议": "日志里搜「不认识的 Content-Encoding」看是哪种编码；cboe_options._decode_cboe_body 只认 gzip / 未压缩，"
                     "对端改了压缩方式就要在那里加一种解码（请求头 _CBOE_HEADERS 也只声明了 gzip；全部 CBOE 下载经 _fetch_cboe_payload / fetch_cboe_bytes 两处）"},
            ["cboe", "data_quality"]
        ))

    def _check_macro_snapshot_calls(self, status: Dict) -> None:
        """一轮扫描的宏观快照是不是只取了一次（v0.45.674；`fred_macro.stats()` 经 scan_timing 的 `counters.macro_context` 进来）。

        扫描开头取一次本轮快照（`alpha_hive_daily_report._fetch_scan_macro`），Guard / 日报 / 网站都读那一份 ⇒ `calls` 恰为 1。
        ≠ 1 ⇒ P2：有读者绕过快照自己调了 `get_macro_context()`（此前的形状：4 个并行线程各取一次，09-29 Guard 30 行分成三份；
        网站在 30 分钟缓存过期后重取，10-22 网站 VIX 16.7、日报 19.0），或者这一轮压根没取（0）。计数缺失 ⇒ checks_skipped。"""
        if not self._swarm_scan_actually_ran(status):
            return
        st = status.get("scan_timing")
        if not isinstance(st, dict) or (st.get("extra") or {}).get("early_exit"):
            return
        mc = (st.get("counters") or {}).get("macro_context")
        if not isinstance(mc, dict) or not isinstance(mc.get("calls"), int):
            self.checks_skipped.append("宏观快照调用次数检查（scan_timing 无 macro_context 计数）")
            return
        calls = mc["calls"]
        if calls == 1:
            return
        if calls == 0:
            title = "📊 【P2 中】本轮扫描没有取宏观快照（get_macro_context 调用 0 次）"
            impact = "Guard 的宏观票（VIX / 曲线 / 黄金 / 板块）与日报 / 网站的宏观区块这一轮都没有数据来源"
            hint = "查 run_swarm_scan 里 `_fetch_scan_macro` 那一行是否还在、是否在 prefetch 之后被跳过"
        else:
            title = f"📊 【P2 中】本轮扫描调了 {calls} 次 get_macro_context（应为 1），取数 {mc.get('fetches')} 次"
            impact = ("有读者绕过本轮快照自己取宏观 ⇒ 同一轮的 Guard 各票、日报、网站可能不是同一份宏观"
                      "（并发线程各取一次 / 缓存过期后重取）")
            hint = ("找扫描路径上新加的 `get_macro_context()` 直接调用（守卫 tests/test_macro_scan_snapshot.py 的读者白名单）；"
                    "Guard 读 `self._scan_macro()`、日报宏观段读 `self._scan_macro`、网站读 `report[\"macro_context\"]`")
        self.alerts.append(Alert(
            AlertLevel.MEDIUM, title,
            {"计数": f"calls={calls} fetches={mc.get('fetches')}", "影响": impact, "建议": hint},
            ["macro_snapshot", "data_quality"]
        ))

    def get_critical_alerts(self) -> List[Alert]:
        """获取 P0 级别告警"""
        return [a for a in self.alerts if a.level == AlertLevel.CRITICAL]

    def get_high_alerts(self) -> List[Alert]:
        """获取 P1 级别告警"""
        return [a for a in self.alerts if a.level == AlertLevel.HIGH]

    def get_medium_alerts(self) -> List[Alert]:
        """获取 P2 级别告警"""
        return [a for a in self.alerts if a.level == AlertLevel.MEDIUM]

    def save_alerts(self, output_path: Path) -> None:
        """保存告警到文件"""
        alerts_data = {
            "timestamp": datetime.now().isoformat(),
            "total_alerts": len(self.alerts),
            "critical_count": len(self.get_critical_alerts()),
            "high_count": len(self.get_high_alerts()),
            "medium_count": len(self.get_medium_alerts()),
            # v0.45.625：第一个 INFO 级告警（评分之后的重取历史字段仍缺）上线——只有 INFO 的那天别显示成 0/0/0
            "info_count": len([a for a in self.alerts if a.level == AlertLevel.INFO]),
            "alerts": [a.to_dict() for a in self.alerts],
            # v0.45.543：无告警也写本文件 ⇒「没告警」与「检查没跑全」要能从文件里分开
            "checks_skipped": list(getattr(self, "checks_skipped", []) or []),
        }

        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(alerts_data, f, ensure_ascii=False, indent=2)


class AlertDispatcher:
    """告警分发器（多渠道发送）"""

    def __init__(self, config: Dict = None):
        self.config = config or {}
        self.notifiers = []

        # 动态加载可用的 notifier
        # v0.45.339：**不再挂 Slack**（此前 `slack_enabled` 为真就加 SlackNotifier）。
        # 本分发器发的是扫描健康 / SLO 类告警，属 CLAUDE.md「Slack 通知精简规则」
        # 明令只进日志的那一类；告警本身已由 `main()` 写入 alerts-*.json 与日志。
        # 编排器 Step 6 不带 `--dispatch`，故生产此前未走到这里；堵的是手动那条路。
        if self.config.get('slack_enabled', False):
            _log.info("ALERT_CONFIG.slack_enabled 被忽略：Bot 不发任何 Slack 消息"
                      "（CLAUDE.md「Slack 通知精简规则」），告警只写 alerts-*.json 与日志")

        if self.config.get('email_enabled', False):
            from email_notifier import EmailNotifier
            self.notifiers.append(EmailNotifier(self.config.get('email_config')))

    def dispatch(self, alerts: List[Alert], test_mode: bool = False) -> Dict:
        """分发告警到所有渠道"""
        results = {
            "dispatched": 0,
            "failed": 0,
            "details": []
        }

        if test_mode:
            _log.info("[TEST MODE] Would dispatch %d alerts", len(alerts))
            for alert in alerts:
                _log.info("  - %s: %s", alert.level.value, alert.message)
            return results

        for alert in alerts:
            for notifier in self.notifiers:
                try:
                    notifier.send(alert)
                    results["dispatched"] += 1
                    results["details"].append({
                        "notifier": notifier.__class__.__name__,
                        "alert": alert.message,
                        "status": "success"
                    })
                except (ConnectionError, TimeoutError, OSError, ValueError, RuntimeError) as e:
                    _log.error("Alert dispatch failed via %s: %s", notifier.__class__.__name__, e, exc_info=True)
                    results["failed"] += 1
                    results["details"].append({
                        "notifier": notifier.__class__.__name__,
                        "alert": alert.message,
                        "status": "failed",
                        "error": str(e)
                    })

        return results


def main():
    """主函数 - 用于命令行调用"""
    import argparse

    parser = argparse.ArgumentParser(description="Alpha Hive Alert Manager")
    parser.add_argument('--status-json', default=str(PATHS.home / 'status.json'))
    parser.add_argument('--output-dir', default=str(PATHS.logs_dir))
    parser.add_argument('--test-mode', action='store_true')
    parser.add_argument('--dispatch', action='store_true', help='Send alerts via configured channels')

    args = parser.parse_args()

    # 1. 分析告警
    analyzer = AlertAnalyzer()
    alerts = analyzer.analyze(Path(args.status_json))

    # 2. 保存告警——v0.45.543 起**无告警也写**（alerts 为空列表）：编排器 Step 6 以「本步写出了
    # alerts-<日期>.json」为后置条件，此前无告警不写文件 ⇒ 退出码 0 是唯一证据，与「什么都没干」分不开
    # （v0.45.534 删掉的 Step 8 就是这样天天记 success）。文件只给人看，没有代码读者。
    output_path = Path(args.output_dir) / f"alerts-{datetime.now().strftime('%Y-%m-%d')}.json"
    analyzer.save_alerts(output_path)

    if not alerts:
        # v0.45.47：只有**全部检查都执行过**才敢说 healthy
        if analyzer.checks_skipped:
            _log.warning("⚠️ 无告警，但有 %d 项检查未能执行 —— 不能判定为健康：\n  · %s",
                         len(analyzer.checks_skipped),
                         "\n  · ".join(analyzer.checks_skipped))
        else:
            _log.info("No alerts detected - system healthy")
        return

    _log.info("Alerts saved: %s", output_path)
    _log.info("   Critical: %d", len(analyzer.get_critical_alerts()))
    _log.info("   High: %d", len(analyzer.get_high_alerts()))
    _log.info("   Medium: %d", len(analyzer.get_medium_alerts()))
    _log.info("   Info: %d", len([a for a in analyzer.alerts if a.level == AlertLevel.INFO]))

    # 3. 分发告警（可选）
    if args.dispatch:
        from config import ALERT_CONFIG
        dispatcher = AlertDispatcher(ALERT_CONFIG)
        result = dispatcher.dispatch(alerts, test_mode=args.test_mode)
        _log.info("Dispatch result:")
        _log.info("   Sent: %d", result['dispatched'])
        _log.info("   Failed: %d", result['failed'])


if __name__ == "__main__":
    main()
