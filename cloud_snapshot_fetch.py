#!/usr/bin/env python3
"""
🐝 Alpha Hive — 云端当日快照抓取 (v0.45.36)
=============================================
在 Claude cloud routine 里每个交易日收盘后运行，把**过时不候**的当日数据
（期权链 / ATM IV 期限结构 / 全链 OI / VIX 期限结构 / P/C / SKEW / VVIX / F&G）
落盘为 JSON，由 routine 提交到 `cloud-snapshots` 分支。

为什么存在
----------
扫描连续性实测覆盖率 35%（v0.45.25），断档根因是主机关机。股价有历史 API
可补，**当日期权链没有**——所以把「抓数」从「分析」里拆出来单独保鲜：
云端只负责存住原始数据，蜂群评分照旧在本机跑（补跑时消费这些快照）。

设计约束
--------
- **零 LLM 调用、零付费 API**：只访问 CBOE / CNN / alternative.me 公开端点。
- **复用主仓库抓取层**（cboe_options / cboe_fetcher / fear_greed），不自造轮子；
  每标的网络请求 = 1 次（`_fetch_cboe_payload` 进程缓存，chain/term/oi 三个
  解析共享同一份 payload。用私有函数是刻意的：它就是缓存层的入口）。
- **产出必须可数**：manifest.json 记录成功/失败清单——「跑完了吗」永远
  核对数量，不看退出标语（见 MEMORY 静默降级三件套）。
- 幂等：同日重跑整目录覆盖。
- **vintage 校验**（v0.45.36）：目录名来自墙上时钟，但数据新鲜度必须由
  payload 自证。CBOE 在盘前/休市照常 200 返回**上一交易日**的结算数据，
  顶层 `timestamp` 却是当下时刻——首跑（02:28 PDT）就这样把 8/25 的
  NVDA 数据存成了 `2026-08-26/`（实测 price 213.67 vs 8/25 收盘 213.05）。
  唯一可信指纹是 `data.last_trade_time`（ET 成交时刻），不符即拒绝落盘。

用法
----
    python3 cloud_snapshot_fetch.py                      # 今天（PDT 业务日）
    python3 cloud_snapshot_fetch.py --out cloud_snapshots
    python3 cloud_snapshot_fetch.py --tickers NVDA,AMD   # 调试子集

退出码：0=全部成功；1=部分失败或 vintage 异常（详见 manifest）；2=完全失败/无产出
（含「全员 vintage 陈旧」的市场级判定——此时 tickers_ok=0，routine 不提交）。
"""

import os
import sys
import json
import time
import argparse
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

SCHEMA_VERSION = 1

_ET = ZoneInfo("America/New_York")

# 市场级判定（休市/盘前触发）= 跑完全部标的后**一个新鲜的都没有、且全是陈旧**。
#
# 2026-12-07 之前是「连续 3 个陈旧就中止」：省的只是休市日那 ~30 次请求，代价却是
# 把「CBOE 个别符号 CDN 卡死」误判成休市。2026-11-24 起 ABBV/BILI/BRK-B/COST
# 卡死且按字母序挨在一起，AMC/AMZN 新鲜之后 BILI、BRK-B、COST 三连就触发中止，
# 后面 20 多只一个都没抓 ⇒ 每天只落 2/30，连续两周。
# 判据：**只要有一只新鲜，就证明这一天开市且 CBOE 已发布**，其余陈旧只能是个别卡死。
# 有一只 vintage 无法核实（字段缺失）也不算「全员陈旧」——证不出来 ≠ 证明陈旧。


class StaleVintageError(RuntimeError):
    """payload 的成交时刻不属于目标业务日——拿到的是上一交易日数据。"""


def _business_date() -> str:
    # 业务日口径与扫描一致：PDT/PST 日历日
    #
    # 取墙上时钟、没有 --date 入口是**已评估过的现状**，不是遗漏（v0.45.354）。
    # 事后补跑某一天在结构上只有一个窗口：CBOE 只发「最新一场」的文件，D 的数据在
    # D+1 09:30 ET 开盘后就不可得了，而且内层 vintage 闸门（判据＝此刻应有的场次）
    # 也会在开盘后拒掉 D。那个补跑工具（提交 de4dcb8d，其分支 2026-09-28 已删）没并进来的
    # 理由、能补回的实测、以及真要做时该放在哪（云端 routine 开盘前补一轮，不是
    # 本机手工工具），都在 CHANGELOG v0.45.354。
    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


def _vintage(payload: dict):
    """从 CBOE payload 反解数据 vintage → `(date_str | None, raw)`。

    判据是 `data.last_trade_time`（ET 朴素时刻，形如 '2026-08-26T15:26:31'）——
    **最后成交时刻**。刻意不用顶层 `timestamp`：那是 CDN 生成时刻，盘前拉取
    时它等于「现在」，正是它让首跑的陈旧数据看起来是新鲜的。

    解析不出来返回 `(None, raw)` 交调用方标 unverifiable——不猜，也不假装新鲜
    （见 MEMORY「安全默认值判据」：默认值不得让下游误以为掌握了信息）。
    """
    raw = (payload or {}).get("last_trade_time")
    if not raw or not isinstance(raw, str):
        return None, raw
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None, raw
    if dt.tzinfo is not None:          # CBOE 目前给朴素 ET；带偏移也照样归一
        dt = dt.astimezone(_ET)
    return dt.strftime("%Y-%m-%d"), raw


def _degradation_check(cboe: dict) -> dict:
    """标记 market.cboe 里疑似兜底降级的段。消费端规则：**列出的段不可信**。

    判据两层：① source == 'default_fallback'（v0.45.29 起 cboe_fetcher 全部
    兜底路径都标注，权威判据）；② 等值匹配已知兜底常量（保底启发式，兜住
    旧缓存/旧版数据没有 source 键的情形；真值恰等于常量会误报，可接受）。
    背景：云沙箱里 yfinance 域名被重置，skew/vvix 必然降级——首跑实测
    vix_term=15.0/15.75/16.5、skew=120.0 与真实观测（15.70/143.27）完全不符。
    """
    sus = {}
    c = cboe or {}
    for sec in ("vix_term", "skew", "vvix", "pcce"):
        if (c.get(sec) or {}).get("source") == "default_fallback":
            sus[sec] = "explicit_default_fallback"
    vt = c.get("vix_term") or {}
    if "vix_term" not in sus and (
            vt.get("vix_spot"), vt.get("vix_1m"), vt.get("vix_3m")) == (15.0, 15.75, 16.5):
        sus["vix_term"] = "matches_known_fallback_15.0/15.75/16.5"
    if "skew" not in sus and (c.get("skew") or {}).get("skew_value") == 120.0:
        sus["skew"] = "matches_known_fallback_120.0"
    if "vvix" not in sus and (c.get("vvix") or {}).get("vvix_value") == 85.0:
        sus["vvix"] = "matches_known_fallback_85.0"
    pc = c.get("pcce") or {}
    if "pcce" not in sus and pc and pc.get("call_volume") == 0 and pc.get("put_volume") == 0:
        sus["pcce"] = "zero_volume_heuristic"
    return sus


def _fetch_one_ticker(ticker: str, business_date: str) -> dict:
    """单标的三件套：精选链 / ATM IV 期限结构 / 全链 OI。共享一次网络请求。

    `business_date` 是目标业务日；payload vintage 与之不符直接 `StaleVintageError`，
    在昂贵的链解析**之前**抛出——陈旧数据解析得再干净也是错的一天。

    陈旧有两个检出点，都必须归到 `StaleVintageError`：
      - `cboe_options` 内层（判据＝「此刻应有日期」，随 ET 09:30 变化）
      - 下面的 `_vintage`（判据＝「目标业务日」，固定）
    口径不同是刻意的，但**归类必须一致**——否则内层先命中的那些标的会以
    泛化错误落进普通失败，绕过下面的补抓 pass（v0.45.91 修的就是这个）。
    """
    import cboe_options as co

    try:
        # on_stale="raise"：把「陈旧」从「网络失败」里分出来。缺了它，内层
        # 检出的陈旧会变成 payload=None → 下面那句泛化 RuntimeError → 不进补抓。
        payload = co._fetch_cboe_payload(ticker, 15, on_stale="raise")  # noqa: SLF001 —— 进程缓存入口，见模块 docstring
    except co.CboeStaleVintageError as e:
        raise StaleVintageError(str(e)) from e
    if not payload:
        raise RuntimeError("CBOE payload 为空（网络/403/符号问题）")

    # 两道互补的把关，缺一不可：
    #   vintage（v0.45.36）——「这份 payload 是不是今天的」
    #   official_price（v0.45.46）——「今天的这份里，该取哪个价格字段」
    # 前者管文件新鲜度，后者管字段口径。CDN 卡死会骗过后者，盘后价会骗过前者。
    vintage_date, last_trade_raw = _vintage(payload)
    if vintage_date is not None and vintage_date != business_date:
        raise StaleVintageError(
            f"vintage={vintage_date} != 业务日 {business_date}"
            f"（last_trade_time={last_trade_raw!r}）——盘前/休市拉到的是上一交易日数据")

    from cboe_options import official_price as _official_price
    price, _price_src = _official_price(payload)

    out = {
        "ticker": ticker,
        "schema_version": SCHEMA_VERSION,
        "fetched_at_utc": datetime.now(ZoneInfo("UTC")).isoformat(),
        "price_at_fetch": price,
        # cboe_close / cboe_intraday / cboe_stale_intraday（v0.45.234）/ unavailable。
        # ⚠️ v0.45.234 之前产出的快照即使盘中陈旧也标 cboe_close —— 消费端判「是不是
        # 官方收盘」一律用 last_trade_time_et（cloud_snapshot_loader.load_official_close），不看这个标签。
        "price_source": _price_src,
        # vintage 三件套随数据同行：消费端不必回头查 manifest 就能判新鲜度
        "last_trade_time_et": last_trade_raw,
        "vintage_date": vintage_date,
        "vintage_status": "ok" if vintage_date else "unverifiable",
        "prev_day_close": payload.get("prev_day_close"),
    }
    # 三个解析各自独立失败，不连坐；哪个为 None 就如实存 None + 原因键
    chain = co.fetch_cboe_chain(ticker, price)
    out["chain"] = chain
    out["iv_term_structure"] = co.fetch_cboe_iv_term_structure(ticker, price) if price > 0 else None
    out["full_chain_oi"] = co.fetch_cboe_full_chain_oi(ticker, price) if price > 0 else None
    if chain is None:
        raise RuntimeError("chain 解析为空（payload 有但无有效合约）")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="cloud_snapshots")
    ap.add_argument("--tickers", default="", help="逗号分隔子集，默认 config.WATCHLIST 全量")
    args = ap.parse_args()

    from config import WATCHLIST
    from cboe_options import STALE_INTRADAY_SOURCE
    tickers = ([t.strip().upper() for t in args.tickers.split(",") if t.strip()]
               or sorted(WATCHLIST.keys()))

    date = _business_date()
    day_dir = os.path.join(args.out, date)
    os.makedirs(day_dir, exist_ok=True)

    t0 = time.time()
    ok, failed = [], {}
    stale, unverifiable = [], []
    # v0.45.243：落盘了、但 price_at_fetch 不是官方收盘（CDN 盘中生成的文件）。
    # **照写不拒**：链 / IV 期限结构 / 全链 OI 仍是当天的真数据（快照是当日期权链，
    # 跳过一天永久没有），prev_day_close 也不受影响；只是 price_at_fetch 不能当收盘用。
    # 列进 manifest 是为了让「这天有几只价不可用」机器可查，不必逐个打开标的文件。
    stale_intraday = []
    abort_reason = None

    # ── 每标的期权快照 ────────────────────────────────────────────
    for i, t in enumerate(tickers, 1):
        try:
            data = _fetch_one_ticker(t, date)
            path = os.path.join(day_dir, f"{t}.json")
            with open(path + ".tmp", "w") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(path + ".tmp", path)
            ok.append(t)
            mark = ""
            if data.get("vintage_status") != "ok":
                unverifiable.append(t)
                mark = "  ⚠️ vintage 无法核实"
            if data.get("price_source") == STALE_INTRADAY_SOURCE:
                stale_intraday.append(t)
                mark += f"  ⚠️ 盘中生成（last_trade={data.get('last_trade_time_et')}），价不是收盘"
            print(f"  [{i:2d}/{len(tickers)}] {t} ✓  (${data['price_at_fetch']:.2f}){mark}")
        except StaleVintageError as e:
            failed[t] = f"StaleVintageError: {e}"
            stale.append(t)
            print(f"  [{i:2d}/{len(tickers)}] {t} ✗  {failed[t]}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 —— per-ticker 隔离，manifest 记明细
            failed[t] = f"{type(e).__name__}: {e}"
            print(f"  [{i:2d}/{len(tickers)}] {t} ✗  {failed[t]}", file=sys.stderr)
        time.sleep(0.5)  # 温和限速；CBOE 无认证端点，别做坏邻居

    # 全员 unverifiable = CBOE 大概率改了字段名，而不是 30 个标的同时没成交。
    # 这种「校验静默失效」比陈旧数据更阴——它让检查看起来一直在跑。
    unverifiable_all = bool(ok) and len(unverifiable) == len(ok)
    if unverifiable_all:
        print(f"  ⚠️ {len(ok)}/{len(ok)} 个标的都取不到 last_trade_time → "
              f"疑似 CBOE 字段变更，vintage 校验已静默失效。数据照常落盘"
              f"（改字段名 ≠ 数据陈旧），但消费前必须人工确认新鲜度",
              file=sys.stderr)

    # ── 大盘指标（VIX 期限结构 / PCCE / SKEW / VVIX / F&G）────────
    market: dict = {"schema_version": SCHEMA_VERSION,
                    "fetched_at_utc": datetime.now(ZoneInfo("UTC")).isoformat()}
    try:
        from cboe_fetcher import CBOEDailyFetcher
        market["cboe"] = CBOEDailyFetcher().fetch_all()
    except Exception as e:  # noqa: BLE001
        market["cboe"] = None
        market["cboe_error"] = f"{type(e).__name__}: {e}"
    try:
        from fear_greed import get_fear_greed
        market["fear_greed"] = get_fear_greed()
    except Exception as e:  # noqa: BLE001
        market["fear_greed"] = None
        market["fear_greed_error"] = f"{type(e).__name__}: {e}"
    # ── 陈旧标的补抓（v0.45.39）─────────────────────────────────
    # CBOE 的 CDN 对部分符号刷新滞后（2026-08-26 实测 TMUS 收盘后约 20 分钟
    # 才更新，TMO 则卡了 44.5 小时）。滞后型靠等就能好，所以放在大盘段**之后**
    # 重试 —— 那段本身要跑 20~30 秒，等于免费争取到一个时间窗，
    # 常见情况下不增加任何额外耗时。云沙箱里 yfinance 不通，
    # 拿不到就只能弃掉（本机扫描有 yfinance 降级链，见 cboe_options v0.45.39）。
    # 补抓对全员陈旧同样照跑：收盘刚过时 CDN 可能整体滞后，休市日多花的
    # ~30 次请求换这个窗口划算；「是不是休市」放到补抓**之后**再判。
    if stale:
        import cboe_options as _co
        print(f"\n🔁 补抓 {len(stale)} 个此前 vintage 陈旧的标的：{', '.join(stale)}")
        recovered = []
        for t in list(stale):
            _co.invalidate_payload_cache(t)   # 不清缓存会原样拿回那份陈旧 payload
            try:
                data = _fetch_one_ticker(t, date)
            except Exception as e:  # noqa: BLE001
                failed[t] = f"{type(e).__name__}: {e}"
                continue
            path = os.path.join(day_dir, f"{t}.json")
            with open(path + ".tmp", "w") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(path + ".tmp", path)
            ok.append(t)
            failed.pop(t, None)
            stale.remove(t)
            recovered.append(t)
            if data.get("vintage_status") != "ok":
                unverifiable.append(t)
            if data.get("price_source") == STALE_INTRADAY_SOURCE:
                stale_intraday.append(t)
            print(f"  ✓ {t} 补抓成功 (${data['price_at_fetch']:.2f})")
        if recovered:
            ok.sort()
            print(f"   补回 {len(recovered)}/{len(recovered) + len(stale)}：{', '.join(recovered)}")
        if stale:
            print(f"   仍陈旧（CDN 卡死，非滞后）：{', '.join(stale)}")
        unverifiable_all = bool(ok) and len(unverifiable) == len(ok)

    # 市场级判定：补抓后仍一只都没落盘，且失败的全是陈旧（不是网络错误）⇒ 休市/盘前。
    # 判据见模块顶部「市场级判定」注释。混着网络错误就不贴这个标签，免得掩盖故障。
    if stale and not ok and len(stale) == len(failed):
        abort_reason = "stale_vintage"
        print(f"  ⛔ {len(stale)}/{len(tickers)} 个标的 vintage 全员陈旧、无一新鲜 → "
              f"判定为市场级（休市/盘前触发），不落盘", file=sys.stderr)

    market["degraded_sections"] = _degradation_check(market.get("cboe"))
    with open(os.path.join(day_dir, "market.json"), "w") as f:
        json.dump(market, f, ensure_ascii=False, indent=1)

    # ── manifest：产出数量是唯一的成功判据 ───────────────────────
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "date": date,
        "generated_at_utc": datetime.now(ZoneInfo("UTC")).isoformat(),
        "elapsed_sec": round(time.time() - t0, 1),
        "tickers_requested": len(tickers),
        "tickers_ok": len(ok),
        "ok": ok,
        "failed": failed,
        "market_cboe_ok": market.get("cboe") is not None,
        "market_degraded_sections": sorted(market["degraded_sections"].keys()),
        "fear_greed_ok": market.get("fear_greed") is not None,
        # ── vintage 审计（v0.45.36）：date 只是墙上时钟，这几项才是新鲜度证据 ──
        "vintage_ok": len(ok) - len(unverifiable),
        "vintage_unverifiable": sorted(unverifiable),
        "vintage_stale": sorted(stale),
        "vintage_unverifiable_all": unverifiable_all,
        "abort_reason": abort_reason,
        # v0.45.243：price_at_fetch 是盘中成交价、不是官方收盘的标的（照常落盘，见上）
        "price_stale_intraday": sorted(stale_intraday),
    }
    with open(os.path.join(day_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)

    deg = manifest["market_degraded_sections"]
    print(f"\n📦 {date}: {len(ok)}/{len(tickers)} 标的成功，"
          f"market={'✓' if manifest['market_cboe_ok'] else '✗'} "
          f"F&G={'✓' if manifest['fear_greed_ok'] else '✗'}，"
          f"{manifest['elapsed_sec']}s → {day_dir}/")
    if deg:
        print(f"   ⚠️ market 疑似兜底段（不可信）：{', '.join(deg)}")
    if unverifiable:
        print(f"   ⚠️ vintage 无法核实：{', '.join(sorted(unverifiable))}")
    if stale:
        print(f"   ⛔ vintage 陈旧（已拒绝落盘）：{', '.join(sorted(stale))}")
    if stale_intraday:
        print(f"   ⚠️ 价为盘中成交价、非官方收盘（链照常落盘）：{', '.join(sorted(stale_intraday))}")
    if unverifiable_all:
        print("   ⚠️ vintage 校验全员失效（疑似 CBOE 字段变更）——消费前人工确认")
    if abort_reason:
        print(f"   ⛔ 中止原因：{abort_reason}")
    if failed:
        print(f"   失败：{', '.join(failed)}")

    if not ok:
        return 2
    return 1 if (failed or abort_reason or unverifiable_all
                 or not manifest["market_cboe_ok"]) else 0


if __name__ == "__main__":
    sys.exit(main())
