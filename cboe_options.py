#!/usr/bin/env python3
"""
CBOE 延迟报价期权链获取器 — yfinance 限流/不可用时的真实数据降级源

数据源：CBOE（芝加哥期权交易所）公开延迟报价 JSON
    https://www-api.cboe.com/delayed_quote/api/v2/options/{TICKER}（v0.45.863 起；见 `_CBOE_URL` 注释）
特点：全链逐合约 OI/IV/greeks，15 分钟延迟（盘后=已结算 EOD），无 API key、无限流。

产出格式与 options_analyzer.OptionsAgent.fetch_options_chain 完全一致：
    {ticker, timestamp, calls:[...], puts:[...], expirations:[...], near_expiry_set:[...]}
每个 call/put 记录键：strike / openInterest / impliedVolatility / gamma / expiry /
    dte / dte_weight / bid / ask / volume / lastPrice / contractSymbol。
失败一律返回 None（调用方据此再降级到样本数据）。

设计原则：纯 urllib（零额外依赖）、镜像 yfinance 路径的后处理（到期日筛选 / ATM 过滤 /
40-strike 上限 / DTE 加权 / gamma 注入），保证下游 GEX / Max Pain / OI 墙零改动复用。
"""
from __future__ import annotations

import gzip
import json
import math
import re
import statistics
import threading
import time
import urllib.request
from datetime import date, datetime, time as _dtime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

try:
    from hive_logger import get_logger
    _log = get_logger("alpha_hive.cboe_options")
except Exception:  # pragma: no cover - 叶子模块降级
    import logging
    _log = logging.getLogger("alpha_hive.cboe_options")

# v0.45.863：换到 cboe.com 新站自己用的接口。旧地址 `cdn.cboe.com/api/global/delayed_quotes/options/{}.json`
# （11-19 起 307 到 cdn-api.cboe.com）11-24 起多数票停更、12-09 盘中也基本停了；cboe.com 改版成 Next.js 后页面改请求
# `www-api.cboe.com/delayed_quote/api/v2/options/<T>`（12-09 晚浏览器网络记录里看到的）。返回结构与旧文件逐键相同
# （success / timestamp / data{options, current_price, close, iv30, last_trade_time …}），12-09 收盘后 30/30 新鲜；
# 旧文件那天仍新鲜的 AMZN 逐合约对过：bid / ask / OI / 成交量 2562 个全同、IV 只在第 4 位小数上差，`close` 与
# yfinance 官方收盘逐分相同 ⇒ 同一份数据，换地址不开世代（用户 2026-12-09 选 B）。大文件（MU 1.28 万个合约）不压缩会
# 传一半断（IncompleteRead），`_CBOE_HEADERS` 本来就请求 gzip。指数写法见 `_cboe_symbol`。
# ⚠️ 只在收盘后实测过；盘中是否与旧文件一样 15 分钟延迟、`_generated_mid_session` 判据是否照样成立，待验证。
_CBOE_URL = "https://www-api.cboe.com/delayed_quote/api/v2/options/{}"


def _cboe_symbol(ticker: str) -> str:
    """项目内部 ticker → CBOE URL 用的符号。

    类份额标的的写法各家不同：项目内部（含 config.WATCHLIST / yfinance）用
    **连字符** `BRK-B`，而 CBOE 用**点** `BRK.B`。2026-08-25 实测：
    `BRK.B` 返回 2054 个合约，`BRK-B` 与 `BRKB` 均 **403 Forbidden**。

    后果不是报错而是**全链降级**：`fetch_cboe_chain` / `fetch_cboe_full_chain_oi`
    / `fetch_cboe_iv_term_structure` 三处主源一起失败，BRK-B 每次扫描都白烧
    3 次 CBOE 重试（约 5s）再整体退回 yfinance——恰好落回 SSL 风暴高发路径。
    BRK-B 是 30 只每日扫描标的之一，且在 v0.45.2 有过被静默中性化的前科。

    注意只规范化 **URL**；`_payload_cache` 的键、日志、返回结构一律沿用调用方
    传入的原始 ticker，避免上下游出现第二种写法。
    OCC 合约符号不受影响——CBOE 返回的是 `BRKB260828C00270000`，
    现有 `_OCC` 正则 `^([A-Z]+)…` 照常匹配（实测 2054/2054 全部解析成功）。

    指数（v0.45.863）：项目内部写 `_SPX` / `_VIX`（旧接口的写法），新接口 `www-api.cboe.com` 要**不带下划线**
    （12-09 实测 `SPX` / `VIX` / `NDX` / `RUT` 200，`_SPX` / `_VIX` / `_NDX` / `_RUT` 一律 404）。
    """
    sym = ticker.upper().replace("-", ".")
    return sym[1:] if sym.startswith("_") else sym
# OCC 合约符号：NVDA 260702 C 00200000 → 标的 / YYMMDD / C|P / 8 位行权价(×1000)
_OCC = re.compile(r"^([A-Z]+)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")
_BS_RISK_FREE = 0.045  # 与 options_analyzer 一致的参考无风险利率
_ATM_LO, _ATM_HI = 0.30, 1.70  # ATM 过滤区间（±70%），与 yfinance 路径一致
_MAX_STRIKES_PER_SIDE = 40      # 每到期日每边最多保留 40 strike（按 OI），内存保护
# IV 期限结构取点：与 options_analyzer yfinance 路径同一组目标 DTE，保证口径可比。
# 下界 7 天剔除 theta 扭曲的临期合约，上界 270 天剔除 LEAPS（把 842 DTE 当"远端"
# 会让 spread 与历史已发布数值不同源）。
_TS_TARGET_DTE = (25, 55, 85, 150)
_TS_MIN_DTE, _TS_MAX_DTE = 7, 270

# 串行化 CBOE 网络请求（信号量限 1）：不给对端限流器加压。
# v0.43.27: 指向全进程唯一的 HTTPS 闸门。此前这把锁只保护 CBOE，
# yfinance/Finnhub/AlphaVantage 各走各的，不受任何闸门约束
# （8/24 那天全天 96 次 SSL EOF、Step 2 超时被杀、当天零产出）。
# ⚠️ 这里原写「本机老 SSL 栈（LibreSSL 2.8.3）扛不住并发」，并附「4 并发挂 50-70s /
# 顺序 8-11s」的实测——**该归因 2026-08-25 已被重测证伪，那组数字是单次取样**
# （详见 http_gate 模块 docstring）。顺带：LibreSSL 2.8.3 是系统 /usr/bin/python3
# 3.9.6 的 TLS 栈，生产扫描跑的是 3.11.1/OpenSSL 1.1.1q，根本不是它。
# 96 次 EOF 是真的，但根因至今未定——复发时抓现场，别照版本号推断。
try:
    from http_gate import _GATE as _CBOE_SEM
except Exception:  # pragma: no cover - 闸门不可得时退回本地锁，至少保住 CBOE
    _CBOE_SEM = threading.Semaphore(1)
# 进程内 payload 缓存：同一标的的主链(fetch_cboe_chain)与全链(fetch_cboe_full_chain_oi)
# 共享一次下载，避免每标的拉 2 次大 JSON。
#
# v0.45.123：新鲜度改按**业务日**判，不再按 120s 挂钟。
# 此前 `_CACHE_TTL = 120.0` 短于单只标的的流水线（~330s 工作线程时间），上面那句
# 「共享一次下载」从未成立：2026-09-04 实测 29 只标的抓了 83 次（2.9×），每次
# 1.5MB JSON。批处理任务的缓存键应是「这份数据还是我此刻想要的那一份吗」——
# 也就是 payload 的 vintage（last_trade_time 的 ET 日期）是否仍等于
# `_expected_vintage_date()`。开盘 09:30 ET 一翻页，昨天的 payload 自动失效；
# 收盘后跑的扫描则整轮只抓一次。
#
#   _CACHE_MAX_AGE  vintage 相符时的年龄上限：兜住长驻进程盘中把 09:31 的价端一整天
#   _CACHE_TTL      fail-open 退路：交易日历不可用（expected=None）时退回旧的 120s
_payload_cache = {}  # ticker -> (timestamp, data)
_cache_lock = threading.Lock()
_CACHE_TTL = 120.0
_CACHE_MAX_AGE = 4 * 3600.0

# 观测计数（v0.45.118）：供 scan_timing 落进 status.json。
# 2026-09-04 实测 29 只标的抓了 83 次全链（2.9×）——上面那句「共享一次下载」
# 因为 TTL(120s) 短于单只标的的流水线(~330s) 从未成立过，而在此之前没人数过。
#   hits     命中缓存、没发请求
#   fetches  真正发出去的 HTTP 请求（含重试，每次 urlopen 计 1）
#   stale    拉回来但 vintage 陈旧、被弃用（不入缓存）
#   failed   重试耗尽 / 返回空链，最终 None
#   evicted  缓存里有但已不新鲜（vintage 翻页 / 超年龄上限），被弃、重抓（v0.45.123）
#   compressed    响应带 `Content-Encoding: gzip`、已解压（v0.45.690；应约等于成功的 fetches）
#   bad_encoding  响应的 Content-Encoding 不认识 ⇒ 不重试、记 failed，alert_manager 报 P2（v0.45.690）；
#                 v0.45.692 起也数 fetch_cboe_bytes（VIX / 指数 CSV / close_correction），那些不计 failed
_payload_stats = {"hits": 0, "fetches": 0, "stale": 0, "failed": 0, "evicted": 0,
                  "compressed": 0, "bad_encoding": 0}


def payload_stats() -> dict:
    """v0.45.234 起多两个键（**标的数**，非次数；定义见 `official_price` 上方注释）：
      price_stale_intraday  收盘后拿到盘中生成的 payload，close 不是官方收盘
      price_unverifiable    payload 无 last_trade_time，上面那条判不了
    """
    with _cache_lock:
        out = dict(_payload_stats)
        out["price_stale_intraday"] = len(_price_vintage_seen["stale_intraday"])
        out["price_unverifiable"] = len(_price_vintage_seen["unverifiable"])
        return out


def reset_payload_stats() -> None:
    with _cache_lock:
        for k in _payload_stats:
            _payload_stats[k] = 0
        for s in _price_vintage_seen.values():
            s.clear()


# 链构造观测（v0.45.190）：供 scan_timing 落进 status.json。
# 回答的问题是「那天这条链把多少近月挡在外面了」——排查「那天的 GEX 为什么是
# 这个数」时，能分辨「链里本来就没有这些合约」与「算错了」。定位同 v0.45.184
# 的 `code_version`：**事后取证**，不是闸门；链构造的正确性由
# `tests/test_select_expiries_dte.py` 守。
#   chains            成功构成的链数（分母）
#   min_cal_dte_max   各链「选中集合里最近的到期日」的**日历** DTE，取其中最大的
#                     ——周五那天它会是 10，一眼看出「最近的合约在 10 天后」
#   near_excluded     被挡在选中集合外、日历 DTE∈[0,7) 的到期日个数
#   near_excluded_oi  ↑ 它们的 OI 之和（**过滤前原始口径**）
#   chosen_oi         选中集合的 OI 之和（同为过滤前原始口径，故与上一行可比）
#   errors            统计本身失败的次数
# ⚠️ `errors` 不是凑数的：没有它，「统计崩了」和「真的一个都没挡掉」都表现为
#    near_excluded==0 ——那正是本仓 MEMORY 记了六次的「失败没传导到下游」。
_chain_stats = {"chains": 0, "min_cal_dte_max": None, "near_excluded": 0,
                "near_excluded_oi": 0.0, "chosen_oi": 0.0, "errors": 0}


def chain_selection_stats() -> dict:
    with _cache_lock:
        return dict(_chain_stats)


def reset_chain_selection_stats() -> None:
    with _cache_lock:
        _chain_stats.update({"chains": 0, "min_cal_dte_max": None, "near_excluded": 0,
                             "near_excluded_oi": 0.0, "chosen_oi": 0.0, "errors": 0})


def _record_chain_selection(by_expiry: Dict[str, dict], chosen: List[str],
                            today: datetime) -> Optional[tuple]:
    """记一条链的到期日选择结果，返回 `(最近日历DTE, 挡掉的近月个数, 挡掉的OI, 选中的OI)`。

    ⚠️ **这里刻意用日历口径**（`.date()` 差），与 `_select_expiries` 内部那套
    少一天的口径不同——本函数要回答的是「人看到的那天，链里最近的合约还有几天
    到期」，那个数必须是日历天，否则观测点自己也会差一天，就复制了要观测的 bug。
    """
    try:
        today_d = today.date()
        chosen_set = set(chosen)
        min_cal = None
        chosen_oi = near_oi = 0.0
        near_n = 0
        for e, bucket in by_expiry.items():
            try:
                d = (datetime.strptime(e, "%Y-%m-%d").date() - today_d).days
            except ValueError:
                continue
            oi = (sum(r["openInterest"] for r in bucket["C"])
                  + sum(r["openInterest"] for r in bucket["P"]))
            if e in chosen_set:
                chosen_oi += oi
                min_cal = d if min_cal is None else min(min_cal, d)
            elif 0 <= d < 7:
                near_n += 1
                near_oi += oi
        with _cache_lock:
            _chain_stats["chains"] += 1
            _chain_stats["near_excluded"] += near_n
            _chain_stats["near_excluded_oi"] += near_oi
            _chain_stats["chosen_oi"] += chosen_oi
            if min_cal is not None:
                cur = _chain_stats["min_cal_dte_max"]
                _chain_stats["min_cal_dte_max"] = (
                    min_cal if cur is None else max(cur, min_cal))
        return min_cal, near_n, near_oi, chosen_oi
    except Exception as exc:  # noqa: BLE001 - 观测代码不得影响主流程
        with _cache_lock:
            _chain_stats["errors"] += 1
        _log.warning("链选择观测失败（不影响扫描）：%s", exc)
        return None

# ── 快照供给器（v0.45.38）：补跑历史交易日时接管全部取数 ──────────
# 装载后本模块四个取数入口一律走快照，**不回落实时抓取** ——
# 补跑的是过去某天，实时抓取会拿到今天的链再贴上那天的日期，
# 与 v0.45.36 拦下的污染同源，只是方向相反。装卸见 cloud_snapshot_loader。
_SNAPSHOT_PROVIDER = None

# ── CBOE CDN 陈旧文件防线（v0.45.39）────────────────────────────────
# CBOE 的 CDN 对某些符号**不重新生成文件**：HTTP 200、字段齐全、看不出异常，
# 但整份 JSON（现价/期权链/IV/OI）停在旧日期。2026-08-26 实测 TMO 卡了
# 44.5 小时（现价是 8/24 收盘），TMUS 滞后约 20 分钟后自愈。
# 历史对账：pheromone.db 877 条可对账样本里 13 条（1.5%）的 price_at_predict
# 精确等于更早某日收盘，2026-07-24 一天中了 8 只。
# 检出后返回 None → data_pipeline 落到 YFinanceSource（降级源 0）拿正确数据。
_ET_TZ = ZoneInfo("America/New_York")
_vintage_stats = {"checked": 0, "stale": 0}


# v0.45.690：请求 gzip。CBOE 的文件不小（2026-10-29 curl 各测一次：SPY 未压缩 5.4MB / 26 秒、
# 压缩 0.7MB / 13 秒；_SPX 12.8MB / 45 秒 → 1.66MB / 15 秒），此前一直在下载未压缩文件。
# urllib 不会替我们解压，`Content-Encoding` 由 `_decode_cboe_body` 处理。
# v0.45.788：加 Referer。2026-11-19 晚起 CBOE 把 `cdn.cboe.com/api/global/delayed_quotes/*` 307 跳到
# `cdn-api.cboe.com`，后者的 Cloudflare 规则对不带 `Referer: https://www.cboe.com/` 的请求一律 403
# （"Sorry, you have been blocked"，代理 / 直连同样；11-20 curl 逐头试过：只换完整浏览器 UA 或只加 Origin 仍 403，
# 加 Referer 即 200）。`us_indices/*_History.csv` 不受影响。urllib 跟随 307 时原样带上请求头，故不改域名。
_CBOE_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip", "Referer": "https://www.cboe.com/"}


class CboeContentEncodingError(RuntimeError):
    """响应的 `Content-Encoding` 既不是 gzip 也不是未压缩（v0.45.690）。

    我们只声明了 gzip，对端回别的编码是对端的事故，不是瞬时故障——重试拿到的还是同一种编码，
    所以 `_fetch_cboe_payload` 不重试、计 `bad_encoding`（经 scan_timing 进 status.json，
    alert_manager `_check_cboe_content_encoding` 报 P2），出口仍是 None（实时路径照常降级）。
    """


def _decode_cboe_body(raw: bytes, encoding: Optional[str]) -> Tuple[bytes, bool]:
    """按 `Content-Encoding` 还原响应体，返回 (原文, 是否解压过)。

    缺省 / 空 / `identity` ⇒ 原样；`gzip`（含 `x-gzip`，大小写、首尾空白不计）⇒ 解压；
    其他一律抛 `CboeContentEncodingError`——**不许**当未压缩原样往下传（那会变成 JSON 解析失败，
    被重试三次后混进网络失败，看不出是编码问题）。
    """
    enc = (encoding or "").strip().lower()
    if enc in ("", "identity"):
        return raw, False
    if enc in ("gzip", "x-gzip"):
        return gzip.decompress(raw), True
    raise CboeContentEncodingError(f"不认识的 Content-Encoding：{encoding!r}")


def _response_encoding(resp) -> Optional[str]:
    """取响应头的 Content-Encoding。真 `HTTPResponse` 一定有 `.headers`；
    测试的假响应（`io.BytesIO` 之类）没有 ⇒ 当未压缩。"""
    headers = getattr(resp, "headers", None)
    return headers.get("Content-Encoding") if headers is not None else None


def fetch_cboe_bytes(url: str, timeout: float) -> bytes:
    """GET 一个 CBOE 地址（cdn.cboe.com 的 CSV / 报价，或 `_CBOE_URL` 期权链）：请求 gzip、按 Content-Encoding 还原，返回原文字节（v0.45.692）。

    给 `_fetch_cboe_payload` 之外的 CBOE 下载用（cboe_vix 的 VIX 历史 CSV / 延迟报价、cboe_fetcher 的
    SKEW / VVIX CSV、close_correction 的收盘印证）。`_fetch_cboe_payload` 自己那份不改走这里——它在 H1
    单元 `price.fields` 的依赖闭包里，换调用会让指纹守卫变红，而行为是一样的。
    不重试、不拿信号量：沿用各调用方原有的重试与 `_CBOE_SEM`。网络错误照原样抛；不认识的编码
    抛 `CboeContentEncodingError`，抛之前在这里计 `bad_encoding`（源头登记 ⇒ 调用方吞了异常也照样
    经 scan_timing 进 alert_manager 的 P2）。
    """
    req = urllib.request.Request(url, headers=dict(_CBOE_HEADERS))
    resp = urllib.request.urlopen(req, timeout=timeout)
    try:
        return _decode_cboe_body(resp.read(), _response_encoding(resp))[0]
    except CboeContentEncodingError:
        with _cache_lock:
            _payload_stats["bad_encoding"] += 1
        raise


class CboeStaleVintageError(RuntimeError):
    """CDN 发的是更早交易日的文件。**只在调用方显式要求时抛**（`on_stale="raise"`）。

    v0.45.91：在此之前，陈旧一律 `return None` —— 和「网络失败 / 403 / 空期权链」
    共用同一个出口，调用方无从分辨。实时路径不在乎（三者都该降级到 yfinance），
    但云端快照在乎：它的补抓 pass 只认「陈旧」这一类，靠 `StaleVintageError`
    分流。信号被压平后那条分支成了死代码，08-28 BILI / 08-31 TMO / 09-01 BILI
    连着三次都以泛化 `RuntimeError: CBOE payload 为空` 落进普通失败，
    一次都没被补抓过。

    `last_trade_time`（v0.45.656）：陈旧文件里 `last_trade_time` 原文，供页面写明「停在哪一刻」；
    构造方没给时为 None。
    """

    def __init__(self, ticker: str, vintage_date: str, expected_date: Optional[str],
                 last_trade_time: Optional[str] = None):
        self.ticker = ticker
        self.vintage_date = vintage_date
        self.expected_date = expected_date
        self.last_trade_time = last_trade_time
        super().__init__(f"CBOE {ticker} 数据陈旧：last_trade={vintage_date}，"
                         f"应为 {expected_date}")


def _expected_vintage_date() -> Optional[str]:
    """本时点**应当**拿到的数据日期（ET 日历日）；无法判定返回 None。

    开盘前拿到上一交易日的收盘天经地义，开盘后就该是今天 —— 所以判据随
    时间变化，分界取 ET 09:30。

    ⚠️ fail-open：交易日历不可用时返回 None，调用方**跳过**校验。
    宁可放过陈旧数据，也不能因为日历挂了把 30 只全打成陈旧、连锁压到
    yfinance 上 —— 7/23 那次限流雪崩就是这么来的。
    """
    return session_date_at(datetime.now(_ET_TZ))


def session_date_at(ts: "datetime") -> Optional[str]:
    """时刻 `ts` 时「数据所属的交易会话」的 ET 日期；日历不可用返回 None。

    与 `_expected_vintage_date` 同一判据（v0.45.238 抽出来供期权快照槽位复用）：
    交易日 09:30 ET 之后是当天，之前（含凌晨、周末、假日）是上一交易日。
    `ts` 必须带时区——naive 值按**本机时区**解释（`datetime.astimezone()` 的语义），
    生产机是太平洋时间，`_snapshot_timestamp` 正是这样写的。
    """
    try:
        from is_trading_day import is_trading_day
        now = ts.astimezone(_ET_TZ)
        today = now.date()
        if is_trading_day(today)[0] and now.time() >= _ET_OPEN:
            return today.isoformat()
        d = today - timedelta(days=1)
        for _ in range(10):          # 长假最多跨约 5 天，10 天足够
            if is_trading_day(d)[0]:
                return d.isoformat()
            d -= timedelta(days=1)
    except Exception:  # noqa: BLE001 —— 见上方 fail-open 说明
        _log.debug("交易日历不可用，跳过 CBOE vintage 校验", exc_info=True)
    return None


def _payload_vintage_date(data: dict) -> Optional[str]:
    """payload 的成交日期（ET 日历日，"YYYY-MM-DD"）；缺失或解析不了返回 None。纯函数。"""
    raw = (data or {}).get("last_trade_time")
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt_ = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt_.tzinfo is not None:
        dt_ = dt_.astimezone(_ET_TZ)
    return dt_.strftime("%Y-%m-%d")


def _cache_entry_fresh(entry: tuple, now: float) -> bool:
    """缓存条目此刻还能不能用（v0.45.123，按业务日判）。

    · 交易日历不可用（expected=None）→ fail-open 退回旧的 120s 挂钟规则；
    · payload 没有可解析的 vintage → 同样只能按 120s；
    · 否则：vintage ≥ 应有日期 **且** 年龄 < `_CACHE_MAX_AGE` 才算新鲜。
    """
    ts, data = entry
    age = now - ts
    expected = _expected_vintage_date()
    got = _payload_vintage_date(data)
    if expected is None or got is None:
        return age < _CACHE_TTL
    return got >= expected and age < _CACHE_MAX_AGE


def _payload_stale_vintage(ticker: str, data: dict) -> Optional[tuple]:
    """陈旧则返回 `(实际日期, 应有日期)`，否则 None。判不了返回 None（fail-open）。

    统计与告警都记在这里，所以每份 payload 只该调用一次
    —— `_payload_is_stale` 是它的布尔外壳，两者别串着调。
    """
    expected = _expected_vintage_date()
    if not expected:
        return None
    got = _payload_vintage_date(data)
    if got is None:
        return None
    _vintage_stats["checked"] += 1
    if got >= expected:
        return None
    _vintage_stats["stale"] += 1
    _log.warning("CBOE %s 数据陈旧：last_trade=%s，应为 %s —— 弃用本源，交由降级链",
                 ticker, got, expected)
    c, st = _vintage_stats["checked"], _vintage_stats["stale"]
    if c >= 8 and st / c > 0.5:
        _log.error("CBOE vintage 陈旧率 %d/%d >50%% —— 疑似校验口径错误或 CBOE "
                   "大面积故障，请核对；此刻全部标的正在落到 yfinance", st, c)
    return got, expected


def _payload_is_stale(ticker: str, data: dict) -> bool:
    """payload 的成交时刻是否早于应有日期。判不了一律返回 False（fail-open）。"""
    return _payload_stale_vintage(ticker, data) is not None


def invalidate_payload_cache(ticker: Optional[str] = None) -> None:
    """清掉进程内 payload 缓存（传 None 清全部）。供陈旧标的稍后重试用。"""
    with _cache_lock:
        if ticker is None:
            _payload_cache.clear()
        else:
            _payload_cache.pop(ticker.upper(), None)


def set_snapshot_provider(fn) -> None:
    """装载/卸载快照供给器。`fn(ticker) -> dict | None`；传 None 卸载。

    刻意放在本模块而不是让调用方各自 monkeypatch：四个消费点
    （options_analyzer ×3、oracle_bee ×1）都是函数内 `from cboe_options import X`，
    在本模块内拦截即全覆盖，调用方一行不用改。
    """
    global _SNAPSHOT_PROVIDER
    _SNAPSHOT_PROVIDER = fn


def _snapshot(ticker: str):
    """返回该标的的快照 dict；未装载供给器时返回 None。"""
    if _SNAPSHOT_PROVIDER is None:
        return None
    try:
        return _SNAPSHOT_PROVIDER(ticker)
    except Exception:  # noqa: BLE001 - 供给器故障不得连累实时路径判断
        _log.exception("快照供给器对 %s 抛错", ticker)
        return None


def _bs_gamma(S: float, K: float, T: float, sigma: float) -> float:
    """Black-Scholes gamma — CBOE gamma 为 0（深 ITM/低流动）时兜底，与 options_analyzer 同公式"""
    # v0.45.462：NaN 的比较恒 False，下面那行挡不住 NaN 的 iv / 价 ⇒ 先判有限
    if not all(math.isfinite(x) for x in (S, K, T, sigma)):
        return 0.0
    if S <= 0 or K <= 0 or T <= 1e-6 or sigma < 0.01:
        return 0.0
    try:
        d1 = (math.log(S / K) + (_BS_RISK_FREE + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
        return math.exp(-0.5 * d1 * d1) / (math.sqrt(2 * math.pi) * S * sigma * math.sqrt(T))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _parse_occ(sym: str) -> Optional[tuple]:
    """OCC 符号 → (expiry 'YYYY-MM-DD', 'C'|'P', strike float)；非法返回 None"""
    m = _OCC.match(sym or "")
    if not m:
        return None
    _tk, yy, mm, dd, cp, strike = m.groups()
    try:
        expiry = f"20{yy}-{mm}-{dd}"
        # 校验是合法日期
        datetime.strptime(expiry, "%Y-%m-%d")
        return expiry, cp, int(strike) / 1000.0
    except ValueError:
        return None


# 非标准 root 的合约（v0.45.755）：形状仍是 OCC（root + YYMMDD + C|P + 8 位行权价），只是 root 带数字——
# CVX1（赫斯并入雪佛龙后的调整合约，2027-01-15 一个到期日 64 个）、B1VDA / B1SLA（11-05 起，疑为 NYSE 二元期权）、
# 拆股后的 AAPL1 一类。⚠️ **只用来给被剔除的合约分类、给告警定性，绝不能拿它放宽 `_OCC`**：`_parse_occ` 返回
# `(expiry, cp, strike)`、丢掉 root，没人校验 root == 标的；放宽 ⇒ CVX1 按 100 股混进 CVX（实际交割物不同），
# B1 二元期权会被当成 NVDA / TSLA 的正股期权。「root 不认数字」是现在唯一挡住它们的东西。
_OCC_ANY_ROOT = re.compile(r"^([A-Z][A-Z0-9]*?)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")
#: 被剔除的非标准 root 合约占全链未平仓超过这个比例 ⇒ WARNING（剔除开始改变口径）；否则每进程每个标的只记一行 INFO
_NONSTD_ROOT_OI_WARN = 0.05
_nonstd_root_noted: set = set()   # 已记过 INFO 的 (标的, root 集合)；与 `_payload_cache` 同用 `_cache_lock`


def _nonstandard_root(sym) -> Optional[str]:
    """`_parse_occ` 失败的符号里，形状仍是 OCC、只是 root 带数字的 ⇒ 返回 root；真畸形 ⇒ None。

    真畸形 = 缺字段 / 行权价不是 8 位 / 日期不合法 / root 全是字母（那样 `_OCC` 本该匹配，失败只能是日期不合法）。
    这些才是「疑格式变更」要找的东西。
    """
    m = _OCC_ANY_ROOT.match(sym) if isinstance(sym, str) else None
    if not m:
        return None
    root, yy, mm, dd = m.group(1), m.group(2), m.group(3), m.group(4)
    if not any(ch.isdigit() for ch in root):
        return None
    try:
        datetime.strptime(f"20{yy}-{mm}-{dd}", "%Y-%m-%d")
    except ValueError:
        return None
    return root


def _report_unparseable(ticker: str, options: list, dropped: list, fmt: str) -> None:
    """被 `_parse_occ` 剔除的合约怎么报（v0.45.755）。剔除行为本身不变，这里只管告警定性。

    此前一律按「丢弃 > 5% ⇒ WARNING 疑格式变更」：CVX 的 64 个 `CVX1` 合约（占未平仓 0.40%）在总合约数低于约 1280 的日子
    天天触发，NVDA / TSLA 的 `B1VDA` / `B1SLA` 也在逼近 5%——都是误报，真有格式回归时反而淹在里面。现在：
      · 真畸形的合约（`_nonstandard_root` 为 None）仍按 5% 的合约个数线报「疑格式变更」，措辞与旧版一致；
      · 非标准 root 的合约另算：占全链未平仓 > `_NONSTD_ROOT_OI_WARN` ⇒ WARNING（剔除已经在改变口径）；
        否则每进程每个 (标的, root 集合) 只记一行 INFO（看得见，但不是格式回归）。
    `fmt` 是旧告警原文，依次填 ticker、真畸形个数、总合约数。
    """
    if not dropped:
        return
    nonstd: Dict[str, list] = {}
    n_malformed = 0
    for o in dropped:
        root = _nonstandard_root(o.get("option") if isinstance(o, dict) else None)
        if root is None:
            n_malformed += 1
            continue
        ent = nonstd.setdefault(root, [0, 0.0])
        ent[0] += 1
        ent[1] += _qs_num(o.get("open_interest")) or 0.0
    if options and n_malformed > len(options) * 0.05:
        _log.warning(fmt, ticker, n_malformed, len(options))
    if not nonstd:
        return
    total_oi = sum((_qs_num(o.get("open_interest")) or 0.0) for o in options if isinstance(o, dict))
    nonstd_oi = sum(v[1] for v in nonstd.values())
    share = nonstd_oi / total_oi if total_oi > 0 else None
    desc = "、".join(f"{r} {v[0]} 个" for r, v in sorted(nonstd.items()))
    if share is not None and share > _NONSTD_ROOT_OI_WARN:
        _log.warning("CBOE %s：非标准 root 合约（%s）占未平仓 %.1f%%（> %.0f%%），已剔除、不进任何视图——口径受影响",
                     ticker, desc, share * 100, _NONSTD_ROOT_OI_WARN * 100)
        return
    key = (ticker, tuple(sorted(nonstd)))
    with _cache_lock:
        first = key not in _nonstd_root_noted
        _nonstd_root_noted.add(key)
    if first:
        _log.info("CBOE %s：非标准 root 合约（%s）占未平仓 %s，已剔除（调整后符号 / 非常规产品，不是格式变更）",
                  ticker, desc, f"{share * 100:.2f}%" if share is not None else "不详")


def _pdt_now() -> datetime:
    """PDT 锚定的 naive datetime。项目硬规则：绝不用裸 datetime.now()——用户本机钟
    可偏移 ~15h（UTC 绝对时间但时区 Asia/Shanghai），裸 now() 会把 DTE 算错 ±1 天、
    误判近月/远月。锚 America/Los_Angeles 得正确美股日期。"""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles")).replace(tzinfo=None)
    except Exception:  # pragma: no cover - zoneinfo 不可用时退裸 now
        return datetime.now()


def _select_expiries(by_expiry: Dict[str, dict], today: datetime, max_expiries: int = 4):
    """镜像 yfinance 路径选到期日。返回 `(选中到期日列表, near_expiry_set)`。

    实际规则（v0.45.188 按实测重写——旧文案写的是「优先 DTE≥7 前 4 + DTE 3-6 前 2」，
    读起来像两桶都会进，与真实行为不符）：

    1. `DTE < 3` 一律排除，任何情况下都拿不到。
    2. `far` = DTE≥7 的前 4 个；`near` = DTE 3-6 的前 2 个。
    3. `chosen = (far + near)[:max_expiries]` —— **`far` 先占满配额**。

    ⚠️ **上面三条里的 DTE 比日历天数少 1 天**（v0.45.190 实测）。`today` 是
    `_pdt_now()`——**带时分秒**的 datetime，而 `datetime.strptime(到期日)` 是当天
    零点，`timedelta.days` 向下取整 ⇒ 只要不在 00:00:00 整跑，每个到期日都少算
    一天。所以 `DTE≥7` 实际要求「**≥8 个日历日**」、`DTE≥3` 实际是「≥4 日历日」。
    2026-09-11（周五）实测：7 个日历日之外的 09-18 标准周权被判成 DTE=6 而落选，
    30/30 只标的的选中集合都因此改变；单修这一处，`DealerGEXAnalyzer` 的
    `total_gex` 有 7/30 只符号翻转、NVDA 量级差 42×（4.01 → 168.64）。
    ⚠️ 这是**锁死在周五**的缺陷：差一天只在「恰好有到期日落在 3 或 7 个日历日」
    时才改变选集，而那一天正好是下周五的标准周权（全周 OI 最大）。按真实到期日
    清单换参照日重算：周五 30/30、周一 6/30、周三 5/30、**周二与周四 0/30**。
    ⚠️ 同文件内已有两处用的是**正确**写法（`…strptime(e).date() - today`，
    `today` 为 `date`）：`_build_quote_set` 与 `fetch_cboe_full_chain_oi`。
    v0.45.188 的 `oracle_bee._near_oi_by_strike` 也是正确的那一族。
    所以本仓现存**两种 DTE 口径**，`_QS_MIN_DTE` 上方那句「与主链一致」
    并不成立——它比主链宽一天。

    ⚠️ `max_expiries=4` 且 `far` 凑满 4 个时，**`near` 一个都进不来**。2026-09-10
    实测当前 30 只标的 `far` 全部 ≥4 ⇒ `near` 分支对整个观察名单恒不生效；它只在
    期权稀疏、远月到期日不足 4 个的标的上才会被用到，所以**不是死代码，是对主力
    名单恒不生效的代码**。

    ⚠️ **不要「照字面把它修好」。** 让 near 真的进来会改变 IV rank / 25Δ skew /
    期限结构 / Dealer GEX 的输入，而这些都流进 `final_score` ⇒ 属口径变更，
    要按 `ic_rerun_readiness._COHORT_HISTORY` 付世代边界的代价（~25 周）。
    要动先读那张表的规则。

    ⚠️ 连带语义：`near_expiry_set` 取的是 DTE∈[3,7) 的到期日（**日历口径是
    [4,8)**，同上一条差一天；2026-09-11 实测 AMZN 该集合为 09-16/09-18，日历
    DTE 5 与 7）。由上一条它通常与 `chosen` **不相交** ⇒ 下游
    `options_analyzer._calc_total_oi` 的「排除近端合约」在这条路径上排除不到
    任何东西（恒等于全量求和，v0.45.190 实测 AMZN 96,705 == 96,705）。
    那不是 bug，但读那段代码时别以为「稳定口径」真的在这里生效了；
    v0.45.190 起该函数在交集为空时会打一行 warning，让「意图从未生效」有落点。

    ⚠️ 「近端 Max Pain」**不要**再从这条链推导：本函数按设计就排除 DTE<7，
    与「近端」二字相反。正确数据源是 `full_chain_oi` 的全到期日矩阵，
    见 `swarm_agents/oracle_bee.py::_calc_max_pain`（v0.45.188）。
    """
    dte_pairs = []
    for e in sorted(by_expiry.keys()):
        try:
            dte = (datetime.strptime(e, "%Y-%m-%d") - today).days
        except ValueError:
            continue
        if dte >= 3:
            dte_pairs.append((e, dte))
    far = [e for e, d in dte_pairs if d >= 7][:4]
    near = [e for e, d in dte_pairs if 3 <= d < 7][:2]
    chosen = (far + near)[:max_expiries] if far else [e for e, _ in dte_pairs[:max_expiries]]
    near_set = {e for e, d in dte_pairs if d < 7}
    return chosen, list(near_set)


# ── Dealer GEX 专用视图（v0.45.197）──────────────────────────────────────
# 为什么不共用主链：那条链的过滤器是为 IV / skew / 期限结构设计的（近月 theta
# 扭曲，剔掉是对的），而 GEX 的需求相反 —— gamma ∝ 1/(S·σ·√T)，峰值就在近月。
#
# ⚠️ **但「加上近月」并不够，这是 2026-09-11 实测推翻的一个前提。**
# 净 GEX 是带符号求和，任何对到期日集合的截断都可能翻转符号，不只是丢近月那一种。
# 26 只标的实测「取最近 K 个到期日捕获的 net GEX 占全链百分比」：
#     K= 4 → 中位 63.9%、**最低 −73.3%**（22/26 只 <90%）
#     K= 8 → 中位 73.6%、最低 −29.8%
#     K=12 → 中位 96.3%、最低  20.6%
#     K=16 → 中位 100.0%、最低 72.3%
#     K=24 → 中位 100.0%、最低 99.4%（0 只 <90%）
# 负百分比 = 部分和与全链**符号相反**。⇒ `total_gex` 只有在全链上才是良定义的量，
# 「近月窗口」是另一个指标（pin gamma），不是这个。下游
# `RegimeWeightAdjuster` 消费的语义也是「做市商整体净 gamma 多还是空」，本就是全书概念。
# v0.45.334 起它是**本视图**进评分的唯一通道（三值 regime → 五维权重偏移）；此前
# `GexRegimeModifier` 还把 ±0.8 直接加进 rule_score（v0.45.197 写本段时漏提），现在只算诊断值、
# 不施加（`queen_distiller` 步骤 4.5，`gex_regime_mod.applied=False`）。
# ⚠️ 但它**不是 GEX 进评分的唯一通道**：OracleBee `options_score` 的 `gex_signal` 读的是
# `options_analyzer.calculate_gamma_exposure` 在主链（`_select_expiries`，≤4 个到期日）上算的
# 净 gamma，不经本视图，v0.45.334 未动。上表「截断可能翻转净 GEX 符号」对那个量同样适用
# （公式不同、未量化，待验证）。
# （v0.45.349 起上面「不是唯一通道」已不成立：Oracle `gex_signal` 恒 1.0，BearBee 读那个量的
# `gex < 0` 地板已删 ⇒ 本视图**就是** GEX 进评分的唯一通道。主链那个量仍照算、落盘、展示
# （Oracle `details.gamma_exposure`、`signal_archive` 的 `options.gamma_exposure`），不再进分；
# 截断的警告对这些读者照样成立——别把它当全书净 GEX。2026-09-27 调查实测：它 < −0.001 的
# 占比在 2026-06-30 换 CBOE 源时从 2.3% 跳到 18.2%。）
#
# 24 与 `fetch_cboe_full_chain_oi` 的 `max_expirations` 同值（实测当日全链到期日数
# 中位 18 / 最大 25）；被上限砍掉的到期日数**记进计数**，别让上限的够不够变成假设。
_GEX_MAX_EXPIRIES = 24

# GEX 视图可得性计数（v0.45.197）。`unavailable` 是这次改动**唯一的代价**：
# 旧实现在 CBOE 不可用时降级 yfinance，而那条 yfinance 路径有同样的截断
# （`options_analyzer.py` 里 `datetime.now()` 的差一天）⇒ 拿到的是构造上就不对的数。
# 照 v0.45.188 `_calc_max_pain` 的先例：**取不到就返回不可得，不回退旧口径** ——
# 回退等于把「没数据」悄悄换成「错数据」。代价可见，才谈得上评估。
# v0.45.362：`snapshot_main_chain` = 快照模式（`--date` 补跑装了快照供给器）下拿到的链。`fetch_cboe_chain` 在快照模式
# 直接返回快照里那条链，**`expiry_selector` 被忽略** ⇒ 那是默认选择器的 ≤4 个到期日主链（`cloud_snapshot_fetch`
# 建快照时的调用），不是全到期日视图。此前它计进 `ok`、DealerGEX 照标 `cboe_full_expiries`。
_gex_view_stats = {"ok": 0, "unavailable": 0, "capped_expiries": 0, "snapshot_main_chain": 0}


def gex_view_stats() -> dict:
    with _cache_lock:
        return dict(_gex_view_stats)


def reset_gex_view_stats() -> None:
    with _cache_lock:
        for k in _gex_view_stats:
            _gex_view_stats[k] = 0


def _select_expiries_for_gex(by_expiry: Dict[str, dict], today: datetime,
                             max_expiries: int = _GEX_MAX_EXPIRIES):
    """GEX 视图的到期日选择：**日历口径**、未到期的全要、按日期升序、上限 max_expiries。

    与 `_select_expiries` 的三处区别，每一处都有理由：
      1. **日历 DTE**（`.date()` 差）—— 主链那套带时分秒的算法恒少一天（见
         `_select_expiries` docstring 的实测）。这里不复制那个 bug。
      2. **不设 DTE 下限** —— 只排除已到期的（DTE<0）。gamma 峰值在近月，
         排除近月正是要修的事。⚠️ 扫描在收盘后跑（编排器时间闸 1330 PT），
         当天到期（DTE=0）的合约已结算，CBOE 通常已从 feed 里撤下；若还在，
         其 OI 会被算进去 —— 这是已知且有意的，因为「今天是否已结算」不该由
         本函数猜（判据在 `_select_expiries` 那条差一天的教训里：别用时刻去推日期）。
      3. **上限 24 而非 4** —— 见上方实测表。

    返回 `(chosen, [])`：第二个值是 `near_expiry_set`，GEX 视图里没有「被排除的
    近月」这个概念，故为空。下游 `_calc_total_oi` 见空集会退化为全量求和（正确）。
    """
    pairs = []
    for e in sorted(by_expiry.keys()):
        try:
            dte = (datetime.strptime(e, "%Y-%m-%d").date() - today.date()).days
        except ValueError:
            continue
        if dte >= 0:
            pairs.append((e, dte))
    chosen = [e for e, _ in pairs[:max_expiries]]
    dropped = len(pairs) - len(chosen)
    if dropped:
        with _cache_lock:
            _gex_view_stats["capped_expiries"] += dropped
    return chosen, []


def fetch_cboe_chain_for_gex(ticker: str, stock_price: float = 0.0,
                             *, timeout: int = 15) -> Optional[Dict]:
    """Dealer GEX 专用期权链：同一份 CBOE payload，全到期日视图。失败返回 None。

    ⚠️ `stock_price` 默认 0 —— 与旧调用方一致，让 ATM 过滤用 CBOE 自己的现价
    （与链同源）。**本次改动只动到期日选择这一件事**，ATM 区间 / 每边 40 strike /
    gamma 取数（CBOE 优先、BS 兜底）全部沿用，免得口径变更掺进多个自变量。
    """
    chain = fetch_cboe_chain(ticker, stock_price, timeout=timeout,
                             max_expiries=_GEX_MAX_EXPIRIES,
                             expiry_selector=_select_expiries_for_gex)
    # v0.45.362：链上标明它是哪个视图（DealerGEX 据此写 `chain_view`，`gex_state` 据此判可得）。
    # 快照模式下这里拿到的是截断主链（见 `_gex_view_stats` 上方注释）——**只改标签与计数，不改返回**：
    # 政体路由照旧用它（改成不可得会改补跑日的分数，要另登边界）。
    view = "snapshot_main_chain" if _SNAPSHOT_PROVIDER is not None else "cboe_full_expiries"
    with _cache_lock:
        _gex_view_stats[("ok" if view == "cboe_full_expiries" else view) if chain else "unavailable"] += 1
    return {**chain, "gex_view": view} if chain else chain


# ── 卖权行权价选择器的原始合约视图（v0.45.333）──────────────────────────
# 同一份 payload 的第三个视图，给 `sell_strike_levels` / `sell_strike_candidates` 用。
# 不能复用 `fetch_cboe_chain` 的成品链，三处口径都与选行权价冲突：
#   · ATM 带宽 [0.3S, 1.7S] + 每边 OI 前 40 档 —— 10–15Δ 的低 OI 远翼正是会被裁掉的那批；
#   · 成品链丢了 delta（选行权价的首要输入）；
#   · 每张合约的 dte 用带时分秒的 today 算（差一天那一族），再被 `max(1, …)` 兜底。
# 本视图：全链原样、纯 date 相减的日历 DTE、数值清洗成「有限值或 None」。
#
# 计数器：每个失败出口一个键，**不折叠**——「CDN 陈旧（等刷新可补）」「vintage 对不上
# （调用方拿旧日期跑今天的链）」「判不了 vintage」是三种性质不同的失败，
# 压成一个 None 就是 v0.45.91 那次事故的形状。
_raw_contracts_stats = {"ok": 0, "snapshot_mode": 0, "stale_vintage": 0, "payload_unavailable": 0,
                        "vintage_mismatch": 0, "vintage_unverifiable": 0, "price_unavailable": 0,
                        "no_parseable_contracts": 0}
# 场次不在进行时，取价用的时钟 = payload vintage 那天的这个钟点（美东）：
# 任何一场（含 13:00 提前收盘日；常规收盘最晚 16:00）都已收完，official_price 走 close 分支，
# 盘中陈旧判据（`_generated_mid_session`）按 payload 那一场算，而不是按「今天」算。
_RAW_SESSION_CLOSED_CLOCK = _dtime(17, 5)


def raw_contracts_stats() -> dict:
    """`fetch_cboe_raw_contracts` 各出口的累计次数（拷贝）。"""
    with _cache_lock:
        return dict(_raw_contracts_stats)


def reset_raw_contracts_stats() -> None:
    with _cache_lock:
        for k in _raw_contracts_stats:
            _raw_contracts_stats[k] = 0


def _raw_fail(key: str, reason: str) -> Tuple[None, str]:
    with _cache_lock:
        _raw_contracts_stats[key] += 1
    return None, reason


def _raw_session_live(vintage: str, now: datetime) -> bool:
    """payload 那一场此刻还在进行吗：vintage 是 now 的美东日期，且 开盘 ≤ now < 那天的收盘。

    收盘时刻取 `is_trading_day.session_close_et`（提前收盘日 13:00）：`is_market_open` 写死 16:00，
    感恩节次日 14:00 ET 会判「盘中」⇒ 当天到期合约以 dte=0 留下、盘后价标 cboe_intraday
    （2026-09-24 最终评审探针实测）。日历不可用退回平日收盘，与 `_generated_mid_session` 同口径。
    `now` 须已换算到美东。
    """
    if vintage != now.date().isoformat() or now.weekday() >= 5:
        return False
    try:
        from is_trading_day import session_close_et
        close_t = session_close_et(now.date())
    except Exception:  # noqa: BLE001 - 与 _generated_mid_session 同口径退回平日收盘
        close_t = _ET_CLOSE
    return _ET_OPEN <= now.time() < close_t


def fetch_cboe_raw_contracts(ticker: str, *, as_of: Optional[str], timeout: int = 15,
                             now_et: Optional[datetime] = None) -> Tuple[Optional[dict], Optional[str]]:
    """CBOE 原始 payload → 逐合约列表（全链、不截断、日历 DTE）。返回 `(结果, None)` 或 `(None, 原因)`。

    零额外网络：走 `_fetch_cboe_payload` 的进程缓存（同标的主链 / GEX 视图已拉过就命中）。
    ⚠️ 例外：本函数用 `on_stale="raise"`，而陈旧 payload **不入缓存** ⇒ 陈旧的那几只票
    会比 `on_stale="none"` 的消费方多发一次请求（它们已经各拉过一次、被弃）。
    只有陈旧票如此，且陈旧本身就是要区分出来的那个原因，值得这一次请求。

    `as_of`：
      · 给了（日报钩子 / CLI）⇒ payload vintage 必须等于它，否则 `vintage_mismatch`。
        防开机补跑 / CLI 带旧日期时把**今天**的链写到旧日期下。
      · None（仅 MCP 现算）⇒ 以 payload vintage 为 as_of。
    `now_et`：本次判定的唯一时钟（场次在不在进行、fetched_at）；缺省取美东此刻，
    带时区的值先换算到美东。

    **场次在不在进行** `session_live = vintage == now 的美东日期 且 09:30 ≤ now < session_close_et(今天)`
    （`_raw_session_live`）。只看 `is_market_open` 不够，它两处都不认交易日历：
      · 工作日休市日（劳动节 2026-09-07 11:00 ET）会判「盘中」，而 payload 是上一交易日（09-04）的
        ⇒ 09-04 已到期的合约以 dte=0 留下、现价取 current_price（盘后价）还标成 cboe_intraday；
      · 收盘写死 16:00：提前收盘日（感恩节次日 2026-11-27 13:00 收）14:00 ET 仍判「盘中」，同一形状
        （两处都是评审探针实测）。
      · session_live ⇒ `official_price(data, now)`（盘中取 current_price）；
      · 否则 ⇒ `official_price(data, vintage 那天 17:05 ET)`：payload 那一场已经收了，按收盘取
        close，`cboe_close` / `cboe_stale_intraday` 标签随之正确。平常收盘后（now 就在 vintage
        当天收盘后）两种时钟给出同一个结果。

    DTE = `date(expiry) − date(as_of)`，**纯 date 相减**（带时分秒的 today 会把
    17:05 ET 时 7 日历日后的到期日算成 6）。丢弃规则，各记一个计数：
      · OCC 符号解析失败            → n_dropped_unparseable
      · dte < 0（已到期残留）        → n_expired_excluded
      · dte == 0 且 not session_live → n_expiring_today_excluded
        那一场收了，当天到期的合约已经结算；按 0.5 天下限算，它的 gamma 约为三日合约的
        2.5 倍，会独占近月视图（next_expiry）。场次进行中它还活着，保留。
        这些合约另放在 `expired_today`（v0.45.883，纯新增、字段与 `contracts` 同形）：它们当天的成交量是真的，
        Alpha Bot 成交榜要数它。**任何算 gamma / 选腿的地方都只读 `contracts`，别把两份并起来**。

    时效字段（v0.45.333 登记前定稿补）：
      · `payload_last_trade_time`：payload 自带的 last_trade_time 原文 —— 报价**真正**是哪一刻的；
      · `fetched_at`：**本函数被调用的时刻**（now），不是下载时刻。命中进程缓存时两者可差到
        `_CACHE_MAX_AGE`（4h），判报价新旧看 payload_last_trade_time，别看它；
      · `iv30`：payload 的 iv30，**百分数**原样透传（同 `select_quote_set` 顶层 iv30）；缺失为 None；
      · `session_live`：上面那个判定的结果，dte==0 去留与取价时钟都由它决定。

    数值清洗：iv ≤ 0 / 非有限 → None；delta / gamma 为 0 或非有限 → None
    （CBOE 对零流动合约给 0，那不是观测值）；oi 缺失 → 0.0；bid/ask 有限值原样、否则 None。
    **不做** ATM 带宽过滤、**不做** 40 档截断、**不调** `_select_expiries_for_gex`
    （它会给 `_gex_view_stats["capped_expiries"]` 计数 ⇒ 一个计数器两个来源）。
    """
    if _SNAPSHOT_PROVIDER is not None:
        # 快照不存原始 options 数组；补跑那天的真实链谁也拿不到，拿今天的冒充比缺失更糟。
        return _raw_fail("snapshot_mode", "snapshot_mode_no_raw_chain")

    try:
        data = _fetch_cboe_payload(ticker, timeout, on_stale="raise")
    except CboeStaleVintageError:
        return _raw_fail("stale_vintage", "stale_vintage")
    if not data or not data.get("options"):
        return _raw_fail("payload_unavailable", "payload_unavailable")

    vintage = _payload_vintage_date(data)
    if vintage is None:
        return _raw_fail("vintage_unverifiable", "vintage_unverifiable")
    if as_of is not None and vintage != as_of:
        return _raw_fail("vintage_mismatch", "vintage_mismatch")
    as_of_eff = as_of if as_of is not None else vintage

    now = now_et if now_et is not None else _et_now()
    if now.tzinfo is not None:
        now = now.astimezone(_ET_TZ)
    session_live = _raw_session_live(vintage, now)

    # 收盘后拿到盘中生成的文件（cboe_stale_intraday）照收：这个价与**同一份**链是同一时刻的，
    # 链内计算（delta / 距离）要的正是它。标签原样记下，要官方收盘价的下游自己认。
    price_clock = now if session_live else datetime.combine(
        date.fromisoformat(vintage), _RAW_SESSION_CLOSED_CLOCK, tzinfo=_ET_TZ)
    S, px_src = official_price(data, price_clock)
    if not S or S <= 0:
        return _raw_fail("price_unavailable", "price_unavailable")

    as_of_date = date.fromisoformat(as_of_eff)
    contracts: List[dict] = []
    expired_today: List[dict] = []
    n_raw = n_unparseable = n_expired = 0
    _dropped_unparseable: list = []
    for o in data.get("options") or []:
        n_raw += 1
        parsed = _parse_occ(o.get("option", "")) if isinstance(o, dict) else None
        if not parsed:
            n_unparseable += 1
            _dropped_unparseable.append(o)
            continue
        expiry, cp, strike = parsed
        dte = (date.fromisoformat(expiry) - as_of_date).days
        if dte < 0:
            n_expired += 1
            continue
        iv = _qs_num(o.get("iv"))
        delta = _qs_num(o.get("delta"))
        gamma = _qs_num(o.get("gamma"))
        oi = _qs_num(o.get("open_interest"))
        (expired_today if dte == 0 and not session_live else contracts).append({
            "symbol": o.get("option"),
            "expiry": expiry,
            "cp": cp,
            "strike": strike,
            "dte": dte,
            "iv": iv if (iv is not None and iv > 0) else None,
            "delta": delta if delta else None,     # 0.0 → None（零流动合约的占位值）
            "gamma": gamma if gamma else None,
            "vega": _qs_num(o.get("vega")),
            "theta": _qs_num(o.get("theta")),
            "theo": _qs_num(o.get("theo")),
            "oi": oi if oi is not None else 0.0,
            "volume": _qs_num(o.get("volume")),
            "bid": _qs_num(o.get("bid")),
            "ask": _qs_num(o.get("ask")),
            "last_trade_time": o.get("last_trade_time"),
        })

    _report_unparseable(ticker, data.get("options") or [], _dropped_unparseable,
                        "CBOE %s 原始合约：%d/%d OCC 符号解析失败（疑格式变更）")
    if not contracts:
        return _raw_fail("no_parseable_contracts", "no_parseable_contracts")

    with _cache_lock:
        _raw_contracts_stats["ok"] += 1
    return {
        "ticker": ticker,
        "as_of": as_of_eff,
        "vintage_date": vintage,
        "underlying_price": S,
        "underlying_price_source": px_src,
        "session_live": session_live,
        "fetched_at": now.isoformat(),               # 调用时刻，不是下载时刻（见 docstring）
        "payload_last_trade_time": data.get("last_trade_time"),
        "iv30": _qs_num(data.get("iv30")),           # 百分数，原样
        "contracts": contracts,
        "expired_today": expired_today,
        "n_raw": n_raw,
        "n_dropped_unparseable": n_unparseable,
        "n_expired_excluded": n_expired,
        "n_expiring_today_excluded": len(expired_today),
    }, None


def _fetch_cboe_payload(ticker: str, timeout: int, *, retries: int = 3,
                        on_stale: str = "none") -> Optional[dict]:
    """拉取 CBOE 延迟报价 JSON，返回 data 段（含 options / current_price / close）；失败返回 None。

    `on_stale` 决定检出 CDN 陈旧文件时怎么办：
      - `"none"`（默认）→ 返回 None，与网络失败同一个出口。实时路径要的就是这个：
        三种失败都该降级到 yfinance，分辨它们没有意义。
      - `"raise"` → 抛 `CboeStaleVintageError`。云端快照要的是这个：它必须把
        「陈旧」（等 CDN 刷新就能补回）和「真失败」（补也白补）分开处理。
        默认值保持 `"none"`，实时路径行为逐字节不变。

    串行化（`_CBOE_SEM` 限 1）：全进程一次只发一个出站请求，不给 CBOE 的限流器加压
    （⚠️ **不是**因为并发压垮 TLS 栈——那条归因 2026-08-25 已证伪，见 http_gate docstring）。
    进程缓存：同标的主链+全链共享一次下载。重试退避：瞬时网络故障错开即恢复。
    """
    if on_stale not in ("none", "raise"):
        # 拼错就静默退回旧行为 = 这次事故的同一形态，宁可当场炸。
        raise ValueError(f"on_stale 只接受 'none' / 'raise'，收到 {on_stale!r}")

    # 快照模式不做 vintage 校验：补跑的快照在**落盘时**已经验过一次
    # （cloud_snapshot_fetch 拒绝陈旧才写文件），这里再验一次会拿今天的
    # 日历去判那天的数据。`on_stale` 在这条路径上无意义。
    if _SNAPSHOT_PROVIDER is not None:
        snap = _snapshot(ticker)
        if not snap:
            return None
        # 合成最小 payload：快照不存原始 options 数组（体积 10 倍），
        # 但快照模式下三个解析函数都短路了，没人会去读它。
        return {"current_price": snap.get("price_at_fetch"),
                "close": snap.get("price_at_fetch"),
                "last_trade_time": snap.get("last_trade_time_et"),
                "prev_day_close": snap.get("prev_day_close"),
                "_from_snapshot": True}

    key = ticker.upper()
    now = time.time()
    with _cache_lock:
        hit = _payload_cache.get(key)
        if hit:
            if _cache_entry_fresh(hit, now):
                _payload_stats["hits"] += 1
                return hit[1]
            # vintage 翻页或超年龄：弃掉再抓，别让旧数据靠 dict 里的存在感续命
            _payload_cache.pop(key, None)
            _payload_stats["evicted"] += 1

    url = _CBOE_URL.format(_cboe_symbol(key))
    last_err = None
    for attempt in range(retries):
        try:
            with _cache_lock:
                _payload_stats["fetches"] += 1
            with _CBOE_SEM:  # 串行化：不给对端限流器加压（非 TLS 栈原因，见 http_gate）
                req = urllib.request.Request(url, headers=dict(_CBOE_HEADERS))
                resp = urllib.request.urlopen(req, timeout=timeout)
                raw = resp.read()
            raw, compressed = _decode_cboe_body(raw, _response_encoding(resp))
            if compressed:
                with _cache_lock:
                    _payload_stats["compressed"] += 1
            data = (json.loads(raw) or {}).get("data") or {}
            if not data.get("options"):
                _log.warning("CBOE %s 返回空期权链", ticker)
                with _cache_lock:
                    _payload_stats["failed"] += 1
                return None
            # v0.45.39：陈旧 CDN 文件在此拦下。**不写缓存** ——
            # 写了就等于把陈旧数据在进程内又保鲜 120 秒。
            stale = _payload_stale_vintage(ticker, data)
            if stale is not None:
                with _cache_lock:
                    _payload_stats["stale"] += 1
                if on_stale == "raise":
                    raise CboeStaleVintageError(ticker, stale[0], stale[1], data.get("last_trade_time"))
                return None
            with _cache_lock:
                _payload_cache[key] = (now, data)
            return data
        except CboeStaleVintageError:
            # 必须先于下面的兜底 except 捕获，否则会被当成网络故障吞掉、
            # 白白重试 3 次、最后仍旧 return None —— 那等于这个参数没写。
            # 重试本身也无意义：同一份 CDN 文件，再拉几次还是同一天的。
            raise
        except CboeContentEncodingError as e:
            # 同样必须先于兜底 except：编码不对不是瞬时故障，重试白费，且要单独计数才看得出是它。
            _log.error("CBOE 拉取 %s：%s（不重试；counters.cboe.bad_encoding）", ticker, e)
            with _cache_lock:
                _payload_stats["bad_encoding"] += 1
                _payload_stats["failed"] += 1
            return None
        except Exception as e:  # 网络/SSL/解析失败 → 退避重试
            last_err = e
            if attempt < retries - 1:
                time.sleep(0.7 * (attempt + 1))
    _log.warning("CBOE 拉取 %s 失败（重试 %d 次耗尽）：%s", ticker, retries, last_err)
    with _cache_lock:
        _payload_stats["failed"] += 1
    return None



# ────────────────────────────────────────────────────────────────────────────
# 官方收盘价 vs 盘后价（v0.45.46）
# ────────────────────────────────────────────────────────────────────────────
# CBOE payload 同时给 `current_price` 与 `close`，含义完全不同：
#   current_price —— **最近一笔成交**。收盘后它是**盘后价**（延长时段到 20:00 ET）
#   close         —— 该交易日的**官方收盘价**
#
# 全部定时扫描都在 14:00 PDT（= 17:00 ET）跑，即收盘之后、盘后时段之内。
# 旧代码三处一律 `current_price or close`，于是记录的一直是**盘后价**。
#
# 2026-08-26 实测（CBOE 实拉，对照 yfinance 官方收盘）：
#   CRM   current_price=232.3187  close=205.62  ← 当日财报，盘后 +12.98%
#   NVDA  current_price=219.53    close=209.66  ← 盘后 +4.71%
#   MSFT  current_price=495.94    close=496.37  ← 盘后 −0.09%
# 三只的 `close` 与 yfinance 官方收盘**逐分不差**。
#
# 这个偏差不是小数点问题：`price_at_predict` 是所有收益计算的**入场价**
# （backtester / dynamic_exit_backtest / ic_diagnostics）。用盘后价当入场价，
# 等于假设能在财报公布后、以盘后价成交——收益全错。
#
# 判据：**盘中用 current_price，收盘后用 close，绝不在收盘后用 current_price。**
_ET_OPEN = _dtime(9, 30)
_ET_CLOSE = _dtime(16, 0)


def _et_now() -> "datetime":
    """当前美东时间。

    v0.45.41 合并时改用 `ZoneInfo`：原实现是自述的「粗略 DST 近似」
    （`-4 if 3 <= month <= 11 else -5`），而 2026 年夏令时 3/8 起、11/1 止 ——
    3/1–3/7 与 11/2–11/30 共约 37 天会算早一小时。后果正是 v0.45.46 要修的
    那一类：真实 08:30 ET（盘前）被算成 09:30 → `is_market_open` 判为盘中
    → 取 `current_price`（盘前价）而不是 `close`。
    """
    return datetime.now(_ET_TZ)


def is_market_open(now_et: "Optional[datetime]" = None) -> bool:
    """美股常规时段（09:30–16:00 ET 工作日）。不含盘前/盘后。"""
    et = now_et or _et_now()
    return et.weekday() < 5 and _ET_OPEN <= et.time() < _ET_CLOSE


# ────────────────────────────────────────────────────────────────────────────
# 同日盘中陈旧 payload（v0.45.234）
# ────────────────────────────────────────────────────────────────────────────
# 上面两道防线的粒度都差一级：v0.45.39 的 vintage 只比**日期**，official_price
# 只看**本机钟**判收没收盘。CDN 发一份「今天 12:10 ET 生成」的文件，到 17:00 ET
# 扫描时两道都放行 —— 日期是今天、钟说已收盘 —— 于是 `close` 被当官方收盘取走。
# 但盘中生成的 payload 里 `close` 就是**那一刻的最新成交**，不是收盘价。
#
# 2026-09-10/11 实测（快照价 vs 官方收盘，再用 yfinance 1m K 线找该价最后成交时刻）：
#   T     09-11  26.225   vs 26.06   最后一次成交在 12:10 ET
#   TMUS  09-10  175.18   vs 177.16  12:07 ET
#   ABBV  09-10  252.45   vs 255.00  14:00 ET
#   VKTX  09-11  32.3441  vs 31.98   14:36 ET（四位小数 = 盘中 sub-penny 成交）
# 08-27~09-11 下午快照 185 份里 33 份偏离 >0.05%、12 份 >0.5%，
# 且 `quote_set.underlying_price_source` 全标着 "cboe_close"。
#
# 判据：**该交易日已收盘 ⇒ payload 的 last_trade_time 必须贴着收盘**。
# 2026-09-14 盘前实拉 30/30 只（上一场已收完）：last_trade_time 全在 15:59:56~16:00:00。
# 容差 60 秒 —— 最冷的票也留了 56 秒余量；而 CBOE 延迟报价本身滞后约 15 分钟，
# 16:05 生成的文件 last_trade 在 15:50，那份的 close 就是 15:50 的价，同样该拦。
_STALE_INTRADAY_TOL = timedelta(seconds=60)
STALE_INTRADAY_SOURCE = "cboe_stale_intraday"
# 观测（进 payload_stats → scan_timing → status.json）。按 symbol 去重：
# official_price 对同一份 payload 会被链 / 报价集 / 数据管道各调一次，计次会虚高。
_price_vintage_seen = {"stale_intraday": set(), "unverifiable": set()}


def _payload_last_trade_et(payload: dict) -> "Optional[datetime]":
    """payload 的 last_trade_time → 美东**朴素** datetime；缺失或解析不了返回 None。"""
    raw = (payload or {}).get("last_trade_time")
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt_ = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt_.tzinfo is not None:
        dt_ = dt_.astimezone(_ET_TZ).replace(tzinfo=None)
    return dt_


def _generated_mid_session(last_trade: datetime, now_et: "Optional[datetime]") -> bool:
    """last_trade 所在那场**已收盘**，而 payload 的最后成交离收盘超过容差 ⇒ True。

    那场还没收（盘中）⇒ False：盘中数据本来就滞后，不归本函数管。
    """
    try:
        from is_trading_day import session_close_et
        close_t = session_close_et(last_trade.date())
    except Exception:  # noqa: BLE001 - 日历不可用退回平日收盘，与 is_market_open 同口径
        close_t = _ET_CLOSE
    now = now_et or _et_now()
    if now.tzinfo is not None:
        now = now.astimezone(_ET_TZ).replace(tzinfo=None)
    session_end = datetime.combine(last_trade.date(), close_t)
    return now >= session_end and last_trade < session_end - _STALE_INTRADAY_TOL


# ────────────────────────────────────────────────────────────────────────────
# 「这个价是哪一场的官方收盘」—— 给不经 official_price 的消费者（v0.45.243）
# ────────────────────────────────────────────────────────────────────────────
# official_price 回答「此刻该取哪个字段」，要的是**此刻**的价。另有两类消费者
# 要的是**某一场的官方收盘**、且拿到的 payload 不是此刻抓的：
#   - 补跑兜底读云端快照的 price_at_fetch（data_pipeline._fetch_historical_stock_data）
#   - close_correction 的 CBOE 交叉印证
# 它们各自推断归属时栽过（前者不看、后者按 CDN timestamp 推，盘中文件被归到上一场）。
# 判据只在这里写一份，复用上面的 _generated_mid_session，不另起一条规则。
#
#   CLOSE_OFFICIAL        close = last_trade 那一场的官方收盘
#   CLOSE_SESSION_OPEN    那一场还没收（盘中文件）⇒ close 就是实时成交价（2026-09-14 10:55 ET
#                         实拉：T close 26.2299 = current_price；NVDA close 210.47 ≠ 09-11 收盘 218.29）
#   CLOSE_STALE_INTRADAY  那一场已收，但文件是盘中生成的
#   CLOSE_UNVERIFIABLE    无 last_trade_time，判不了
CLOSE_OFFICIAL = "official"
CLOSE_SESSION_OPEN = "session_open"
CLOSE_STALE_INTRADAY = "stale_intraday"
CLOSE_UNVERIFIABLE = "unverifiable"


def close_verdict(payload: dict, now_et: "Optional[datetime]" = None) -> "Tuple[str, Optional[date]]":
    """payload 的 `close` 是不是官方收盘、属于哪一场 → `(verdict, 场次日期 | None)`。

    `now_et` 是「这份 payload 是什么时候拿到的」——云端快照传 `fetched_at_utc`，
    不传就是本机此刻。只有 CLOSE_OFFICIAL 带日期。
    """
    last_trade = _payload_last_trade_et(payload)
    if last_trade is None:
        return CLOSE_UNVERIFIABLE, None
    if _generated_mid_session(last_trade, now_et):
        return CLOSE_STALE_INTRADAY, None
    # 没被判陈旧只有两种可能：已收盘且贴着收盘，或那一场还没收。
    # 用「贴着收盘」来分——比再算一遍 now 与收盘时刻少一条口径。
    try:
        from is_trading_day import session_close_et
        close_t = session_close_et(last_trade.date())
    except Exception:  # noqa: BLE001 - 与 _generated_mid_session 同口径退回平日收盘
        close_t = _ET_CLOSE
    session_end = datetime.combine(last_trade.date(), close_t)
    now = now_et or _et_now()
    if now.tzinfo is not None:
        now = now.astimezone(_ET_TZ).replace(tzinfo=None)
    if now < session_end:
        return CLOSE_SESSION_OPEN, None
    return CLOSE_OFFICIAL, last_trade.date()


def prev_close_session(payload: dict) -> "Optional[Tuple[date, float]]":
    """payload 的 `prev_day_close` → `(它所属的交易日, 价)`；判不了返回 None。

    归属 = `last_trade_time` 那一场的**前一个交易日**。与 `close` 不同，这个字段
    **不随盘中文件陈旧而错**：云端快照 290 份（2026-08-28~09-11，含 71 份盘中陈旧）
    对 yfinance 官方收盘 289 份 ≤0.01%、1 份 <0.05%（BILI 16.76 vs 16.765，舍入）。
    盘中实拉（2026-09-14 10:55 ET）同样成立：T 26.06、NVDA 218.29 = 09-11 收盘。
    """
    last_trade = _payload_last_trade_et(payload)
    if last_trade is None:
        return None
    try:
        px = float((payload or {}).get("prev_day_close"))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(px) and px > 0):
        return None
    try:
        from is_trading_day import is_trading_day
        d = last_trade.date() - timedelta(days=1)
        for _ in range(10):          # 长假最多跨约 5 天
            if is_trading_day(d)[0]:
                return d, px
            d -= timedelta(days=1)
    except Exception:  # noqa: BLE001 - 日历不可用 ⇒ 归属推不出，不猜
        _log.debug("交易日历不可用，prev_day_close 归属判不了", exc_info=True)
    return None


def official_price(payload: dict, now_et: "Optional[datetime]" = None) -> Tuple[float, str]:
    """从 CBOE payload 取「该用的」股价。

    Returns
    -------
    (price, source)  source ∈ {"cboe_intraday", "cboe_close", "cboe_stale_intraday", "unavailable"}
        盘中   → current_price（实时成交价才是此刻的真实价格）
        收盘后 → close（官方收盘价）；**不回退到 current_price**，
                 那是盘后价，回退等于把这个 bug 原样放回来。
        收盘后但 payload 是盘中生成的（v0.45.234）→ close 照返回，标签改为
                 "cboe_stale_intraday"：这个价与**同一份**期权链是同一时刻的，
                 链内计算（ATM 选择 / 报价集）要的正是它；要「官方收盘价」的调用方
                 （data_pipeline 入场价）必须认这个标签自己拒收。
                 last_trade_time 缺失判不了 → 仍标 "cboe_close"（fail-open，同 vintage），
                 但记进 `payload_stats()["price_unverifiable"]`，不是无声放过。
    取不到返回 (0.0, "unavailable") —— 由调用方决定怎么处理，不猜。
    """
    if not isinstance(payload, dict):
        return 0.0, "unavailable"

    def _num(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        # 必须 isfinite：`inf > 0` 为真，只判正数会让 inf 当成合法价格漏过去。
        # Python 的 json.loads 默认接受 `Infinity` 字面量，所以这不是纯理论问题。
        # （NaN 恰好被 `> 0` 挡住，inf 不会 —— 二次检查实测发现。）
        return f if (math.isfinite(f) and f > 0) else None

    if is_market_open(now_et):
        px = _num(payload.get("current_price")) or _num(payload.get("close"))
        return (px, "cboe_intraday") if px else (0.0, "unavailable")

    px = _num(payload.get("close"))
    if not px:
        return 0.0, "unavailable"
    sym = str(payload.get("symbol") or "?")
    last_trade = _payload_last_trade_et(payload)
    if last_trade is None:
        with _cache_lock:
            _price_vintage_seen["unverifiable"].add(sym)
        return px, "cboe_close"
    if _generated_mid_session(last_trade, now_et):
        with _cache_lock:
            first = sym not in _price_vintage_seen["stale_intraday"]
            _price_vintage_seen["stale_intraday"].add(sym)
        if first:
            _log.warning("CBOE %s payload 是盘中生成的（last_trade=%s）但该场已收盘 —— "
                         "close=%.4f 是那一刻的成交价，不是官方收盘价",
                         sym, last_trade.isoformat(), px)
        return px, STALE_INTRADAY_SOURCE
    return px, "cboe_close"


def fetch_cboe_chain(
    ticker: str,
    stock_price: float = 0.0,
    *,
    timeout: int = 15,
    max_expiries: int = 4,
    expiry_selector=None,
) -> Optional[Dict]:
    """拉取并解析 CBOE 期权链 → options_analyzer 兼容 result dict；任何失败返回 None。

    `expiry_selector`（v0.45.197）：到期日选择器，签名同 `_select_expiries`
    （`(by_expiry, today, max_expiries) -> (chosen, near_set)`）。**默认 None ⇒
    走 `_select_expiries`，行为逐字节不变。** 存在的理由是同一份 payload 要给
    口径需求相反的两类消费者各出一个视图：

      · IV rank / 25Δ skew / 期限结构 —— 近月 theta 扭曲，**该剔近月**（默认选择器）
      · Dealer GEX —— gamma ∝ 1/√T 且净 GEX 只在全链上良定义，**该全要**
        （`fetch_cboe_chain_for_gex`）

    先例是 v0.45.188 的 `oracle_bee._calc_max_pain` 改走 `full_chain_oi`：
    **同一份 payload 的第二个视图，零额外网络调用**（`_fetch_cboe_payload`
    有 4h 进程缓存，Step 2 约 30–55 分钟 ⇒ 同标的第二次取链必然命中）。
    """
    if _SNAPSHOT_PROVIDER is not None:
        snap = _snapshot(ticker) or {}
        chain = snap.get("chain")
        # v0.45.497：标上「这条链来自云端快照、属于哪一场」。analyze 据此把 IV 观测记到那一场、
        # 快照标签写 cloud_snapshot——否则次日开盘后补跑，目标日的链会被当成「运行时现拉」
        # （IV 索引记到今天名下、`_options_as_of_mismatch` 写反）。浅拷贝：不改供给器缓存里的原件。
        if isinstance(chain, dict):
            chain = {**chain, "_from_snapshot": True, "_snapshot_vintage": snap.get("vintage_date")}
        return chain

    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return None
    options = data["options"]

    # 现价：优先入参 → 按交易时段选 CBOE 字段（见 official_price 的长注释）
    _payload_px, _payload_px_src = official_price(data)
    S = float(stock_price or 0.0) or _payload_px

    # ── 解析全部合约，按到期日分组 ─────────────────────────────
    # CBOE 每合约 iv 已是小数（实测 ATM ~0.18-0.34，与 yfinance impliedVolatility 同尺度），
    # 直接用；深 ITM/低流动合约 iv=0 由下方 BS gamma 兜底。不做百分数/小数启发式检测，
    # 避免对高 IV 标的（biotech 催化剂期 >300%）误判压缩。
    by_expiry: Dict[str, dict] = {}
    dropped: list = []
    for o in options:
        parsed = _parse_occ(o.get("option", ""))
        if not parsed:
            dropped.append(o)
            continue
        expiry, cp, strike = parsed
        bucket = by_expiry.setdefault(expiry, {"C": [], "P": []})
        bucket[cp].append({
            "strike": strike,
            "openInterest": float(o.get("open_interest") or 0.0),
            "impliedVolatility": float(o.get("iv") or 0.0),
            "_cboe_gamma": float(o.get("gamma") or 0.0),
            "bid": float(o.get("bid") or 0.0),
            "ask": float(o.get("ask") or 0.0),
            "volume": float(o.get("volume") or 0.0),
            "lastPrice": float(o.get("last_trade_price") or 0.0),
            "contractSymbol": o.get("option", ""),
        })

    # 解析丢弃率告警：CBOE 格式变更会令 OCC 正则失配，静默跳过在多标的批量里不可见 → 真畸形的合约 > 5% 时告警，
    # 及时暴露格式回归。调整后 / 非标准 root 的合约（CVX1、B1VDA、拆股 AAPL1）不算格式变更，另报（v0.45.755，见 `_report_unparseable`）
    _report_unparseable(ticker, options, dropped, "CBOE %s：%d/%d 合约 OCC 符号解析失败（疑格式变更）")

    if not by_expiry:
        _log.warning("CBOE %s 无可解析合约", ticker)
        return None

    today = _pdt_now()
    _select = expiry_selector or _select_expiries
    expirations, near_expiry_set = _select(by_expiry, today, max_expiries)
    if not expirations:
        return None

    # 观测（v0.45.190）：这条链把多少近月挡在外面了。见 `_record_chain_selection`。
    _sel_obs = _record_chain_selection(by_expiry, expirations, today)

    def _finalize_side(rows: List[dict], expiry: str) -> List[dict]:
        """单到期日单边：ATM 过滤 → 40-cap → DTE/gamma 注入。"""
        # ATM 过滤（与 yfinance 路径一致，仅当有现价时）
        if S > 0:
            rows = [r for r in rows if _ATM_LO * S <= r["strike"] <= _ATM_HI * S]
        # 每边最多 40 strike（按 OI 降序）
        rows = sorted(rows, key=lambda r: r["openInterest"], reverse=True)[:_MAX_STRIKES_PER_SIDE]
        try:
            dte = max(1, (datetime.strptime(expiry, "%Y-%m-%d") - today).days)
        except ValueError:
            dte = 30
        for r in rows:
            r["expiry"] = expiry
            r["dte"] = dte
            # gamma：优先 CBOE，缺失（0）时 BS 兜底
            g = r.pop("_cboe_gamma", 0.0)
            # v0.45.462：非有限的 gamma 与 0 同义（CBOE 用 0 表示缺），走同一个 BS 兜底，不让 NaN 进 GEX 求和
            if not g or not math.isfinite(g):
                T = max(dte, 0.5) / 365.0
                g = _bs_gamma(S, r["strike"], T, r["impliedVolatility"])
            r["gamma"] = g
        return rows

    calls: List[dict] = []
    puts: List[dict] = []
    for e in expirations:
        b = by_expiry.get(e, {"C": [], "P": []})
        calls.extend(_finalize_side(list(b["C"]), e))
        puts.extend(_finalize_side(list(b["P"]), e))

    if not calls and not puts:
        return None

    # DTE 加权（1/sqrt(DTE) 归一化，与 yfinance 路径一致），跨整个 calls/puts
    def _apply_dte_weight(rows: List[dict]):
        if not rows:
            return
        raw_w = [1.0 / (r["dte"] ** 0.5) for r in rows]
        max_w = max(raw_w) if raw_w else 1.0
        for r, w in zip(rows, raw_w):
            r["dte_weight"] = w / max_w

    _apply_dte_weight(calls)
    _apply_dte_weight(puts)

    total_oi = sum(r["openInterest"] for r in calls) + sum(r["openInterest"] for r in puts)
    # 观测后缀（v0.45.190）：`?` 表示统计本身失败了，**不是** 0 ——
    # 把「没测出来」印成 0 就是这一行想防的事。
    if _sel_obs is None:
        _sel_suffix = "，最近到期 ? 日历日，挡掉近月 ? 个（观测失败）"
    else:
        _min_cal, _near_n, _near_oi, _chosen_oi = _sel_obs
        _denom = _near_oi + _chosen_oi
        _pct = (_near_oi / _denom * 100) if _denom > 0 else 0.0
        _sel_suffix = (f"，最近到期 {_min_cal} 日历日，挡掉近月 {_near_n} 个"
                       f"（原始 OI 占 {_pct:.0f}%）")
    _log.info(
        "CBOE %s 期权链：%d 到期日，%d calls + %d puts，总 OI %s，现价 $%.2f%s",
        ticker, len(expirations), len(calls), len(puts), f"{int(total_oi):,}", S,
        _sel_suffix,
    )

    return {
        "ticker": ticker,
        "timestamp": _pdt_now().isoformat(),
        "calls": calls,
        "puts": puts,
        "expirations": expirations,
        "near_expiry_set": near_expiry_set,
        "_source": "cboe",  # 数据来源标记，供下游/调试识别
        # v0.45.462：同一份 payload 的标的价（与上面的报价同一时刻），**不管调用方给没给价**都如实带出。
        # options_analyzer.analyze 调用方取不到现价时用它，不再拿行权价中位数 / 145.0 冒充现价
        # （那两个假价被写进快照、又被价格索引当成「自己的观测」读走）。取不到 ⇒ None，不猜。
        "underlying_price": _payload_px or None,
        "underlying_price_source": _payload_px_src,
    }


def fetch_cboe_full_chain_oi(
    ticker: str,
    stock_price: float,
    max_expirations: int = 24,
    *,
    timeout: int = 15,
) -> Optional[Dict]:
    """全链 OI 聚合（供 options_analyzer._fetch_full_chain_oi 限流兜底）。

    返回与该方法 yfinance 路径相同的中间结构，复用其 Max Pain / OI 墙计算（零重复）：
        {call_oi:{strike:oi}, put_oi:{strike:oi},
         call_exp_oi:{strike:{exp:oi}}, put_exp_oi:{strike:{exp:oi}},
         expiry_breakdown:[{expiry,call_oi,put_oi,total}], used_exps:int}
    行权价过滤区间 [0.60×S, 1.45×S]，与 yfinance 路径一致。失败返回 None。
    """
    # 钩子放在 stock_price 守卫之前：快照里的 OI 是当日用有效价算好的，
    # 此刻传进来的 stock_price 是不是 0 与它无关。
    if _SNAPSHOT_PROVIDER is not None:
        return (_snapshot(ticker) or {}).get("full_chain_oi")

    if not stock_price or stock_price <= 0:
        return None
    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return None
    lo, hi = stock_price * 0.60, stock_price * 1.45

    # 按到期日分组（仅 strike + OI，过滤价格区间 + 正 OI）
    by_exp: Dict[str, Dict[str, Dict[float, int]]] = {}
    for o in data["options"]:
        parsed = _parse_occ(o.get("option", ""))
        if not parsed:
            continue
        expiry, cp, strike = parsed
        if not (lo <= strike <= hi):
            continue
        oi = int(o.get("open_interest") or 0)
        if oi <= 0:
            continue
        b = by_exp.setdefault(expiry, {"C": {}, "P": {}})
        b[cp][strike] = b[cp].get(strike, 0) + oi

    if not by_exp:
        return None

    call_oi: Dict[float, int] = {}
    put_oi: Dict[float, int] = {}
    call_exp_oi: Dict[float, Dict[str, int]] = {}
    put_exp_oi: Dict[float, Dict[str, int]] = {}
    expiry_breakdown: List[dict] = []
    used = 0
    for exp in sorted(by_exp.keys())[:max_expirations]:
        b = by_exp[exp]
        c_sum, p_sum = sum(b["C"].values()), sum(b["P"].values())
        expiry_breakdown.append({"expiry": exp, "call_oi": c_sum, "put_oi": p_sum, "total": c_sum + p_sum})
        for s, oi in b["C"].items():
            call_oi[s] = call_oi.get(s, 0) + oi
            d = call_exp_oi.setdefault(s, {})
            d[exp] = d.get(exp, 0) + oi
        for s, oi in b["P"].items():
            put_oi[s] = put_oi.get(s, 0) + oi
            d = put_exp_oi.setdefault(s, {})
            d[exp] = d.get(exp, 0) + oi
        used += 1

    if not call_oi and not put_oi:
        return None
    _log.info("CBOE %s 全链 OI 聚合：%d 到期日，总 OI %s",
              ticker, used, f"{sum(call_oi.values()) + sum(put_oi.values()):,}")
    return {
        "call_oi": call_oi, "put_oi": put_oi,
        "call_exp_oi": call_exp_oi, "put_exp_oi": put_exp_oi,
        "expiry_breakdown": expiry_breakdown, "used_exps": used,
    }


# ── v0.45.819：不按行权价过滤的近端 P/C（只展示，不进评分）──────────────────────
# 日报原有两个 P/C 都随现价划行权价窗口：评分用的 `put_call_ratio`（主链 4 个到期日、0.3～1.7×、
# 按 DTE 加权）与全链 P/C（前 24 个到期日、0.6～1.45×）。窗口跟着现价走，暴跌暴涨时 OI 一张不动
# 读数也会跳（v0.45.798 实测 NVDA 1.21 → 1.70）。这里给一个不划窗口的读数：
#   · 到期日：距**这份数据所属交易日**（payload 的成交日期）1～45 个日历日的**全部**到期日；
#     当天到期的不算——扫描在收盘后跑，那批合约已经没了（11-20 NVDA 当天到期的 put 约 74.5 万张）。
#   · 行权价：不过滤；OI 直接相加，不加权。
# 与卦象 dashboard（market-hexagram）口径的唯一差别是不含当天到期的合约。
PC_NEAR_WINDOW_DAYS = 45


def pc_near_unfiltered(options: List[dict], base: date,
                       window_days: int = PC_NEAR_WINDOW_DAYS) -> Optional[Dict]:
    """纯函数：CBOE `options` 数组 → 不划行权价窗口的近端 P/C。算不出返回 None。

    算不出 = 窗口内没有到期日，或窗口内 call OI 为 0（比值无定义，不是「中立」，同 v0.45.516）。
    """
    put_oi = call_oi = 0
    bad_oi = 0          # v0.45.820：窗口内 OI 读不成数的合约数，写进结果（不再无声跳过）
    exps = set()
    for o in options or []:
        parsed = _parse_occ(o.get("option", ""))
        if not parsed:
            continue
        expiry, cp, _strike = parsed
        try:
            dte = (date.fromisoformat(expiry) - base).days
        except ValueError:
            continue
        if not (1 <= dte <= window_days):
            continue
        exps.add(expiry)
        try:
            oi = int(o.get("open_interest") or 0)
        except (TypeError, ValueError, OverflowError):   # NaN → ValueError，inf → OverflowError
            bad_oi += 1
            continue
        if oi <= 0:
            continue
        if cp == "C":
            call_oi += oi
        else:
            put_oi += oi
    if not exps or call_oi <= 0:
        return None
    return {
        "ratio": round(put_oi / call_oi, 3),
        "put_oi": put_oi,
        "call_oi": call_oi,
        "expiries": len(exps),
        "bad_oi": bad_oi,
        "window_days": window_days,
        "base_date": base.isoformat(),
        "source": "cboe",
    }


def fetch_cboe_pc_near_unfiltered(ticker: str, *, timeout: int = 15,
                                  window_days: int = PC_NEAR_WINDOW_DAYS) -> Optional[Dict]:
    """不划行权价窗口的近端 P/C（见 `pc_near_unfiltered`）。失败 / 陈旧 / 算不出 ⇒ None。

    复用 `_fetch_cboe_payload` 的进程缓存：主链 / 全链已拉过时零额外网络开销。
    日期基准取 payload 自己的成交日期（这份 OI 属于哪一场），判不了才退 ET 今天。
    """
    if _SNAPSHOT_PROVIDER is not None:
        return (_snapshot(ticker) or {}).get("pc_near_unfiltered")
    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return None
    vintage = _payload_vintage_date(data)
    base = date.fromisoformat(vintage) if vintage else datetime.now(_ET_TZ).date()
    return pc_near_unfiltered(data.get("options") or [], base, window_days)


def fetch_cboe_iv_term_structure(
    ticker: str,
    stock_price: float,
    *,
    timeout: int = 15,
    max_points: int = 6,
) -> Optional[List[Dict]]:
    """从 CBOE 全链算 ATM IV 期限结构（供 options_analyzer 主源）。

    为什么走 CBOE 而不是 yfinance：yfinance 路径要 1 次 `.options` + 4 次
    `option_chain()` 共 **5 次额外网络往返**，8/24 当天大面积抛 SSLError；
    实测那批 12 只标的有 7 只期限结构 pts=0，页面显示「0.0% / 0.0%」。
    （⚠️ 原注把这些 SSLError 归因于「本机老 SSL 栈」，该归因 2026-08-25 已证伪，
    见 http_gate docstring；但"少发 4 次请求"这个收益与根因无关，照样成立。）
    CBOE 是**一次请求拿全部到期日**，已进 `http_gate` 闸门，
    且 `_fetch_cboe_payload` 有进程缓存——主链已拉过时**零额外网络开销**。

    ATM 容差：`max(4%×S, 1.2×中位行权价间距)`。纯百分比容差对低价股会归零
    （AMC ≈$3 时 ±4% = ±$0.12，而行权价间距 $0.50 → 一个候选都选不到）。

    Returns: [{"expiry": str, "dte": int, "atm_iv": float(%)}, ...] 按 DTE 升序；
             无法计算返回 None（**不是空列表**——空列表会被误读为"算过了，没有"）。
    """
    if _SNAPSHOT_PROVIDER is not None:
        return (_snapshot(ticker) or {}).get("iv_term_structure")

    if not stock_price or stock_price <= 0:
        return None
    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return None

    today = _pdt_now()
    # expiry -> {strike: [iv, ...]}（只用 call，与 yfinance 路径口径一致）
    by_exp: Dict[str, Dict[float, List[float]]] = {}
    for o in data["options"]:
        parsed = _parse_occ(o.get("option", ""))
        if not parsed:
            continue
        expiry, cp, strike = parsed
        if cp != "C":
            continue
        iv = float(o.get("iv") or 0.0)
        # CBOE iv 已是小数；深 ITM/零流动合约 iv=0，上界 2.0 与 yfinance 路径一致
        if not (0.02 < iv < 2.0):
            continue
        by_exp.setdefault(expiry, {}).setdefault(strike, []).append(iv)

    if not by_exp:
        return None

    # 自适应 ATM 容差：用全链行权价间距中位数兜底百分比容差
    all_strikes = sorted({k for m in by_exp.values() for k in m})
    gaps = [b - a for a, b in zip(all_strikes, all_strikes[1:]) if b > a]
    gap_med = statistics.median(gaps) if gaps else 0.0
    atm_tol = max(stock_price * 0.04, gap_med * 1.2)

    points: List[Dict] = []
    for expiry, strike_map in by_exp.items():
        try:
            dte = (datetime.strptime(expiry, "%Y-%m-%d") - today).days
        except ValueError:
            continue
        if not (_TS_MIN_DTE <= dte <= _TS_MAX_DTE):
            continue
        ivs = [iv for k, m in strike_map.items() if abs(k - stock_price) <= atm_tol for iv in m]
        if not ivs:
            continue
        points.append({
            "expiry": expiry,
            "dte": dte,
            "atm_iv": round(statistics.mean(ivs) * 100, 1),
        })

    if len(points) < 2:
        return None

    points.sort(key=lambda p: p["dte"])
    # 按与 yfinance 路径**相同的目标 DTE** 抽点，保证新旧报告的 front/back 口径可比。
    # 直接返回全部到期日会把 5 DTE（theta 扭曲）与 842 DTE（LEAPS）拿来比，
    # 得出的 spread 与历史已发布数值不同源。
    picked: List[Dict] = []
    for tgt in _TS_TARGET_DTE:
        best = min(points, key=lambda p: abs(p["dte"] - tgt))
        if best not in picked:
            picked.append(best)
    picked.sort(key=lambda p: p["dte"])
    return picked[:max_points] if len(picked) >= 2 else None


# ── 四合约报价集（v0.45.99）───────────────────────────────────────────
# 为将来的期权纸面交易腿攒数据：每天在 ~30 DTE 到期日上**持久化四张合约的真实
# 买卖报价**（ATM call / ATM put / 25Δ call / 25Δ put）。当前**没有任何下游消费者**，
# 只落进 options_snapshot；不进评分、不进 IC、不改任何既有字段。
#
# 为什么从**原始 payload** 选而不是从 `fetch_cboe_chain` 的成品链选：
# 成品链每边按 OI 只留 40 个行权价、再套 ATM 带宽过滤，25Δ 的行权价（离 ATM
# 约 1σ）很容易被裁掉；原始 payload 是全链，且 `_fetch_cboe_payload` 有 120s
# 进程缓存——主链刚拉过时**零额外网络开销**。
#
# 诚实降级（项目硬规则）：bid=0 / NaN / ask<bid 的报价 `quote_ok=False`，
# mid 与 spread_pct 置 None；缺 delta 的槽位置 None 并给 reason；任何一步
# 拿不到都返回 `data_available=False` + error 字符串，**不填看起来合理的默认值**。
_QS_MIN_DTE = 7          # 与主链一致：<7 DTE 的合约 theta 扭曲，不作候选
_QS_ROLES = ("atm_call", "atm_put", "c25", "p25")
# v0.45.104：25Δ 候选的最大偏离 |Δ − 0.25|。此前是"取最接近的那张，多远都要"，
# 于是稀疏链（单行权价的 AMC 那类）上 Δ=0.60 的合约照样被贴上 role="c25"、
# quote_ok=True、missing_reasons 里一个字都没有——名字说 25Δ、东西是 ATM 甚至 ITM。
# 0.15 的取法：0.25 与 ATM(≈0.50) 的中点是 0.375，取上界 0.40 保证"仍明显 OTM、
# 不至于滑成第二张 ATM"；对称的下界 0.10 是链上仍普遍有真实双边报价的最远翼。
# 窗口里没有候选是稀疏链的**常态**，诚实给 None + 具体 reason，不贴假标签。
_QS_D25_TOL = 0.15


def _qs_num(v) -> Optional[float]:
    """float 且有限 → float；否则 None。`bool(nan) is True`，所以不能用真值判断。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _quote_set_unavailable(error: str, *, source: str = "cboe",
                           target_dte: int = 30) -> dict:
    """`data_available=False` 的统一形状：contracts 四个键都在、值为 None，
    下游可以无脑 `.get("contracts", {}).get("atm_call")` 而不必先判可用。"""
    return {
        "data_available": False,
        "source": source,
        "error": error,
        "target_dte": target_dte,
        "selected_expiry": None,
        "selected_dte": None,
        "underlying_price": None,
        "underlying_price_source": None,
        "iv30": None,
        "market_open": None,
        "fetched_at": None,
        "contracts": {role: None for role in _QS_ROLES},
        "atm_straddle_mid": None,
        "implied_move_pct": None,
    }


def _qs_contract(row: dict, *, role: str, cp: str, strike: float,
                 expiry: str, dte: int) -> dict:
    """把一行 CBOE 原始合约整理成持久化形状。价格 4dp；报价不合法时 mid/spread 为 None。"""
    bid = _qs_num(row.get("bid"))
    ask = _qs_num(row.get("ask"))
    # quote_ok：双边有限、bid>0、ask>=bid。bid=0 的 mid 是「一半的 ask」，不是市价——
    # 拿它当成交价等于凭空造出一个不存在的对手方。
    quote_ok = bid is not None and ask is not None and bid > 0 and ask >= bid
    mid = round((bid + ask) / 2.0, 4) if quote_ok else None
    spread_pct = round((ask - bid) / mid, 4) if (quote_ok and mid) else None
    return {
        "symbol": row.get("option"),
        "type": cp,
        "role": role,
        "strike": strike,
        "expiry": expiry,
        "dte": dte,
        "bid": round(bid, 4) if bid is not None else None,
        "ask": round(ask, 4) if ask is not None else None,
        "mid": mid,
        "spread_pct": spread_pct,
        # ⚠️ **小数**（0.3286），不是百分数。顶层 quote_set["iv30"] 是**百分数**
        # （32.822）——同票同期两者差 100×，见 select_quote_set docstring。
        # 两种单位都已随快照落盘，谁都不许改，比较前自己乘 100。
        "iv": _qs_num(row.get("iv")),
        "delta": _qs_num(row.get("delta")),
        "gamma": _qs_num(row.get("gamma")),
        "vega": _qs_num(row.get("vega")),
        "theta": _qs_num(row.get("theta")),
        "oi": _qs_num(row.get("open_interest")),
        "volume": _qs_num(row.get("volume")),
        "theo": _qs_num(row.get("theo")),
        "last_trade_time": row.get("last_trade_time"),
        "quote_ok": quote_ok,
    }


def _qs_real(v) -> Optional[float]:
    """`_qs_num` 加一条：布尔值不算数（`float(False)` 是 0.0，一个 `bid: false` 会被读成「买价为 0」）。
    `bid_zero_greeks_usable` 的前身（`portfolio_greeks` / `straddle` 各自的 `_num`）本来就拒布尔，收成一份时不能丢。"""
    return None if isinstance(v, bool) else _qs_num(v)


def bid_zero_greeks_usable(q) -> bool:
    """`quote_ok` 为假、但这张合约的逐合约 Greeks 仍可用的那一类：**bid = 0**（深度虚值腿最常见）、
    ask 有限且 > 0、delta / gamma / vega / theta 与 iv 都有限、iv > 0。`q` 是 `_qs_contract` 整理出的报价 dict。

    iv 缺 / ≤ 0 时 CBOE 给的是全零占位，不是观测值（2026-10-22 实测 T / VZ / AMZN 三条链上 bid = 0 且 ask > 0 的
    578 张里，iv ≤ 0 的 3 张 delta 全是 0）。mid 对这类腿依旧是 None——bid = 0 的「中间价」只是 ask 的一半，不是市价，
    所以 `quote_ok` 本身**不动**（卖权账本 / 跨式入场的 25% 点差口径都建在它上面）；放宽的只是「Greeks 能不能用」。

    **唯一定义**（v0.45.620）：`portfolio_greeks.option_exposures`（对冲账本 Greeks 汇总）与 `alphabot/straddle.py`
    （跨式页的盘中参考与账本视图）共用这一个，不各抄一份。纯函数、不读时钟。"""
    if not isinstance(q, dict):
        return False
    bid, ask = _qs_real(q.get("bid")), _qs_real(q.get("ask"))
    if bid is None or ask is None or bid != 0 or ask <= 0:
        return False
    iv = _qs_real(q.get("iv"))
    return iv is not None and iv > 0 and all(_qs_real(q.get(k)) is not None
                                              for k in ("delta", "gamma", "vega", "theta"))


def _qs_pick_row(rows: List[dict]) -> dict:
    """同 (到期日, 方向, 行权价) 理论上只有一行；万一重复，取 OI 最大的那行。"""
    return max(rows, key=lambda r: _qs_num(r.get("open_interest")) or 0.0)


def select_quote_set(data: dict, S: float, *, target_dte: int = 30,
                     now: Optional[datetime] = None) -> dict:
    """从 CBOE 原始 payload 选出 ~target_dte 到期日上的四张合约（纯函数，可离线测）。

    选法：
      到期日 —— 所有 dte ≥ 7 的候选里取 |dte − target_dte| 最小者，平手取更远的
                （更远的 theta 更平缓，作为纸面持仓更不吃时间）。
      ATM    —— 离 S 最近的行权价，**优先 call/put 两边都有的**行权价；
                ATM call 与 ATM put 同一行权价。
      25Δ    —— call 取 delta 最接近 +0.25、put 取最接近 −0.25；只在 delta
                有限且非零的行里选（CBOE 对零流动合约给 delta=0，那不是观测值）。
                且必须 |Δ − 0.25| ≤ `_QS_D25_TOL`、不得与同侧 ATM 是同一张合约，
                否则该槽位给 None + missing_reasons（见常量处注释）。

    ⚠️ **本 dict 里 "iv" 有两种单位，不要混着算**（v0.45.104 补记，两者都已
    随快照落盘、不得改口径）：
      · 顶层 `iv30` —— **百分数**，CBOE payload 原样透传（NVDA 实测 32.822）。
        `vrp_signal` 的 iv_source_order 与 `iv_raw_observed` 都是这个口径。
      · `contracts[*]["iv"]` —— **小数**，逐合约 Greeks 原样透传（同票同期
        实测 0.3286）。同一标的、同一 tenor，两者差 100×。
      要拿逐合约 IV 与 iv30 比较，先 `contracts[*]["iv"] * 100`。

    `now` 若给了，就是本次选择的**唯一时钟**：DTE、market_open、fetched_at
    全部由它导出（v0.45.104；此前只有 DTE 用它，另两个读挂钟，同一份 dict 里
    混两个钟）。缺省取 `_pdt_now()`（禁用裸 datetime.now()，见其 docstring）。
    """
    today = (now or _pdt_now()).date()
    S_num = _qs_num(S)
    if S_num is None or S_num <= 0:
        return _quote_set_unavailable("underlying price unavailable", target_dte=target_dte)

    # 按到期日分组：expiry -> {"C": {strike: [row,...]}, "P": {...}}
    by_expiry: Dict[str, Dict[str, Dict[float, List[dict]]]] = {}
    for row in (data or {}).get("options") or []:
        if not isinstance(row, dict):
            continue
        parsed = _parse_occ(row.get("option", ""))
        if not parsed:
            continue
        expiry, cp, strike = parsed
        by_expiry.setdefault(expiry, {"C": {}, "P": {}})[cp].setdefault(strike, []).append(row)

    candidates: List[Tuple[str, int]] = []
    for expiry in by_expiry:
        try:
            dte = (datetime.strptime(expiry, "%Y-%m-%d").date() - today).days
        except ValueError:
            continue
        if dte >= _QS_MIN_DTE:
            candidates.append((expiry, dte))
    if not candidates:
        return _quote_set_unavailable(f"no expiry with dte>={_QS_MIN_DTE}",
                                      target_dte=target_dte)

    # 平手取更远：key 里第二项用 -dte，dte 越大越靠前
    sel_expiry, sel_dte = min(candidates, key=lambda ed: (abs(ed[1] - target_dte), -ed[1]))
    calls = by_expiry[sel_expiry]["C"]
    puts = by_expiry[sel_expiry]["P"]

    # ATM 行权价：优先两边都有的；没有交集才退到任一边的全集
    both = set(calls) & set(puts)
    pool = both or (set(calls) | set(puts))
    contracts: Dict[str, Optional[dict]] = {role: None for role in _QS_ROLES}
    reasons: Dict[str, str] = {}
    if pool:
        atm_strike = min(pool, key=lambda k: (abs(k - S_num), k))
        if atm_strike in calls:
            contracts["atm_call"] = _qs_contract(_qs_pick_row(calls[atm_strike]), role="atm_call",
                                                 cp="C", strike=atm_strike, expiry=sel_expiry, dte=sel_dte)
        else:
            reasons["atm_call"] = "no call at atm strike"
        if atm_strike in puts:
            contracts["atm_put"] = _qs_contract(_qs_pick_row(puts[atm_strike]), role="atm_put",
                                                cp="P", strike=atm_strike, expiry=sel_expiry, dte=sel_dte)
        else:
            reasons["atm_put"] = "no put at atm strike"
    else:
        reasons["atm_call"] = reasons["atm_put"] = "no strikes in selected expiry"

    # 25Δ：只认有限且非零的 delta
    def _by_delta(side: Dict[float, List[dict]], target: float):
        best = None
        for strike, rows in side.items():
            for row in rows:
                d = _qs_num(row.get("delta"))
                if d is None or d == 0.0:
                    continue
                dist = abs(d - target)
                if best is None or dist < best[0]:
                    best = (dist, strike, row)
        return best

    def _assign_25d(role: str, side: Dict[float, List[dict]], target: float,
                    cp: str, atm_role: str) -> None:
        """选中 → 填 contracts[role]；两条否决规则任一命中 → None + 具体 reason。"""
        best = _by_delta(side, target)
        if best is None:
            reasons[role] = "no delta"
            return
        dist, strike, row = best
        # ① 距离闸：最接近 ≠ 够近。稀疏链上"最接近的"可能是 Δ=0.60。
        # 减完再比而不是直接 `dist > tol`：窗口边界上的 Δ=0.40 实际算出
        # 0.15000000000000002，直接比会把注释里明说「收」的那一档判掉。
        if dist - _QS_D25_TOL > 1e-9:
            _d = _qs_num(row.get("delta"))
            reasons[role] = (f"nearest delta {_d:+.4f} is {dist:.4f} from {target:+.2f} "
                             f"(> tol {_QS_D25_TOL})")
            return
        # ② 去重闸：25Δ 与同侧 ATM 撞成同一张合约时，这个槽位没有新增信息，
        # 留着只会让下游把同一张合约的报价当成两个观测点用。
        atm = contracts.get(atm_role)
        if atm is not None and atm.get("symbol") == row.get("option"):
            reasons[role] = f"same contract as {atm_role}"
            return
        contracts[role] = _qs_contract(row, role=role, cp=cp, strike=strike,
                                       expiry=sel_expiry, dte=sel_dte)

    _assign_25d("c25", calls, 0.25, "C", "atm_call")
    _assign_25d("p25", puts, -0.25, "P", "atm_put")

    ac, ap = contracts["atm_call"], contracts["atm_put"]
    straddle = None
    if ac and ap and ac["quote_ok"] and ap["quote_ok"]:
        straddle = round(ac["mid"] + ap["mid"], 4)
    implied_move = round(straddle / S_num * 100.0, 4) if straddle is not None else None

    return {
        "data_available": True,
        "source": "cboe",
        "error": None,
        "target_dte": target_dte,
        "selected_expiry": sel_expiry,
        "selected_dte": sel_dte,
        "underlying_price": round(S_num, 4),
        "underlying_price_source": "caller",
        "iv30": _qs_num((data or {}).get("iv30")),
        # v0.45.104：`now` 给了就整份用它。此前 today 走注入钟、这两个走挂钟，
        # 同一份 dict 里混两个钟：离线重放 now=2026-03-10 会给出
        # selected_dte 属于 3 月、fetched_at 属于今天的自相矛盾快照。
        # 不注入时行为一字不变（真实抓取时挂钟就是抓取时刻）。
        "market_open": is_market_open(now) if now is not None else is_market_open(),
        "fetched_at": (now if now is not None else _et_now()).isoformat(),
        "contracts": contracts,
        "missing_reasons": reasons,
        "atm_straddle_mid": straddle,
        "implied_move_pct": implied_move,
    }


def fetch_cboe_quote_set(ticker: str, stock_price: float = 0.0, *,
                         target_dte: int = 30, timeout: int = 15) -> dict:
    """拉 CBOE 原始链并选四合约报价集；任何失败都返回 `data_available=False` 的 dict
    （**永不抛错、永不返回 None**——调用方是 analyze() 的出口，不该被它绊倒）。

    快照模式（补跑历史日）下 payload 没有 options 数组，直接诚实返回不可用：
    补跑那天的真实报价谁也拿不到，用今天的链冒充比缺失更糟。
    """
    if _SNAPSHOT_PROVIDER is not None:
        return _quote_set_unavailable("snapshot mode has no raw chain", target_dte=target_dte)

    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return _quote_set_unavailable("cboe payload unavailable", target_dte=target_dte)

    S = _qs_num(stock_price)
    price_source = "caller"
    if S is None or S <= 0:
        S, price_source = official_price(data)
    # v0.45.104 删掉了这里的 `not math.isfinite(S)`：它永不可能触发。
    # `_qs_num` 只返回 None 或有限值（None 已进上面的分支），`official_price`
    # 只返回有限正数或 0.0（被 `not S` 接住）。且退一万步，S 真是 NaN 时
    # `select_quote_set` 开头的 `_qs_num(S)` 会再拦一次并诚实返回不可用——
    # 这条守卫既不生效、也不是唯一防线，留着只制造"这里防过 NaN"的错觉。
    if not S or S <= 0:
        return _quote_set_unavailable("underlying price unavailable", target_dte=target_dte)

    qs = select_quote_set(data, S, target_dte=target_dte)
    if qs.get("data_available"):
        qs["underlying_price_source"] = price_source
    return qs


# ────────────────────────────────────────────────────────────────────────────
# 标的 mark：价 + 它属于哪一场（v0.45.423）
# ────────────────────────────────────────────────────────────────────────────
# portfolio_greeks 曾拿 Twelve Data 日线「≤ as_of、5 个日历日内最后一根」当标的价，再配**当天**的
# CBOE 期权报价算 $Delta。`twelve_data._drop_forming_bar` 按美东**日期**丢当日那根、不看收没收盘，
# 17:00 ET 的生产扫描于是天天拿到前一交易日的收盘（2026-09-04~10-06 的审计文件 190/267 个价晚一天，
# SPY 对冲按昨收成交）。期权行的 S 必须与报价出自**同一份** payload，其余行也得说得出「这是哪一场的价」。
# 判据全部复用 `close_verdict`，不另起口径。

def _unavailable_mark(reason: str) -> dict:
    return {"price": None, "source": "unavailable", "session": None, "at_close": False,
            "live": False, "last_trade_time": None, "reason": reason}


def underlying_mark(payload: Optional[dict], now_et: "Optional[datetime]" = None) -> dict:
    """payload 里的标的价，连同它**属于哪一场**、是不是那一场的官方收盘。纯函数（除读钟）。

    Returns
    -------
    {"price": float | None, "source": str, "session": "YYYY-MM-DD" | None,
     "at_close": bool, "live": bool, "last_trade_time": str | None}
      session  = last_trade_time 的美东日期；没有 last_trade_time ⇒ None（判不了就不猜）
      at_close = `close_verdict` 判 CLOSE_OFFICIAL：该场已收盘且最后成交贴着收盘 ⇒ price 是 `close`
      live     = 那一场还没收（盘中跑）⇒ price 是此刻的成交价
      两者都假 ⇒ 盘中生成的陈旧文件（source="cboe_stale_intraday"）或判不了（"cboe_unverifiable"）：
      price 照给——它与**同一份** payload 里的期权报价是同一时刻的，链内配对要的正是它；
      要「某场收盘价」的调用方必须自己拒收（同 `official_price` 的约定）。

    ⚠️ 不复用 `official_price` 取价：它按挂钟 `is_market_open`（只认平日 09:30–16:00）判盘中，
    半日市 13:00 收盘后、16:00 前会取到盘后的 `current_price`；这里按 last_trade 那一场的收盘时刻判，
    at_close=True 时价一定是 `close`。
    """
    if not isinstance(payload, dict):
        return _unavailable_mark("no payload")
    now = now_et or _et_now()
    verdict, _ = close_verdict(payload, now)
    last_trade = _payload_last_trade_et(payload)

    def _px(*keys) -> Optional[float]:
        for k in keys:
            try:
                f = float(payload.get(k))
            except (TypeError, ValueError):
                continue
            if math.isfinite(f) and f > 0:
                return f
        return None

    mark = {"price": None, "source": None, "at_close": False, "live": False,
            "session": last_trade.date().isoformat() if last_trade else None,
            "last_trade_time": last_trade.isoformat() if last_trade else None}
    if verdict == CLOSE_OFFICIAL:
        mark.update(price=_px("close"), source="cboe_close", at_close=True)
    elif verdict == CLOSE_SESSION_OPEN:
        mark.update(price=_px("current_price", "close"), source="cboe_intraday", live=True)
    elif verdict == CLOSE_STALE_INTRADAY:
        mark.update(price=_px("close"), source=STALE_INTRADAY_SOURCE)
    else:
        mark.update(price=_px("close"), source="cboe_unverifiable")
    if mark["price"] is None:
        mark.update(source="unavailable", at_close=False, live=False, reason="no positive price in payload")
    return mark


def fetch_underlying_mark(ticker: str, *, timeout: int = 15) -> dict:
    """单取一只标的的 mark（没有期权仓要配对的行：股票仓、SPY 覆盖）。

    走 `_fetch_cboe_payload`（vintage 校验 / 进程缓存 / 重试 / 串行 / 快照模式都现成）：
    观察名单内的票扫描刚拉过，命中缓存零网络；SPY 不在名单里，每天多一次下载（实测 2026-10-07
    `options/SPY.json` 5.8 MB / 8s；`quotes/SPY.json` 只有 525 B，嫌慢可换，字段同名）。"""
    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return _unavailable_mark("cboe payload unavailable")
    return underlying_mark(data)


def quote_contracts(ticker: str, symbols: List[str], *, timeout: int = 15) -> Dict[str, Optional[dict]]:
    """按 OCC 符号重新报价一组**已持有**的合约（v0.45.101，期权纸面腿逐日盯市用）。

    返回 `{symbol: _qs_contract 形状 | None}`，role 固定 "held"、strike/expiry 从
    `_parse_occ` 解出、dte 按 `_pdt_now` 算。链里找不到的符号 → None（合约到期
    /下架/CBOE 当天没给），调用方据此把该腿标 stale，**不得**拿上次的价当今天的。
    快照模式（补跑历史日）→ 全 None：补跑那天的真实报价谁也拿不到。
    payload 走 `_fetch_cboe_payload` 的 120s 进程缓存：主链刚拉过时零额外网络开销。
    """
    out: Dict[str, Optional[dict]] = {s: None for s in symbols}
    if not symbols or _SNAPSHOT_PROVIDER is not None:
        return out
    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return out
    return _held_quotes(data, symbols)


def _held_quotes(data: dict, symbols: List[str]) -> Dict[str, Optional[dict]]:
    """一份 payload 里按 OCC 符号挑出已持有的合约（`quote_contracts` 与 `quote_held` 共用，v0.45.424 抽出）。"""
    out: Dict[str, Optional[dict]] = {s: None for s in symbols}
    want = set(symbols)
    today = _pdt_now().date()
    found: Dict[str, List[dict]] = {}
    for row in (data or {}).get("options") or []:
        if isinstance(row, dict) and row.get("option") in want:
            found.setdefault(row["option"], []).append(row)
    for sym, rows in found.items():
        parsed = _parse_occ(sym)
        if not parsed:
            continue
        expiry, cp, strike = parsed
        try:
            dte = (datetime.strptime(expiry, "%Y-%m-%d").date() - today).days
        except ValueError:
            continue
        out[sym] = _qs_contract(_qs_pick_row(rows), role="held", cp=cp, strike=strike,
                                expiry=expiry, dte=dte)
    return out


def quote_contracts_with_underlying(ticker: str, symbols: List[str], *,
                                    timeout: int = 15) -> Tuple[Dict[str, Optional[dict]], dict]:
    """`quote_contracts` + **同一份** payload 的标的 mark（`underlying_mark`），v0.45.423（portfolio_greeks 用）。

    S 与期权报价必须一次取出：分两次取的话，中间隔着进程缓存的有效期判断，缓存一翻页就是两个时刻。
    合约部分与 `quote_contracts` / `quote_held` 共用 `_held_quotes`，逐字段相同。与 `quote_held`（v0.45.424，
    Alpha Bot 跨式账本页）同一份 payload、同一判据族，只是交出的形状不同：这里给 portfolio_greeks 判场次要的
    mark（`session` / `at_close` / `live`），那里给页面展示要的 `available` / `reason` / `vintage_date`。
    拿不到 payload / 快照模式 / 没有符号 → `(全 None, source="unavailable" 的 mark)`。
    """
    out: Dict[str, Optional[dict]] = {s: None for s in symbols}
    if not symbols or _SNAPSHOT_PROVIDER is not None:
        return out, _unavailable_mark("snapshot mode" if symbols else "no symbols")
    data = _fetch_cboe_payload(ticker, timeout)
    if not data:
        return out, _unavailable_mark("cboe payload unavailable")
    return _held_quotes(data, symbols), underlying_mark(data)


def quote_held(ticker: str, symbols: List[str], *, timeout: int = 15,
               now_et: Optional[datetime] = None) -> dict:
    """已持有合约的报价 **加上同一份 payload 的标的现价**（v0.45.424，Alpha Bot 跨式账本页的盘中参考价）。

    `quote_contracts` 只给合约、不给标的价；调用方再从别处取一个现价拼上去，两者就可能不是同一刻
    （portfolio_greeks 的标的价曾比期权报价晚一天，见 v0.45.423）。这里两样出自**同一份** payload：
      · 合约：与 `quote_contracts` 逐字段相同（共用 `_held_quotes`）；
      · 现价：与 `fetch_cboe_raw_contracts` 同一判据——payload 那一场还在进行（`_raw_session_live`）⇒
        `official_price(data, now)`（盘中取 current_price）；否则按 payload 那天 17:05 ET 取 close
        （收盘后不拿盘后价）。

    返回 `{available, reason, underlying_price, underlying_price_source, session_live, vintage_date,
    payload_last_trade_time, quotes}`。取不到 ⇒ `available=False` + `reason`，quotes 全 None——
    调用方**不得**拿账本里的旧 mark 顶上。payload 在、现价不在 ⇒ 报价照给，`reason="price_unavailable"`。
    快照模式（补跑历史日）一律不可得：那天的真实报价谁也拿不到。只读，不写任何文件；
    走 `_fetch_cboe_payload` 的进程缓存（同票刚拉过时零额外网络）。

    `stale_vintage` 时（v0.45.656）`vintage_date` / `payload_last_trade_time` 照实给出**那份陈旧文件**的值，
    另加 `expected_date`（此刻应有的数据日期）——页面据此区分「开盘不久、延迟文件还没滚到今天」与「该票文件卡住」；
    `available` 仍为 False、quotes 仍全 None。其余情形 `expected_date` 为 None。
    """
    base = {"available": False, "reason": None, "underlying_price": None, "underlying_price_source": None,
            "session_live": None, "vintage_date": None, "payload_last_trade_time": None, "expected_date": None,
            "quotes": {s: None for s in symbols}}
    if _SNAPSHOT_PROVIDER is not None:
        return {**base, "reason": "snapshot_mode"}
    if not symbols:
        return {**base, "reason": "no_symbols"}
    try:
        data = _fetch_cboe_payload(ticker, timeout, on_stale="raise")
    except CboeStaleVintageError as e:
        return {**base, "reason": "stale_vintage", "vintage_date": e.vintage_date,
                "payload_last_trade_time": e.last_trade_time, "expected_date": e.expected_date}
    if not data or not data.get("options"):
        return {**base, "reason": "payload_unavailable"}
    vintage = _payload_vintage_date(data)
    if vintage is None:
        # 同 `fetch_cboe_raw_contracts`：报价是哪一天的都判不了，就不能当「此刻的参考价」给出去（v0.45.428）
        return {**base, "reason": "vintage_unverifiable"}
    now = now_et if now_et is not None else _et_now()
    if now.tzinfo is not None:
        now = now.astimezone(_ET_TZ)
    live = _raw_session_live(vintage, now)
    clock = now if live else datetime.combine(date.fromisoformat(vintage), _RAW_SESSION_CLOSED_CLOCK, tzinfo=_ET_TZ)
    S, src = official_price(data, clock)
    out = {**base, "available": True, "session_live": live, "vintage_date": vintage,
           "payload_last_trade_time": data.get("last_trade_time"), "quotes": _held_quotes(data, symbols)}
    if S and S > 0:
        out.update({"underlying_price": S, "underlying_price_source": src})
    else:
        out["reason"] = "price_unavailable"
    return out


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "NVDA"
    r = fetch_cboe_chain(tk)
    if not r:
        print(f"{tk}: CBOE 获取失败")
        sys.exit(1)
    toi = sum(c["openInterest"] for c in r["calls"]) + sum(p["openInterest"] for p in r["puts"])
    print(f"{tk}: {len(r['expirations'])} 到期日 {r['expirations']}")
    print(f"  calls={len(r['calls'])} puts={len(r['puts'])} 总OI={int(toi):,} source={r['_source']}")
    if r["calls"]:
        c = r["calls"][0]
        print(f"  样例 call: strike={c['strike']} OI={c['openInterest']} IV={c['impliedVolatility']:.3f} gamma={c['gamma']:.5f} dte={c['dte']}")
