"""「账户」子页（v0.45.867）：OCC 按账户类型分的每日期权成交量（客户 / 自营 / 做市商）。用户 2026-12-12 问「聪明钱有没有每天的
动向」，查到 OCC 结算所公开的 Volume by Account Type；12-13 看过 OCC 网站条款原文与「Batch Processing」说明页后定「就按他的教程做」。

取数只照 OCC 自己的 Batch Processing 页给的写法（示例脚本网址）：
`https://marketdata.theocc.com/onn-volume-search?productKind=options&underlying=nvda&options=nvda&reportType=D&reportDate=20261211&reportFormat=volume&reportView=raw`
一次一个交易日、一只票。

⚠️ 条款：网站使用条款 (p) 字面禁止「automated system」访问，而 OCC 自己发布了这份脚本教程——用户权衡后决定照教程做（见
auto-memory `alpha-hive-smart-money-sources.md`）。附带的限制（每条都有守卫，别放松）：
· 只在用户打开这个子页时取，不进盘中轮询、不进开盘自启、不遍历名单；
· 一次 API 调用最多 `max_requests_per_call` 个请求、请求之间留 `request_gap_sec`；页面一次打开最多自动续 `page_auto_rounds` 轮；
  首次回填最多 `days` 个交易日；
· 已完成的交易日只把**算出来的三列合计**存进 Alpha Bot 状态目录（`occ_volume/<代码>.json`），原始文本不落盘、不再重取；
· User-Agent 如实写是什么程序、不带个人信息、不装浏览器；
· HTTP 非 200 / 出错 ⇒ 这一轮立刻停、不重试，`fail_ttl_sec` 内这只票不再请求（「刷新」也不破）；
· 只在本机显示（Alpha Bot 只绑回环），不进网站、日报、评分、账本。

返回的格式（2026-12-12/13 实测）：
· 按交易所一行：`NVDA  NVDA  A000251505000037836000280717` = 代码、期权代码、交易所字母、三个 9 位数；首行 `H12112026 12112026` 是日期。
· 三列 = 客户（C）/ 自营（F）/ 做市商（M）：**结构**与 `reportFormat=percent` 的五列逐交易所逐位对上（三列各自的占比 +
  前两列合计 + 全部）；**列名已核实**（2026-12-13）：同一网址改 `reportView=totals` 返回带表头的表格
  `Customer / Firm / Customer/Firm Totals / Mkt Maker / Total`，NVDA 12-11 逐交易所数值与 raw 视图逐位一致。
· 每张成交结算时记两次（买方一次、卖方一次）⇒ 客户 + 自营 ≈ 做市商；12-11 NVDA 存档链收盘前 25 分钟成交量合计 = OCC 三列合计
  一半的 92%（剩下的是最后 25 分钟与链上剔掉的调整合约）⇒ 实际成交约为三列合计的一半。
· 请求的日期还没公布 ⇒ HTTP 200 + 一句 `Report date cannot be greater than MM/DD/YYYY`（那个日期就是最新已公布的交易日）；
  周末同样回这句；不存在的代码 ⇒ 空正文。参数错 ⇒ `Report format is invalid.` 一类的一句话。

纯函数 + 可注入的取数函数（`http(url, headers, timeout) -> (状态码, 正文)`）；读写状态文件、节流都在 `service`。
"""
from __future__ import annotations

import re
import statistics
import urllib.error
import urllib.request
from datetime import date
from typing import Callable, Dict, List, Optional, Tuple

BASE_URL = "https://marketdata.theocc.com/onn-volume-search"
#: OCC 自己的说明页（页面上给人点的来源链接）
DOC_URL = "https://www.theocc.com/market-data/market-data-reports/other-market-data-info/batch-processing/volume-by-account-type-search-batch-processing"
#: 如实写是什么程序；不带个人信息、不装浏览器（守卫）
USER_AGENT = "AlphaHive-AlphaBot/1.0 (local personal tool; follows OCC batch-processing example)"

RULES = {
    "days": 20,                    # 表与图画最近多少个交易日（也是首次回填的上限）
    "max_requests_per_call": 8,    # 一次 API 调用最多发几个请求（直连每个约 2.5 秒 ⇒ 一批约 20 秒）；页面先画出已有的，再续补
    "page_auto_rounds": 3,         # 打开一次页面最多自动续补几轮（3 × 8 = 24 ≥ 20 天回填）；之后要人点「重新拉取」
    "request_gap_sec": 0.5,        # 两个请求之间至少隔多久
    "http_timeout_sec": 30,
    "fail_ttl_sec": 900,           # 出错后这只票多久内不再请求（「刷新」也不破）
    "pending_ttl_sec": 1800,       # 最新一天还没公布 ⇒ 多久后再问一次
    "median_min_days": 5,          # 算「自营量是近期中位数的几倍」至少要几天的前序数据
    # v0.45.868 当天有没有到期的期权：查这一天之前最近一份列出到期日的记录（v0.45.869 起先每日扫描记录、再期权链存档；不按星期猜）
    "expiry_lookback_days": 14,    # 存档最多早多少个日历日还拿来用（周度合约提前几周就挂牌）
    "type_median_min_days": 3,     # 「同类日此前中位数」至少要几天同类的前序
}

ACCOUNTS = (("customer", "客户"), ("firm", "自营"), ("market_maker", "做市商"))

REASONS = {
    "demo": "演示模式不取 OCC 数据",
    "index": "指数没有这一页：SPX 的周度合约是另一个期权代码（SPXW），按示例写法只查同名代码会漏掉一大半",
    "bad_symbol": "代码写法不支持（只认 1~6 个字母；带 .B 这类后缀的写法 OCC 上没验证过）",
    "no_fetcher": "没有可用的取数函数",
    "http_error": "OCC 返回了错误状态码，这一轮已停、不重试",
    "fetch_error": "取数失败（网络 / 超时），这一轮已停、不重试",
    "cooldown": "上次取数出错，冷却中、暂不请求",
    "not_published": "OCC 还没公布这一天（一般收盘后才有）",
    "empty": "OCC 这一天没有这只票的数（代码不对、没有挂牌期权，或那天没成交）",
    "date_mismatch": "返回的日期与请求的不一致，整份不用",
    "symbol_mismatch": "返回的代码与请求的不一致，整份不用",
    "unparseable": "返回的格式认不出（OCC 可能改了格式），整份不用",
    "occ_message": "OCC 返回了一句提示而不是数据",
    "budget": "这一次打开已达请求上限，剩下的下次打开再补",
    "store_unreadable": "本机缓存文件读不了，已当作没有缓存",
}

DISCLAIMER = ("数据来自 OCC（期权清算公司）公开的「按账户类型的成交量」，按它官网 Batch Processing 页给的示例写法取。"
              "没有买卖方向、没有开平仓、不分 Call / Put。只展示，不进评分，不构成投资建议。")

CAVEATS = (
    "三类是结算时的账户类型：客户 = 经券商下单的外部账户（散户和对冲基金、资管都在里面），自营 = 券商自己的账户，做市商 = 做市商账户。"
    "「客户」≠ 散户，「自营」≠ 聪明钱。",
    "每张成交在结算时记两次（买方一次、卖方一次），所以「客户 + 自营」≈「做市商」，实际成交张数约为三列合计的一半。",
    "没有买卖方向、没有开平仓、不分 Call / Put、不分到期日：自营量突增只说明「券商自己的账户今天交易多」，看不出在买还是在卖。",
    "按 OCC 示例写法只查与股票同名的期权代码；拆股、并购后代码改过的调整合约多半不在内（待验证）。",
    "每天收盘后才公布，今天的数一般要晚上或下一个交易日才有。「倍数」的阈值没有任何检验，页面只陈述倍数、不做提醒。",
)

#: 怎么分析（v0.45.868，用户 12-13 要求「备注这些指标该怎么看」）：按顺序做；例子来自 2026-11-13 ~ 12-11 六只票的实测，只是描述、没有检验
ANALYSIS = (
    "只跟这只票自己的过去比，别跨票比高低：各票自营占比的常态差很多（同一段 20 天的中位数：TSLA 1.4%、AAPL 2.0%、META 2.8%、NVDA 3.8%、AMZN 4.5%）。",
    "先排日历，再谈异常：当天是主到期、次到期还是没到期（看「此前同类日中位数」；11-13 ~ 12-11 实测：NVDA 主 3.2% / 次 3.5% / 没到期 7.0%，"
    "客户在没到期的日子少了、自营没少；TSLA 主 3.7% / 次 1.3% / 没到期 1.2%，是主到期那天自营量多了两三倍——两只票的原因不同）、"
    "月度到期日（每月第三个周五）和它前一天、财报前后、半天交易日、CPI / FOMC / 非农这类宏观日。",
    "分清是分子还是分母在动：占比高，先看「自营 ÷ 此前中位数」——倍数也高才是自营真的多做了；倍数平常、占比却高，多半只是客户那天成交少。",
    "看是不是好几只票同一天一起高：一起高 ⇒ 更像全市场的原因（到期、宏观数据、指数调整），不是这只票自己的消息"
    "（例：11-19 NVDA / META / AMZN 同时偏高，那天是 11 月月度到期日前一天）。",
    "量小的票别当真：自营一天只有几千到几万张时，一两张大单就能把占比拉几倍（NVDL 多数日子自营为 0，12-04 一天 1.6 万张就到了 12.9%）。",
    "能说的只是「那天券商自营账户交易得比平时多」。要找线索，拿同一天去对照：价格怎么走、「成交」子页哪些合约量大、"
    "「对比」页次日未平仓有没有留下（留下才像新开仓）。方向、开平仓、是不是在对冲客户单，这份数据都回答不了。",
    "只有约 20 个交易日、没有任何检验：这是看热闹的工具，别拿某天的高占比直接当交易信号。",
)

_SYM_OK = re.compile(r"^[A-Z]{1,6}$")
_ROW = re.compile(r"^(\S+)\s+(\S+)\s+([A-Z])(\d{9})(\d{9})(\d{9})\s*$")
_HEAD = re.compile(r"^\s*H(\d{2})(\d{2})(\d{4})\b")
_NOT_YET = re.compile(r"Report date cannot be greater than (\d{2})/(\d{2})/(\d{4})")


# ─────────────────────────────────────────── 代码与网址
def norm_symbol(raw) -> Optional[str]:
    s = str(raw or "").strip().upper()
    return s if _SYM_OK.match(s) else None


def build_url(sym: str, day: date) -> str:
    """照 OCC 示例脚本的参数原样拼（只换代码与日期、`reportFormat=volume` 取原始张数）。"""
    s = sym.lower()
    return (f"{BASE_URL}?productKind=options&underlying={s}&options={s}&reportType=D"
            f"&reportDate={day.strftime('%Y%m%d')}&reportFormat=volume&reportView=raw")


# ─────────────────────────────────────────── 解析（纯）
def parse_report(text: str, sym: str, day: date) -> Tuple[Optional[dict], Optional[str], Optional[str]]:
    """`(三列合计 | None, 原因码 | None, 细节 | None)`。任何一行认不出、日期或代码对不上 ⇒ 整份不用（不拿半份当全份）。"""
    body = (text or "").strip()
    if not body:
        return None, "empty", None
    m = _NOT_YET.search(body)
    if m:
        mm, dd, yy = m.groups()
        return None, "not_published", f"{yy}-{mm}-{dd}"
    lines = [ln for ln in body.splitlines() if ln.strip()]
    head = _HEAD.match(lines[0])
    if head is None:
        return None, ("occ_message" if len(lines) == 1 and len(lines[0]) < 200 else "unparseable"), lines[0][:120]
    mm, dd, yy = head.groups()
    if f"{yy}-{mm}-{dd}" != day.isoformat():
        return None, "date_mismatch", f"{yy}-{mm}-{dd}"
    tot = {k: 0 for k, _ in ACCOUNTS}
    exchanges = set()
    for ln in lines[1:]:
        r = _ROW.match(ln.strip())
        if r is None:
            return None, "unparseable", ln.strip()[:120]
        under, _opt, exch, c, f, mk = r.groups()
        if under.upper() != sym.upper():
            return None, "symbol_mismatch", under
        if exch in exchanges:
            return None, "unparseable", f"交易所 {exch} 出现两次"
        exchanges.add(exch)
        tot["customer"] += int(c)
        tot["firm"] += int(f)
        tot["market_maker"] += int(mk)
    if not exchanges:
        return None, "empty", None
    return {"date": day.isoformat(), **tot, "n_exchanges": len(exchanges)}, None, None


# ─────────────────────────────────────────── 取数（永不抛）
def _http(url: str, headers: dict, timeout: float) -> Tuple[int, str]:
    """代理沿用本进程环境（Alpha Bot 启动时 `outbound.configure` 定好）。非 200 由 urllib 抛 HTTPError。"""
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - 固定的公开 https 地址
        return r.status, r.read().decode("latin-1")


def fetch_day(sym: str, day: date, http: Optional[Callable] = None) -> Tuple[Optional[str], dict]:
    """`(正文 | None, {reason, detail})`。出错不重试——由调用方决定这一轮停下。"""
    http = http or _http
    try:
        status, text = http(build_url(sym, day), {"User-Agent": USER_AGENT}, RULES["http_timeout_sec"])
    except urllib.error.HTTPError as exc:
        return None, {"reason": "http_error", "detail": f"http_{exc.code}"}
    except Exception as exc:  # noqa: BLE001 - 取不到只是这页没数，页面照实写
        return None, {"reason": "fetch_error", "detail": type(exc).__name__}
    if status != 200:
        return None, {"reason": "http_error", "detail": f"http_{status}"}
    return text, {"reason": None}


# ─────────────────────────────────────────── 派生（纯）
def same_day_expiry(day: str, listings: Dict[str, Optional[List[str]]]) -> Tuple[Optional[bool], Optional[str]]:
    """这一天有没有到期的期权（v0.45.868）。`listings` = {记录日: 那份期权链里列出的到期日}（读坏的为 None；v0.45.869 起 service 先拿每日扫描记录、再拿期权链存档各调一次）。
    用这一天**之前**最近一份存档（不超过 `expiry_lookback_days` 个日历日）；之前没有才用当天那份。
    返回 (True / False / None, 用的存档日)：存档里的到期日最远都没到这一天、或找不到存档 ⇒ None（判不了，不按星期猜）。"""
    d = date.fromisoformat(day)
    ok = {a: v for a, v in listings.items() if v}
    before = [a for a in ok if a < day and (d - date.fromisoformat(a)).days <= RULES["expiry_lookback_days"]]
    basis = max(before) if before else (day if day in ok else None)
    if basis is None:
        return None, None
    exps = ok[basis]
    if day in exps:
        return True, basis
    return (False, basis) if max(exps) > day else (None, basis)


def expiry_tier(day: str, oi_by_exp: Optional[Dict[str, Optional[float]]]) -> Optional[str]:
    """当天到期的那批是「主到期」还是「次到期」（v0.45.870）。`oi_by_exp` = 判当天到期**用的同一份**记录里 {到期日: OI 合计}。
    主 = 同一周（ISO 周，只用来圈比较范围、不用来定类）里这份记录列出的到期批次中 OI 最大的那批（并列也算主）；其余为次。
    ⚠️ 这一判法靠 `same_day_expiry` 用**前一天**的记录：周五的依据是周四的记录，那时本周周一 / 三的批次已经到期、不在里面，
    周五「本周只剩它」才是主——改 basis 的选法会悄悄改掉分类（测试钉住）。节假日挪到周四收尾的周同理：周四那批是主。
    当天不在表里、自己或同周任一批的 OI 读不出 ⇒ None（有到期、主次判不了），不猜。只在同一份记录内相对比较：
    扫描记录只收部分行权价、存档是整条链，两边的 OI 绝对值不可比。"""
    if not oi_by_exp or day not in oi_by_exp:
        return None
    wk = date.fromisoformat(day).isocalendar()[:2]
    same = {e: v for e, v in oi_by_exp.items() if date.fromisoformat(e).isocalendar()[:2] == wk}
    if any(not isinstance(v, (int, float)) for v in same.values()):
        return None
    return "major" if same[day] >= max(same.values()) else "minor"


def type_key(kind: Optional[bool], tier: Optional[str]) -> Optional[str]:
    """同类日分组：没到期 / 主到期 / 次到期 / 有到期但主次判不了（单独一类，不混进主或次）。判不了有没有到期 ⇒ None。"""
    if kind is None:
        return None
    if kind is False:
        return "none"
    return tier if tier in ("major", "minor") else "expiry"


def derive(days: List[dict], expiry: Optional[Dict[str, Optional[bool]]] = None,
           tiers: Optional[Dict[str, Optional[str]]] = None) -> List[dict]:
    """按日期正序的三列合计 → 每行加：合计、自营占非做市商一侧的比例、自营量是此前（不含当天）近期中位数的几倍；
    v0.45.868 起再加当天有没有到期的期权（`expiry`，没给 / 判不了为 None）与此前同类日的自营占比中位数。"""
    expiry, tiers = expiry or {}, tiers or {}
    out: List[dict] = []
    prior_firm: List[float] = []
    prior_share: Dict[str, List[float]] = {}
    for d in sorted(days, key=lambda x: x["date"]):
        c, f, mk = d["customer"], d["firm"], d["market_maker"]
        side = c + f
        share = round(100.0 * f / side, 2) if side > 0 else None
        med = statistics.median(prior_firm) if len(prior_firm) >= RULES["median_min_days"] else None
        kind = expiry.get(d["date"])
        tier = tiers.get(d["date"]) if kind else None
        key = type_key(kind, tier)
        same = prior_share.get(key, []) if key is not None else []
        tmed = statistics.median(same) if len(same) >= RULES["type_median_min_days"] else None
        out.append({"date": d["date"], "customer": c, "firm": f, "market_maker": mk, "total": c + f + mk,
                    "firm_share_pct": share,
                    "firm_vs_median": round(f / med, 2) if med else None,
                    "median_basis_days": len(prior_firm) if med else 0,
                    "same_day_expiry": kind,
                    "expiry_tier": tier, "type_key": key,
                    "type_median_share_pct": round(tmed, 2) if tmed is not None else None,
                    "type_basis_days": len(same) if tmed is not None else 0})
        prior_firm = (prior_firm + [f])[-RULES["days"]:]
        if key is not None and share is not None:
            prior_share[key] = (prior_share.get(key, []) + [share])[-RULES["days"]:]
    return out


def summary(rows: List[dict]) -> dict:
    shares = [r["firm_share_pct"] for r in rows if r["firm_share_pct"] is not None]

    def med(xs):
        return {"n": len(xs), "median_firm_share_pct": round(statistics.median(xs), 2) if xs else None}

    def grp(kind):
        return med([r["firm_share_pct"] for r in rows if r.get("same_day_expiry") is kind and r["firm_share_pct"] is not None])

    def by_key(k):
        return med([r["firm_share_pct"] for r in rows if r.get("type_key") == k and r["firm_share_pct"] is not None])
    return {"latest": rows[-1] if rows else None,
            "median_firm_share_pct": round(statistics.median(shares), 2) if shares else None,
            "n_days": len(rows),
            "by_expiry": {"expiry": grp(True), "no_expiry": grp(False),
                          "unknown": sum(1 for r in rows if r.get("same_day_expiry") is None),
                          # v0.45.870：「有到期」再分主 / 次；`tier_unknown` = 有到期但主次判不了的天数
                          "major": by_key("major"), "minor": by_key("minor"),
                          "tier_unknown": sum(1 for r in rows if r.get("type_key") == "expiry")}}


def public_rules() -> dict:
    return dict(RULES) | {"accounts": dict(ACCOUNTS), "doc_url": DOC_URL, "caveats": list(CAVEATS), "analysis": list(ANALYSIS)}
