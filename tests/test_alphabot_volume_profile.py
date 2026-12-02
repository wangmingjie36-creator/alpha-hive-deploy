"""价格档成交分布（v0.45.835）：`alphabot/volume_profile.py` 与 `AlphaBotService.volume_profile`。

全部离线：yfinance 用假模块注入，服务用注入的 `vprofile_fn` / `bars_fn` / 钟。逐条都配「违反它就会红」的输入；
「坏 K 线」用 2026-11-30 实测的形状造（某根的量 = 当天到那一刻的累计量）。
"""
from __future__ import annotations

import ast
import inspect
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphabot import volume_profile as VP
from alphabot.service import AlphaBotService, VPROFILE_TTL_TODAY_SEC

ET = ZoneInfo("America/New_York")
REPO = Path(__file__).resolve().parent.parent
# 2026-11-27（周五，感恩节次日半日市）之后的周一，盘中
NOW = datetime(2026, 11, 30, 12, 0, 30, tzinfo=ET)


def _bar(t, px, vol, width=0.2):
    return {"t": t, "open": px, "high": px + width / 2, "low": px - width / 2, "close": px, "volume": vol}


def _day(px=100.0, n=120, vol=1000.0, open_vol=20000.0, start_min=9 * 60 + 30):
    """一天 n 根 1 分钟线：开盘那根 open_vol，其余每根 vol，价格固定在 px。"""
    rows = []
    for k in range(n):
        hh, mm = divmod(start_min + k, 60)
        rows.append(_bar(f"{hh:02d}:{mm:02d}", px, open_vol if k == 0 else vol))
    return rows


def _with_cumulative(rows, idx, price=None):
    """把第 idx 根改成「当天到此刻的累计量」（Yahoo 坏数据的形状），可选挪到别的价位（看它会不会造出假 POC）。"""
    rows = [dict(r) for r in rows]
    cum = sum(r["volume"] for r in rows[:idx + 1])
    rows[idx]["volume"] = cum
    if price is not None:
        rows[idx].update({"open": price, "high": price, "low": price, "close": price})
    return rows


# ───────────────────────────── 清洗
class TestFlagCumulative:
    def test_a_cumulative_bar_is_dropped_and_kept_aside(self):
        rows, cnt = VP.flag_cumulative(_with_cumulative(_day(), 60))
        assert cnt["cumulative"] == 1 and rows[60]["volume"] is None and rows[60]["flag"] == "cumulative"
        assert rows[60]["volume_raw"] > 50000
        assert cnt["open_volume"] == 20000.0

    def test_several_in_a_row_are_all_caught_not_just_the_first(self):
        """漏掉一根会把「此前累计量」翻倍、后面全漏——连锁漏判是这个判据最怕的形状。"""
        raw = _day()
        for i in (40, 70, 100):
            raw = _with_cumulative(raw, i)
        _, cnt = VP.flag_cumulative(raw)
        assert cnt["cumulative"] == 3

    def test_an_inflated_open_bar_does_not_hide_the_first_cumulative_bar(self):
        """11-11 NVDA：开盘那根记大了（比 Yahoo 自己的累计值里算进去的多一截），第一根累计值对「含开盘」只到 0.72 倍。
        第二道判据（不含开盘）必须接住它。删掉第二道 ⇒ 这里红。"""
        raw = _day(open_vol=60000.0, vol=1000.0, n=200)
        true_cum = 30000.0 + sum(r["volume"] for r in raw[1:80])      # Yahoo 的累计值只算了开盘那根的一半
        raw[80] = dict(raw[80], volume=true_cum)
        rows, cnt = VP.flag_cumulative(raw)
        assert rows[80]["flag"] == "cumulative", "第一根累计值漏了 ⇒ 后面连锁漏判"
        assert true_cum < VP.CUM_RATIO * (60000.0 + sum(r["volume"] for r in raw[1:80]))   # 证明第一道确实接不住

    def test_normal_spikes_survive(self):
        raw = _day()
        raw[50] = dict(raw[50], volume=8000.0)        # 8 倍的放量：真实的，留着
        rows, cnt = VP.flag_cumulative(raw)
        assert cnt["cumulative"] == 0 and rows[50]["volume"] == 8000.0

    def test_the_opening_bar_is_never_judged_and_never_the_basis_for_dropping_others_early(self):
        rows, cnt = VP.flag_cumulative(_day(open_vol=500000.0))
        assert cnt["cumulative"] == 0 and rows[0]["volume"] == 500000.0

    def test_zero_and_missing_volume_are_missing_not_zero(self):
        raw = _day()
        raw[5] = dict(raw[5], volume=0)
        raw[6] = dict(raw[6], volume=None)
        rows, cnt = VP.flag_cumulative(raw)
        assert cnt["no_volume"] == 2 and rows[5]["volume"] is None and rows[5]["flag"] == "no_volume"

    def test_input_is_not_mutated(self):
        raw = _with_cumulative(_day(), 60)
        before = [dict(r) for r in raw]
        VP.flag_cumulative(raw)
        assert raw == before


class TestReconcile:
    @pytest.mark.parametrize("total,daily,why", [
        (85.0, 100.0, None), (30.0, 100.0, None), (115.0, 100.0, None), (48.0, 100.0, None),   # 48：JNJ 完整一天（v0.45.837）
        (29.0, 100.0, "recon_low"), (116.0, 100.0, "recon_high")])
    def test_band(self, total, daily, why):
        ratio, reason = VP.reconcile(total, daily)
        assert reason == why and ratio == pytest.approx(total / daily)

    @pytest.mark.parametrize("daily", [None, 0, float("nan"), "x"])
    def test_no_daily_is_unreconciled_not_rejected(self, daily):
        assert VP.reconcile(100.0, daily) == (None, None)


# ───────────────────────────── 分布
class TestBins:
    @pytest.mark.parametrize("span,step", [(30.0, 0.5), (3.5, 0.1), (60.0, 1.0), (125.0, 2.5), (0.0, 0.01), (0.2, 0.01)])
    def test_nice_step(self, span, step):
        assert VP.nice_step(span) == pytest.approx(step)

    def test_allocation_conserves_volume_and_splits_by_overlap(self):
        bars = [{"low": 10.0, "high": 12.0, "volume": 100.0}, {"low": 11.5, "high": 11.5, "volume": 7.0}]
        base, vols = VP.allocate(bars, 1.0)
        assert base == 10.0 and sum(vols) == pytest.approx(107.0)
        assert vols[0] == pytest.approx(50.0) and vols[1] == pytest.approx(57.0)

    def test_value_area_reaches_the_share_and_stays_contiguous(self):
        vols = [1, 2, 10, 30, 8, 1, 20, 1]
        lo, hi = VP.value_area(vols, 3)
        assert sum(vols[lo:hi + 1]) / sum(vols) >= VP.VALUE_AREA
        assert lo <= 3 <= hi

    def test_two_peaks_give_hvn_and_the_valley_between_is_lvn(self):
        vols = [5, 20, 60, 20, 5, 1, 1, 1, 5, 20, 40, 20, 5]
        hv, lv, _ = VP.nodes(vols, poc=2)
        assert hv == [10] and lv and 5 <= lv[0] <= 7

    def test_edges_are_not_lvn_and_flat_has_no_nodes(self):
        hv, lv, _ = VP.nodes([1, 1, 50, 1, 1], poc=2)
        assert hv == [] and lv == []
        assert VP.nodes([10] * 9, poc=4)[:2] == ([], [])

    def test_the_bin_next_to_poc_is_not_a_second_hvn(self):
        vols = [1, 1, 40, 60, 55, 1, 1, 1, 1]
        hv, _, _ = VP.nodes(vols, poc=3)
        assert all(abs(i - 3) > 1 for i in hv)


def _days(n=3, **kw):
    return {f"2026-11-{24 + k}": _day(**kw) for k in range(n)}


class TestAssemble:
    def test_a_cumulative_bar_at_a_far_price_does_not_become_poc(self):
        """不剔坏 K 线时，一根累计量挪到 110 就成了 POC——这条证明清洗真的接在分布前面。"""
        raw = _days()
        raw["2026-11-25"] = _with_cumulative(raw["2026-11-25"], 100, price=110.0)
        out = VP.assemble(raw, sorted(raw), {})
        assert out["available"] and abs(out["poc"] - 100.0) < 0.5
        # 反证：那一天没洗过的行直接画分布，POC 跑到 110（一根累计量顶得上大半天）
        bad = VP.build([{"date": "2026-11-25", "rows": raw["2026-11-25"]}])
        assert abs(bad["poc"] - 110.0) < 0.5

    def test_a_day_that_fails_reconciliation_is_left_out_and_named(self):
        raw = _days()
        daily = {d: sum(r["volume"] for r in rows) for d, rows in raw.items()}
        daily["2026-11-26"] = daily["2026-11-26"] / 3        # 分钟线合计是日线的 3 倍 ⇒ 还藏着坏数据
        out = VP.assemble(raw, sorted(raw), daily)
        by = {d["date"]: d for d in out["days"]}
        assert by["2026-11-26"]["used"] is False and by["2026-11-26"]["reason"] == "recon_high"
        assert by["2026-11-24"]["used"] and by["2026-11-24"]["reconciled"] is True
        assert out["n_days_used"] == 2

    def test_missing_days_are_listed_not_dropped_silently(self):
        raw = _days(2)
        out = VP.assemble(raw, ["2026-11-23"] + sorted(raw), {}, failed={"2026-11-23"})
        assert out["days"][0] == {"date": "2026-11-23", "used": False, "reason": "fetch_failed"}
        assert out["n_days_wanted"] == 3 and out["n_days_used"] == 2

    def test_opening_bar_is_reported_and_kept_out_of_the_profile(self):
        raw = _days(n=2, open_vol=1e6)
        raw["2026-11-24"][0].update({"low": 150.0, "high": 151.0, "open": 150.5, "close": 150.5})
        out = VP.assemble(raw, sorted(raw), {})
        assert out["open_volume_excluded"] == 2_000_000 and out["open_share"] > 0.5
        assert max(b["hi"] for b in out["bins"]) < 101           # 150 那根没进分布

    def test_a_price_jump_keeps_only_the_days_after_it(self):
        """v0.45.837 起：跳变之前的日子不用（明细写明），之后的照画——半年窗口里一次拆股不该让整页空白。"""
        raw = _days()
        raw["2026-11-26"] = _day(px=50.0)
        raw["2026-11-27"] = _day(px=50.0)
        out = VP.assemble(raw, sorted(raw), {})
        assert out["available"] and out["jump"] == ["2026-11-25", "2026-11-26"]
        by = {d["date"]: d for d in out["days"]}
        assert by["2026-11-25"]["reason"] == "before_jump" and not by["2026-11-25"]["used"]
        assert by["2026-11-27"]["used"] and out["n_days_used"] == 2
        assert max(b["hi"] for b in out["bins"]) < 60           # 100 附近的旧价位没进分布

    def test_only_the_last_jump_counts(self):
        meds = {"2026-11-23": 100.0, "2026-11-24": 50.0, "2026-11-25": 50.0, "2026-11-26": 100.0}
        days = [{"date": d, "rows": [{"close": m}]} for d, m in meds.items()]
        assert VP.price_jump(days) == ("2026-11-25", "2026-11-26")

    def test_too_few_bars(self):
        out = VP.assemble({"2026-11-24": _day(n=20)}, ["2026-11-24"], {})
        assert out["available"] is False and out["reason"] == "too_few_bars"

    def test_nearest_levels_and_where(self):
        raw = {"2026-11-24": [_bar(f"10:{k:02d}", 100.0 + (k % 3), 100.0) for k in range(60)]
               + [_bar(f"11:{k:02d}", 100.0, 1000.0) for k in range(60)]}
        out = VP.assemble(raw, ["2026-11-24"], {})
        assert out["available"] and out["where"] in VP_WHERE
        assert out["val"] <= out["poc"] <= out["vah"]


VP_WHERE = {"in_va", "above_va", "below_va"}


# ───────────────────────────── 窗口与取数
class TestWindow:
    def test_takes_the_latest_n_and_stops_at_the_lookback(self):
        desc = ["2026-11-30", "2026-11-27", "2026-11-25", "2026-10-30", "2026-10-29"]
        assert VP.window_days(desc, 3, "2026-11-30") == (["2026-11-25", "2026-11-27", "2026-11-30"], False)
        days, cut = VP.window_days(desc, 5, "2026-11-30")
        assert days == ["2026-11-25", "2026-11-27", "2026-11-30"] and cut is True     # 10-30 早于 29 天

    def test_running_out_of_candidates_also_counts_as_cut(self):
        """服务给的候选日只往回列到回溯上限，列完了还不够 n 个也是被截短（二次检查查出：之前只在碰到更早的日子时才标，
        而候选里根本没有更早的日子 ⇒ 这个标记恒为 False）。"""
        assert VP.window_days(["2026-11-30", "2026-11-27"], 5, "2026-11-30") == (["2026-11-27", "2026-11-30"], True)

    def test_chunks_never_span_more_than_the_limit(self):
        days = ["2026-11-02", "2026-11-03", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-17"]
        out = VP.chunks(days)
        assert out == [("2026-11-02", "2026-11-07"), ("2026-11-09", "2026-11-11"), ("2026-11-17", "2026-11-18")]
        for s, e in out:
            assert (datetime.fromisoformat(e) - datetime.fromisoformat(s)).days <= VP.CHUNK_CAL_DAYS
        assert VP.chunks([]) == []


class _FakeYF:
    def __init__(self, hist=None, exc=None):
        self.hist, self.exc, self.calls = hist, exc, []

    def Ticker(self, t):  # noqa: N802 - 模仿 yfinance
        outer = self

        class _T:
            ticker = t

            def history(self, **kw):
                outer.calls.append((t, kw))
                if outer.exc:
                    raise outer.exc
                return outer.hist
        return _T()


def _hist(rows):
    idx = pd.DatetimeIndex([pd.Timestamp(r[0], tz="America/New_York") for r in rows])
    return pd.DataFrame({"Open": [r[1] for r in rows], "High": [r[2] for r in rows], "Low": [r[3] for r in rows],
                         "Close": [r[4] for r in rows], "Volume": [r[5] for r in rows],
                         "Dividends": 0.0, "Stock Splits": 0.0}, index=idx)


class TestFetch:
    def test_one_request_groups_by_day(self):
        fake = _FakeYF(_hist([("2026-11-24 09:30", 1.0, 1.1, 0.9, 1.0, 10), ("2026-11-25 10:00", 1.0, 1.1, 0.9, 1.0, 5)]))
        got, info = VP.fetch_range("NVDA", "2026-11-24", "2026-11-26", yf_module=fake)
        assert info == {"reason": None} and sorted(got) == ["2026-11-24", "2026-11-25"]
        assert fake.calls == [("NVDA", {"interval": "1m", "auto_adjust": False, "prepost": False,
                                        "start": "2026-11-24", "end": "2026-11-26"})]

    def test_index_never_sends_a_request(self):
        fake = _FakeYF(_hist([]))
        assert VP.fetch_range("_SPX", "2026-11-24", "2026-11-26", yf_module=fake) == ({}, {"reason": "index_not_supported"})
        assert fake.calls == []

    def test_failure_has_a_reason_and_never_raises(self):
        got, info = VP.fetch_range("NVDA", "2026-11-24", "2026-11-26", yf_module=_FakeYF(exc=RuntimeError("boom")))
        assert got == {} and info == {"reason": "exception", "detail": "RuntimeError"}

    def test_rate_limit_is_its_own_reason(self):
        class YFRateLimitError(Exception):
            pass
        got, info = VP.fetch_range("NVDA", "2026-11-24", "2026-11-26", yf_module=_FakeYF(exc=YFRateLimitError("Too Many")))
        assert got == {} and info["reason"] == "rate_limited"

    def test_source_is_registered_and_literal(self):
        import yf_daily
        assert "alphabot_volume_profile" in yf_daily.SOURCES
        assert 'source="alphabot_volume_profile"' in inspect.getsource(VP)

    def test_every_reason_literal_is_in_a_table(self):
        """原因码双向核对：代码里 `"reason": "…"` 的字面量与 `REASONS ∪ DAY_REASONS` 一致（"not_wired" 由 service 给）。"""
        tree = ast.parse(inspect.getsource(VP))
        used = {kv.value for n in ast.walk(tree) if isinstance(n, ast.Dict)
                for k, kv in zip(n.keys, n.values)
                if isinstance(k, ast.Constant) and k.value == "reason" and isinstance(kv, ast.Constant) and kv.value}
        used |= {"recon_high", "recon_low", "no_daily"}   # `reconcile` / `clean_day` 以元组返回，不在字典里
        assert used | {"not_wired"} == set(VP.REASONS) | set(VP.DAY_REASONS), used ^ (set(VP.REASONS) | set(VP.DAY_REASONS))


# ───────────────────────────── 第二期：5 / 60 分钟线（v0.45.837）
def _hours(vols, px=100.0):
    """一天的 60 分钟线：09:30、10:30 … 每根给定的量。"""
    return [_bar(f"{9 + k:02d}:30", px, v, width=2.0) for k, v in enumerate(vols)]


class TestCoarseIntervals:
    def test_intervals_and_windows_are_consistent(self):
        for w, spec in VP.WINDOWS.items():
            assert spec["interval"] in VP.INTERVALS and spec["label"]
        assert VP.INTERVALS["1m"]["today"] and not VP.INTERVALS["5m"]["today"] and not VP.INTERVALS["60m"]["today"]
        assert VP.INTERVALS["5m"]["lookback"] < 60                   # Yahoo 5 分钟线 60 天
        assert VP.WINDOWS["100d"]["days"] <= 118                      # 日线只有 120 根（共享入口），60 分钟线每天都要对账

    def test_five_minute_real_spike_is_not_taken_for_a_cumulative(self):
        """BILI 2026-10-08 实测（千股）：10:15 那根 227 是真放量——含开盘只到此前累计 359 的 0.63（累计值应 ≈ 1.0）、整天对账 0.92
        正常。第二道判据门槛若按「30 分钟 = 6 根」设，它对不含开盘的 168 是 1.35 倍、会被误删；按根数设（12 根）不会。"""
        vols = [191, 53, 37, 20, 14, 9, 15, 11, 9, 227, 15, 17, 26] + [20] * 20
        rows = [_bar(f"{9 + (30 + 5 * k) // 60:02d}:{(30 + 5 * k) % 60:02d}", 15.0, v * 1000.0) for k, v in enumerate(vols)]
        _, c = VP.flag_cumulative(rows, min_prior_ex=VP.INTERVALS["5m"]["min_prior_ex"])
        assert c["cumulative"] == 0
        _, c6 = VP.flag_cumulative(rows, min_prior_ex=6)
        assert c6["cumulative"] == 1                                  # 对照：6 根确实误删

    def test_five_minute_second_rule_still_catches_an_inflated_open_case(self):
        """11-11 形状搬到 5 分钟线：开盘那根偏大，累计值对「含开盘」够不着，对「不含开盘」够得着——开盘后第 14 根时第二道要接住。"""
        rows = _day(n=40, vol=1000.0, open_vol=60000.0)
        bad = _with_cumulative(rows, 14)
        bad[14]["volume"] -= 60000.0 * 0.6
        _, c5 = VP.flag_cumulative(bad, min_prior_ex=VP.INTERVALS["5m"]["min_prior_ex"])
        _, c_none = VP.flag_cumulative(bad, min_prior_ex=None)
        assert c5["cumulative"] == 1 and c_none["cumulative"] == 0

    def test_sixty_minute_day_that_reconciles_is_not_screened(self):
        """BILI 实测形状：收盘前那根顶得上此前几小时的合计，但整天对得上 ⇒ 不洗（逐根判会把它当累计值误删）。"""
        rows = _hours([300, 150, 100, 100, 120, 150, 900])            # 合计 1820，最后一根 ≥ 此前 820 × 0.85
        cleaned, cnt, why = VP.clean_day(rows, 2000.0, "60m")
        assert why is None and cnt["cumulative"] == 0 and cnt["screened"] is False
        assert VP.day_total(cleaned) == 1820
        _, c_always = VP.flag_cumulative(rows)                       # 对照：逐根判确实会误删
        assert c_always["cumulative"] == 1

    def test_sixty_minute_day_that_does_not_reconcile_is_screened(self):
        rows = _hours([300, 150, 100, 100, 650, 150, 120])           # 14:30 那根是此前累计（650）⇒ 合计 1570 vs 日线 1100
        cleaned, cnt, why = VP.clean_day(rows, 1100.0, "60m")
        assert why is None and cnt["screened"] and cnt["cumulative"] == 1 and VP.day_total(cleaned) == 920

    def test_sixty_minute_cumulative_right_after_a_zero_bar_is_caught(self):
        """NVDA 2026-07-30 实测形状（百万股）：33.8, 19.0, 0, 74.5, 7.6, 10.4, 11.9，日线 129.0——第 4 根是累计值，此前只接受了
        2 根；1 / 5 分钟线的门槛（3 根）会漏，60 分钟线只在整天对不上时才判、门槛放到 1。"""
        rows = _hours([33.8, 19.0, 0, 74.5, 7.6, 10.4, 11.9])
        cleaned, cnt, why = VP.clean_day(rows, 129.0, "60m")
        assert cnt["screened"] and cnt["cumulative"] == 1 and cnt["no_volume"] == 1
        ratio, why2 = VP.reconcile(VP.day_total(cleaned), 129.0)
        assert why2 is None and ratio == pytest.approx(82.7 / 129.0)
        _, c3 = VP.flag_cumulative(rows, min_prior=3)
        assert c3["cumulative"] == 0                                 # 对照：门槛 3 根确实漏

    def test_sixty_minute_day_without_daily_is_not_used(self):
        _, _, why = VP.clean_day(_hours([300, 150, 100, 100, 120, 150, 200]), None, "60m")
        assert why == "no_daily"
        out = VP.assemble({"2026-11-24": _hours([300] * 7)}, ["2026-11-24"], {}, interval="60m")
        assert out["days"][0]["reason"] == "no_daily" and not out["days"][0]["used"]

    def test_sixty_minute_open_bar_is_in_the_profile(self):
        day = _hours([5000, 100, 100, 100, 100, 100, 100], px=100.0)
        day[0].update({"low": 120.0, "high": 121.0, "open": 120.5, "close": 120.5})   # 开盘那小时在 120
        # 一天 7 根，凑够 MIN_BARS 要很多天
        many = {f"2026-{m:02d}-{dd:02d}": [dict(r) for r in day] for m in (9, 10) for dd in range(1, 29)}
        dv = {d: 5600.0 for d in many}
        out = VP.assemble(many, sorted(many), dv, interval="60m")
        assert out["available"] and out["open_excluded"] is False and out["open_volume_excluded"] == 0
        assert 120 <= out["poc"] <= 121                              # 开盘那小时的量在分布里

    def test_window_without_a_day_count_takes_everything_in_the_lookback(self):
        desc = ["2026-11-27", "2026-11-25", "2026-10-03", "2026-10-02"]
        assert VP.window_days(desc, None, "2026-11-30", 58) == (["2026-10-03", "2026-11-25", "2026-11-27"], False)

    def test_complete_day_of_a_closing_auction_heavy_ticker_is_kept(self):
        """JNJ / COST：390 根一根不缺的日子，盘中合计只有日线的 0.48–0.7（收盘集合竞价大）⇒ 不判「缺了一大段」；
        2026-01-30 那种只剩一两个小时的（0.10–0.21）照样不用。"""
        assert VP.reconcile(48.0, 100.0) == (0.48, None)
        assert VP.reconcile(15.0, 100.0)[1] == "recon_low"


# ───────────────────────────── 服务
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class _Recorder:
    """注入的取数函数：记下每次要的 [起, 止)，按日子给合成分钟线。"""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __call__(self, t, start, end, interval="1m"):
        self.calls.append((start, end))
        if self.fail and self.fail(start):
            return {}, {"reason": "rate_limited", "retry_after_sec": 120}
        d0, d1 = datetime.fromisoformat(start).date(), datetime.fromisoformat(end).date()
        days = [(d0 + pd.Timedelta(days=k)).isoformat() for k in range((d1 - d0).days)]
        return {d: _day() for d in days if datetime.fromisoformat(d).weekday() < 5}, {"reason": None}


def _svc(tmp_path, fn, *, clock=None, bars=None, now=NOW):
    return AlphaBotService(state_dir=tmp_path, bars_fn=lambda t: bars or {"available": False, "bars": []},
                           vprofile_fn=fn, now_fn=lambda: now, clock=clock or _Clock())


class TestService:
    def test_five_days_with_today(self, tmp_path):
        rec = _Recorder()
        out = _svc(tmp_path, rec).volume_profile("NVDA", "5d")
        assert out["available"] and out["wanted_days"] == ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30"]
        assert out["n_days_used"] == 5 and "2026-11-26" not in out["wanted_days"]          # 感恩节
        for s, e in rec.calls:
            assert (datetime.fromisoformat(e) - datetime.fromisoformat(s)).days <= VP.CHUNK_CAL_DAYS

    def test_past_days_are_fetched_once_today_only_after_the_ttl(self, tmp_path):
        rec, clock = _Recorder(), _Clock()
        s = _svc(tmp_path, rec, clock=clock)
        s.volume_profile("NVDA", "5d")
        n = len(rec.calls)
        s.volume_profile("NVDA", "5d")
        assert len(rec.calls) == n                                   # 全在缓存里
        clock.t += VPROFILE_TTL_TODAY_SEC + 1
        s.volume_profile("NVDA", "5d")
        assert rec.calls[n:] == [("2026-11-30", "2026-12-01")]       # 只重取今天

    def test_rate_limit_stops_later_chunks_and_says_partial(self, tmp_path):
        rec = _Recorder(fail=lambda start: start >= "2026-11-17")
        out = _svc(tmp_path, rec).volume_profile("NVDA", "20d")
        assert out["available"] and out["partial"] == {"reason": "rate_limited", "retry_after_sec": 120}
        assert len([c for c in rec.calls if c[0] >= "2026-11-17"]) == 1      # 被拒之后不再发
        assert out["n_days_used"] < out["n_days_wanted"]
        assert {d["reason"] for d in out["days"] if not d["used"]} == {"fetch_failed"}

    def test_nothing_fetched_reports_the_fetch_reason(self, tmp_path):
        out = _svc(tmp_path, _Recorder(fail=lambda s: True)).volume_profile("NVDA", "5d")
        assert out["available"] is False and out["reason"] == "rate_limited" and out["retry_after_sec"] == 120

    def test_daily_bars_reconcile_past_days_but_not_today(self, tmp_path):
        bars = {"available": True, "source": "twelve_data",
                "bars": [{"date": d, "close": 100.0, "volume": 139000.0 / 3}
                         for d in ("2026-11-24", "2026-11-25", "2026-11-30")]}
        out = _svc(tmp_path, _Recorder(), bars=bars).volume_profile("NVDA", "5d")
        by = {d["date"]: d for d in out["days"]}
        assert by["2026-11-24"]["reason"] == "recon_high"             # 分钟线 13.9 万 vs 日线 4.6 万
        assert by["2026-11-30"]["used"] and by["2026-11-30"]["ratio"] is None     # 今天不对账
        assert by["2026-11-23"]["used"] and by["2026-11-23"]["ratio"] is None     # 日线没有这一天
        assert out["daily_source"] == "twelve_data"

    def test_the_running_minute_of_today_is_dropped(self, tmp_path):
        def fn(t, start, end, interval="1m"):
            return {"2026-11-30": _day(n=200)}, {"reason": None}       # 09:30 起 200 根，含 12:00 之后的
        s = AlphaBotService(state_dir=tmp_path, bars_fn=lambda t: {"available": False}, vprofile_fn=fn,
                            now_fn=lambda: NOW, clock=_Clock())
        s.volume_profile("NVDA", "5d")
        rows = s._vprofile_days[("NVDA", "1m", "2026-11-30")][1]
        assert rows[-1]["t"] < "12:00" and len(rows) == 150

    def test_injected_bars_without_fn_never_reaches_the_network(self, tmp_path):
        s = AlphaBotService(state_dir=tmp_path, bars_fn=lambda t: {"available": False}, now_fn=lambda: NOW)
        assert s.volume_profile("NVDA")["reason"] == "not_wired"

    def test_unknown_window_falls_back(self, tmp_path):
        assert _svc(tmp_path, _Recorder()).volume_profile("NVDA", "99d")["window"] == VP.DEFAULT_WINDOW

    def test_demo_draws_without_network(self, tmp_path):
        s = AlphaBotService(state_dir=tmp_path, demo=True, now_fn=lambda: NOW, clock=_Clock())
        out = s.volume_profile("NVDA", "5d")
        assert out["available"] and out["source"] == "demo" and out["n_days_used"] == 5

    def test_before_the_first_minute_today_is_not_wanted(self, tmp_path):
        early = datetime(2026, 11, 30, 9, 30, 20, tzinfo=ET)
        out = _svc(tmp_path, _Recorder(), now=early).volume_profile("NVDA", "5d")
        assert "2026-11-30" not in out["wanted_days"]

    def test_twenty_day_window_before_the_open_says_it_was_cut(self, tmp_path):
        """11-30 开盘前往回 29 天只有 19 个交易日（含感恩节）：20 日窗口实为 19 天，页面要说「被截短」。"""
        early = datetime(2026, 11, 30, 9, 0, tzinfo=ET)
        out = _svc(tmp_path, _Recorder(), now=early).volume_profile("NVDA", "20d")
        assert len(out["wanted_days"]) == 19 and out["lookback_cut"] is True

    def test_today_fetched_intraday_is_refetched_after_midnight(self, tmp_path):
        """盘中取的「今天」只是半天：过了午夜它变成过去的日子，但不能就此当定稿（否则对账偏低、整天被扔到重启为止）。"""
        state, rec, clock = {"now": NOW}, _Recorder(), _Clock()
        s = AlphaBotService(state_dir=tmp_path, bars_fn=lambda t: {"available": False}, vprofile_fn=rec,
                            now_fn=lambda: state["now"], clock=clock)
        s.volume_profile("NVDA", "5d")
        state["now"], clock.t = datetime(2026, 12, 1, 12, 0, tzinfo=ET), clock.t + 86400
        n = len(rec.calls)
        s.volume_profile("NVDA", "5d")
        assert any(a <= "2026-11-30" < b for a, b in rec.calls[n:])
        assert not any(a <= "2026-11-25" < b for a, b in rec.calls[n:])   # 在之后才取的过去日子仍是定稿
        m = len(rec.calls)
        clock.t += 60
        s.volume_profile("NVDA", "5d")
        assert not any(a <= "2026-11-30" < b for a, b in rec.calls[m:])   # 12-01 取到的 11-30 是定稿了

    def test_an_empty_answer_is_not_cached_forever(self, tmp_path):
        """请求成功但没给数据（Yahoo 一时没给）的日子按 TTL 重取，不能缓存成「永远没有」。"""
        calls, clock = [], _Clock()

        def fn(t, start, end, interval="1m"):
            calls.append(start)
            return ({}, {"reason": None, "empty": True}) if len(calls) == 1 else _Recorder()(t, start, end)
        s = _svc(tmp_path, fn, clock=clock)
        assert s.volume_profile("NVDA", "5d")["n_days_used"] < 5
        clock.t += VPROFILE_TTL_TODAY_SEC + 1
        assert s.volume_profile("NVDA", "5d")["n_days_used"] == 5

    def test_coarse_windows_pick_their_interval_and_skip_today(self, tmp_path):
        """「近 2 个月」走 5 分钟线、「近 100 日」走 60 分钟线；两者都只用收完的日子（今天不取）。"""
        seen = []

        def fn(t, start, end, interval="1m"):
            seen.append((interval, start, end))
            return _Recorder()(t, start, end, interval)
        s = _svc(tmp_path, fn)
        two = s.volume_profile("NVDA", "2mo")
        assert two["interval"] == "5m" and two["includes_today"] is False and "2026-11-30" not in two["wanted_days"]
        assert two["wanted_days"][0] >= "2026-10-03" and len(two["wanted_days"]) >= 38   # 回溯 58 个日历日内的全部交易日
        assert {iv for iv, _, _ in seen} == {"5m"}
        for _, a, b in seen:
            assert (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days <= VP.INTERVALS["5m"]["chunk"]
            assert a >= "2026-10-02"                                  # Yahoo 5 分钟线只给 60 天
        seen.clear()
        hund = s.volume_profile("NVDA", "100d")
        assert hund["interval"] == "60m" and len(hund["wanted_days"]) == 100 and "2026-11-30" not in hund["wanted_days"]
        assert {iv for iv, _, _ in seen} == {"60m"} and len(seen) == 1           # 一次请求
        assert {d["reason"] for d in hund["days"]} == {"no_daily"}                # 没给日线 ⇒ 60 分钟线判不了、不用
        assert hund["available"] is False

    def test_hundred_day_window_reconciles_every_day_against_the_daily_bars(self, tmp_path):
        days = []
        d = datetime(2026, 11, 27).date()
        while len(days) < 130:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d -= pd.Timedelta(days=1)
        bars = {"available": True, "source": "twelve_data",
                "bars": [{"date": x, "close": 100.0, "volume": 139000.0 / 0.85} for x in days]}
        out = _svc(tmp_path, _Recorder(), bars=bars).volume_profile("NVDA", "100d")
        used = [x for x in out["days"] if x["used"]]
        assert out["available"] and out["open_excluded"] is False
        assert len(used) >= 95 and all(x["ratio"] == pytest.approx(0.85, abs=0.01) for x in used)

    def test_intervals_have_separate_caches(self, tmp_path):
        rec = _Recorder()
        s = _svc(tmp_path, rec)
        s.volume_profile("NVDA", "5d")
        n = len(rec.calls)
        s.volume_profile("NVDA", "2mo")
        assert len(rec.calls) > n                                    # 1 分钟线缓存不冒充 5 分钟线

    def test_days_beyond_the_lookback_are_pruned(self, tmp_path):
        state = {"now": NOW}
        s = AlphaBotService(state_dir=tmp_path, bars_fn=lambda t: {"available": False}, vprofile_fn=_Recorder(),
                            now_fn=lambda: state["now"], clock=_Clock())
        s.volume_profile("NVDA", "5d")
        state["now"] = datetime(2027, 1, 15, 12, 0, tzinfo=ET)
        s.volume_profile("NVDA", "5d")
        assert all(d >= "2026-12-17" for (_, _, d) in s._vprofile_days)


class TestRouteAndPage:
    def test_route_is_served(self, tmp_path):
        from starlette.testclient import TestClient
        from alphabot.server import create_app
        c = TestClient(create_app(_svc(tmp_path, _Recorder()), port=8765), base_url="http://127.0.0.1:8765")
        r = c.get("/api/volume-profile/NVDA?window=20d")
        assert r.status_code == 200 and r.json()["window"] == "20d" and r.json()["available"]

    def test_method_carries_the_rules_the_help_page_reads(self, tmp_path):
        m = _svc(tmp_path, _Recorder()).meta_texts()
        assert m["volume_profile"] == VP.RULES
        help_js = (REPO / "alphabot/static/pages/help.js").read_text(encoding="utf-8")
        for key in ("cum_ratio", "recon_lo", "recon_hi", "hvn_x", "lvn_x", "value_area", "intervals"):
            assert f"vp.{key}" in help_js, key

    def test_glossary_is_shown_next_to_the_cards(self):
        """读数卡下面常显名词说明（不折叠）：POC / VAH / VAL / HVN / LVN 都要讲到，且写明「没检验过」。"""
        page = (REPO / "alphabot/static/pages/price_profile.js").read_text(encoding="utf-8")
        assert "summary, glossary(p, R), el" in page
        body = page[page.index("function glossary("):]
        body = body[:body.index("\n}\n")]
        assert "li(`VAH（" in body and "li(`VAL（" in body            # 各自单独一条，不夹在「价值区」那句里
        for word in ("POC", "VAH", "VAL", "Value Area High", "Value Area Low", "HVN", "LVN", "没检验过"):
            assert word in body, word

    def test_page_is_wired_and_has_no_inline_style_or_timers(self):
        page = (REPO / "alphabot/static/pages/price_profile.js").read_text(encoding="utf-8")
        ticker = (REPO / "alphabot/static/pages/ticker.js").read_text(encoding="utf-8")
        assert "style=" not in page and "setTimeout" not in page and "setInterval" not in page
        assert ticker.count("profilePanel(profBox, t, alive)") == 2      # 日线取到 / 取不到两条分支都画
        assert "/api/volume-profile/" in page
        import re
        opts = re.search(r"const WINDOW_OPTS = \[(.*?)\];", page).group(1)
        assert set(re.findall(r'\["(\w+)", "', opts)) == set(VP.WINDOWS)        # 按钮与服务端窗口一一对应
