"""关键位到价提醒（v0.45.836）：价格穿过你设的位置时，在本机弹一条 macOS 通知。纯函数：判方向、判穿越、判报价新不新鲜、拼通知文字。

用户 2026-11-30 从 TradingView 的 Alerts 里挑了这一项。三条底线：
· **只在本机弹**（macOS 通知），不发 Slack / 手机 / 邮件——项目规定 Bot 不发消息；
· **只提醒、不做决定**：不下单、不改账本、不改 levels / candidates 的输出；
· **位置是设的那一刻的数**：从 Zero Gamma / Major± 设的提醒，存的是那次现算的值，之后水平怎么变它都不跟（标签里写明）。
· **从水平设的只活一个交易时段**（`valid_through` = 设的时候对应的那一场；收盘前没碰到 ⇒「已过期」）：隔天才触发的记录
  就是「D 日水平被之后的价格碰到」= 历史水平叠其后价格，全部 tenor 冻结前锁住（alphabot/CLAUDE.md 盲期一条；与盘中 1 分钟图
  「只按单日叠水平」同一口径）。手填的价格不是模型水平，不过期。也不统计「到价后怎么走」，理由同上。

一次性：穿过就弹一次、转成「已触发」，不再弹（TradingView 的 Once）。方向在设的时候按当时的价定：位置在价上 ⇒ 等涨到，
在价下 ⇒ 等跌到；判不了当时的价就不收。只在常规交易时段、只认这一场的新鲜报价（开盘那一刻拿到的还是昨天的收盘，不算）。

取数、存盘、弹通知、线程都在 `alphabot/alert_watch.py`；本模块不读写文件、不联网、不看时钟（守卫 `TestPurity`）。
"""
from __future__ import annotations

import math
import re
from datetime import datetime, time as dtime
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

RULES = {
    "check_every_sec": 60,        # 多久看一次报价（有生效的提醒才发请求；一次请求带全部票）
    "max_active": 30,             # 同时生效的提醒最多几条
    "max_quote_age_sec": 900,     # 报价的最后成交离现在超过这么久 ⇒ 不拿它判（停牌 / 报价没更新）
    "keep_done": 100,             # 已触发 / 已取消的留多少条给页面看（最早的先删）
    "max_note_len": 60,
}

#: 位置从哪来。label 是页面和通知里显示的名字
SOURCES = {
    "manual": "手填",
    "zero_gamma": "Zero Gamma",
    "major_pos": "Major+",
    "major_neg": "Major−",
}

DIRECTION_TEXT = {"above": "涨到", "below": "跌到"}

#: 为什么没判 / 为什么没收：页面按这张表出字
REASONS = {
    "bad_ticker": "票名不对",
    "bad_level": "位置须是正数",
    "bad_source": "不认识的位置来源",
    "no_session_day": "判不了这条水平对应哪一场，没收",
    "no_price": "拿不到现在的价，判不了该等涨到还是等跌到，所以没收",
    "level_at_price": "位置正好等于现价，分不出方向",
    "index_not_supported": "指数暂不支持（报价接口上的写法没验证过）",
    "too_many": f"生效的提醒最多 {RULES['max_active']} 条",
    "no_quote": "这一轮报价里没有这只票",
    "stale_quote": f"报价的最后成交不在这一场常规时段，或已经超过 {RULES['max_quote_age_sec'] // 60} 分钟没更新",
    "store_unreadable": "提醒文件读不了（不当成空的，也不覆盖）",
    "session_closed": "不在常规交易时段（9:30–16:00 美东，提前收盘日按日历），不判",
}

_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def make_alert(*, alert_id: str, ticker: str, level, price, source: str, note: str, now_iso: str,
               price_source: str, session_day: Optional[str] = None) -> dict:
    """新建一条提醒；不合法 ⇒ `ValueError(<REASONS 的键>)`。方向由 `price`（设的那一刻的价）定。
    `session_day`：设的时候对应的那一场（盘中 = 今天；收盘后 / 休市 = 下一个交易日）。从水平设的必须给，只在这一场有效。"""
    t = str(ticker or "").upper()
    if t.startswith("_"):
        raise ValueError("index_not_supported")
    if not _TICKER_RE.match(t):
        raise ValueError("bad_ticker")
    lv = _num(level)
    if lv is None or lv <= 0:
        raise ValueError("bad_level")
    if source not in SOURCES:
        raise ValueError("bad_source")
    p = _num(price)
    if p is None or p <= 0:
        raise ValueError("no_price")
    if round(lv, 4) == round(p, 4):
        raise ValueError("level_at_price")
    if source != "manual" and not session_day:
        raise ValueError("no_session_day")
    return {
        "id": alert_id, "ticker": t, "level": round(lv, 4),
        "direction": "above" if lv > p else "below",
        "source": source, "note": str(note or "")[: RULES["max_note_len"]],
        "created_at": now_iso, "created_price": round(p, 4), "created_price_source": price_source,
        "status": "active", "valid_through": None if source == "manual" else session_day,
    }


def expired(alerts: List[dict], session_day: str) -> List[str]:
    """该转成「已过期」的生效提醒（从水平设的、那一场已经过去了）。`session_day` = 此刻所在或下一个交易时段的日期。"""
    return [a["id"] for a in alerts
            if a.get("status") == "active" and a.get("valid_through") and a["valid_through"] < session_day]


def record_problem(a: dict) -> Optional[str]:
    """一条存着的提醒能不能用：`None` = 能；否则是哪里坏了（`AlertStore.load` 据此把整份当坏文档）。
    已结束的只要求有 `id` / `status`（只用来列历史）；生效的还要能判穿越。"""
    if not isinstance(a.get("id"), str) or not a["id"]:
        return "没有 id"
    if not isinstance(a.get("status"), str):
        return "没有 status"
    if a["status"] != "active":
        return None
    if not isinstance(a.get("ticker"), str) or not a["ticker"]:
        return "生效的提醒没有 ticker"
    lv = a.get("level")
    if isinstance(lv, bool) or not isinstance(lv, (int, float)) or _num(lv) is None or lv <= 0:
        return "生效的提醒 level 不是有限正数"          # 字符串 "200" 也不行：判穿越时直接拿它和价比
    if a.get("direction") not in ("above", "below"):
        return "生效的提醒 direction 不是 above / below"
    return None


def duplicate_of(alerts: List[dict], new: dict) -> Optional[dict]:
    """已有一条生效、同票同位置同方向同有效期的提醒 ⇒ 返回它（不再存第二条），否则 None。"""
    for a in alerts:
        if (a.get("status") == "active" and a.get("ticker") == new.get("ticker") and a.get("direction") == new.get("direction")
                and a.get("level") == new.get("level") and a.get("valid_through") == new.get("valid_through")):
            return a
    return None


def crossed(alert: dict, price: float) -> bool:
    """穿过了没有：等涨到 ⇒ 价 ≥ 位置；等跌到 ⇒ 价 ≤ 位置。正好碰到也算。"""
    if alert["direction"] == "above":
        return price >= alert["level"]
    return price <= alert["level"]


def quote_fresh(q: Optional[dict], session: dict, now_ts: float) -> Tuple[bool, Optional[str]]:
    """这条报价能不能拿来判：在常规时段里、最后成交是这一场的（日期是今天、时刻不早于开盘）、离现在不超过
    `max_quote_age_sec`。开盘头几秒报价接口给的还是昨天的收盘——不挡这一条，9:30 那一轮会拿昨天的价误弹。"""
    if not session.get("live"):
        return False, "session_closed"
    p = _num((q or {}).get("price"))
    ts = _num((q or {}).get("time"))
    if p is None or p <= 0 or ts is None:
        return False, "no_quote"
    when = datetime.fromtimestamp(ts, tz=ET)
    try:
        open_t = dtime.fromisoformat(session.get("open") or "09:30")
    except ValueError:
        open_t = dtime(9, 30)
    if when.date().isoformat() != session.get("date_et") or when.time() < open_t:
        return False, "stale_quote"
    if now_ts - ts > RULES["max_quote_age_sec"]:
        return False, "stale_quote"
    return True, None


def evaluate(alerts: List[dict], quotes: Dict[str, dict], session: dict, now_ts: float) -> dict:
    """一轮判定。`quotes` 按本仓票名（不是 Yahoo 写法）。返回
    `{"fire": [{"id", "price", "quote_time"}], "skipped": {票: 原因}, "checked": [票]}`——没判的票照实列出，不当成「没穿过」。"""
    fire, skipped, checked = [], {}, []
    for t in sorted({a["ticker"] for a in alerts if a.get("status") == "active"}):
        q = quotes.get(t)
        ok, why = quote_fresh(q, session, now_ts)
        if not ok:
            skipped[t] = why
            continue
        checked.append(t)
        p = float(q["price"])
        for a in alerts:
            if a.get("valid_through") and a["valid_through"] < session.get("date_et", ""):
                continue                       # 那一场已过（该由调用方转成已过期）：绝不拿今天的价去碰昨天的水平
            if a.get("status") == "active" and a["ticker"] == t and crossed(a, p):
                fire.append({"id": a["id"], "price": round(p, 4), "quote_time": float(q["time"])})
    return {"fire": fire, "skipped": skipped, "checked": checked}


def _fmt(x: float) -> str:
    return f"{x:,.2f}"


def label(alert: dict) -> str:
    base = SOURCES.get(alert.get("source"), alert.get("source") or "")
    return f"{base}（{alert['note']}）" if alert.get("note") else base


def notification_text(alert: dict, price: float, quote_time: float) -> Tuple[str, str]:
    """(标题, 正文)。正文说清：现价、报价时刻、位置从哪来、只是提醒。"""
    title = f"Alpha Bot · {alert['ticker']} {DIRECTION_TEXT[alert['direction']]} {_fmt(alert['level'])}"
    hhmm = datetime.fromtimestamp(quote_time, tz=ET).strftime("%H:%M")
    src = label(alert)
    if alert.get("source") != "manual":
        src += "，存的是设提醒那一刻的值、之后不跟着变"
    body = f"现价 {_fmt(price)}（Yahoo 报价 {hhmm} 美东）· 位置来源：{src} · 只是提醒，不是买卖建议"
    return title, body


def trim_done(alerts: List[dict]) -> List[dict]:
    """生效的全留；已触发 / 已取消 / 已过期的只留最近 `keep_done` 条（按结束时刻）。"""
    active = [a for a in alerts if a.get("status") == "active"]
    done = [a for a in alerts if a.get("status") != "active"]
    done.sort(key=lambda a: a.get("fired_at") or a.get("cancelled_at") or a.get("expired_at") or a.get("created_at") or "")
    return active + done[-RULES["keep_done"]:]


num = _num   # 给 service 用：同一个「是有限正常数吗」判据
