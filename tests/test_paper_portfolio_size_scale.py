"""纸面组合单笔规模的按日期生效缩放（v0.45.852，`CONFIG["size_scale_schedule"]`）。

要守住的三件事：
1. **生效日之前逐字节不变**——`experiments/fg_exposure_gate_forward_test.py` 的自证靠「现行 CONFIG 重放 =
   生产当时记下的仓位金额」，缩放漏到旧日期上那条预注册检验就恒「无法判定」；
2. 生效日当天起最终仓位 ×mult，且**在仓位记录里看得见**（sizing / rationale / 卡片规则行）；
3. 表写坏了当天就炸，不等到有候选要开仓。

日期一律显式传 `as_of`，不读真实钟。改 CONFIG 只在顶层键上 setitem（`run_replay` 的 finally 会整体换嵌套对象）。
"""

import pytest

import paper_portfolio as pp

NAV = 50_000.0
EFFECTIVE = "2026-12-04"
SNAP = {"ticker": "TSLA", "direction": "bullish", "entry_price": 100.0, "composite_score": 7.8}


@pytest.fixture(autouse=True)
def _fixed_inputs(monkeypatch):
    pp._VOL_ANN_CACHE.clear()
    monkeypatch.setitem(pp.CONFIG, "sizing_mode", "vol_target")
    monkeypatch.setattr(pp, "_size_multiplier", lambda ticker, closed: 1.0)
    monkeypatch.setattr(pp, "_lookup_vol_ann", lambda ticker, as_of, db_path=None: 35.0)   # σ=35% ⇒ high 5% NAV
    yield
    pp._VOL_ANN_CACHE.clear()


def _open(as_of, snap=SNAP):
    return pp._open_position(dict(snap), NAV, as_of, {}, [])


class TestShippedSchedule:
    """钉住实际发布的那张表：生效日与倍数是用户 2026-12-03 定的，改它要先问。"""

    def test_shipped_value(self):
        assert pp.CONFIG["size_scale_schedule"] == [{"from": EFFECTIVE, "mult": 0.5}]

    def test_day_before_is_untouched(self):
        pos = _open("2026-12-03")
        assert pos.size_usd == pytest.approx(NAV * 0.05)
        assert "scale" not in pos.sizing and "scale" not in pos.rationale

    def test_effective_day_is_halved_and_visible(self):
        pos = _open(EFFECTIVE)
        assert pos.size_usd == pytest.approx(NAV * 0.025)
        assert pos.sizing.endswith(",scale×0.50") and pos.sizing in pos.rationale
        assert pos.shares == pytest.approx(pos.size_usd / 100.0, abs=1e-3)

    def test_forward_window_start_is_untouched(self):
        """F&G 前瞻窗口首日（2026-09-16）与窗口内任何旧日期：与没有这张表时逐字节相同。"""
        with_table = _open("2026-09-16")
        pp.CONFIG["size_scale_schedule"], saved = [], pp.CONFIG["size_scale_schedule"]
        try:
            without = _open("2026-09-16")
        finally:
            pp.CONFIG["size_scale_schedule"] = saved
        assert with_table == without


class TestEquivalentToHalvingTheThreeNumbers:
    """×0.5 = target / min / max 同时减半（钳位线性）。三种 σ 各落在钳位下限、中段、上限。"""

    @pytest.mark.parametrize("sigma", [200.0, 35.0, 10.0])
    @pytest.mark.parametrize("conf_score", [7.8, 6.6])
    def test_same_dollars(self, monkeypatch, sigma, conf_score):
        monkeypatch.setattr(pp, "_lookup_vol_ann", lambda ticker, as_of, db_path=None: sigma)
        snap = dict(SNAP, composite_score=conf_score)
        scaled = _open(EFFECTIVE, snap)
        vt = pp.CONFIG["vol_target"]
        monkeypatch.setitem(pp.CONFIG, "size_scale_schedule", [])
        monkeypatch.setitem(pp.CONFIG, "vol_target", {
            **vt, "target_position_vol_pct": vt["target_position_vol_pct"] / 2,
            "size_pct_min": vt["size_pct_min"] / 2, "size_pct_max": vt["size_pct_max"] / 2})
        halved = _open(EFFECTIVE, snap)
        if scaled is None or halved is None:      # 低置信两边都不开
            assert scaled is None and halved is None
            return
        assert scaled.size_usd == pytest.approx(halved.size_usd, abs=0.01)
        assert scaled.shares == pytest.approx(halved.shares, abs=1e-4)


class TestScheduleSemantics:

    def test_latest_applicable_entry_wins(self, monkeypatch):
        monkeypatch.setitem(pp.CONFIG, "size_scale_schedule", [
            {"from": "2027-02-01", "mult": 1.0}, {"from": "2026-12-04", "mult": 0.5}])   # 故意乱序
        assert pp._size_scale("2026-12-03") == (1.0, "")
        assert pp._size_scale("2026-12-04") == (0.5, ",scale×0.50")
        assert pp._size_scale("2027-01-31") == (0.5, ",scale×0.50")
        assert pp._size_scale("2027-02-01") == (1.0, "")       # 恢复 = 再加一条 1.0，不删旧条目

    @pytest.mark.parametrize("table", [None, []])
    def test_missing_or_empty_means_no_scaling(self, monkeypatch, table):
        if table is None:
            monkeypatch.delitem(pp.CONFIG, "size_scale_schedule")
        else:
            monkeypatch.setitem(pp.CONFIG, "size_scale_schedule", table)
        assert pp._size_scale(EFFECTIVE) == (1.0, "")
        assert _open(EFFECTIVE).size_usd == pytest.approx(NAV * 0.05)

    def test_applies_in_tier_mode_too(self, monkeypatch):
        monkeypatch.setitem(pp.CONFIG, "sizing_mode", "tier")
        assert _open("2026-12-03").size_usd == pytest.approx(NAV * 0.05)
        pos = _open(EFFECTIVE)
        assert pos.size_usd == pytest.approx(NAV * 0.025) and pos.sizing == "tier,scale×0.50"

    def test_stacks_with_fg_gate(self, monkeypatch):
        monkeypatch.setitem(pp.CONFIG, "fg_exposure_gate",
                            {**pp.CONFIG["fg_exposure_gate"], "enabled": True})
        pos = pp._open_position(dict(SNAP), NAV, EFFECTIVE, {}, [], market_fear_greed={"value": 90.0, "is_cnn": True})
        assert pos.size_usd == pytest.approx(NAV * 0.05 * 0.5 * 0.5)
        assert "fg_extreme_greed" in pos.sizing and pos.sizing.endswith(",scale×0.50")

    def test_run_replay_override_reaches_it(self, monkeypatch, tmp_path):
        """`run_replay({"size_scale_schedule": []})` 是对照「没有缩放」的入口；跑完生产 CONFIG 原样恢复。"""
        seen = []
        monkeypatch.setattr(pp, "run_for_date", lambda d, verbose=False: seen.append(pp._size_scale(d)))
        pp.run_replay({"size_scale_schedule": []}, tmp_path / "sb", dates=[EFFECTIVE])
        assert seen == [(1.0, "")]
        assert pp.CONFIG["size_scale_schedule"] == [{"from": EFFECTIVE, "mult": 0.5}]


class TestBadTableFailsLoudly:

    BAD = [
        "0.5",                                              # 不是列表
        [0.5],                                              # 条目不是 dict
        [{"from": EFFECTIVE}],                              # 缺键
        [{"from": EFFECTIVE, "mult": 0.5, "note": "x"}],    # 多键
        [{"from": "2026-12-4", "mult": 0.5}],               # 日期不规范（字符串比较会错位）
        [{"from": "12/04/2026", "mult": 0.5}],
        [{"from": 20261204, "mult": 0.5}],
        [{"from": EFFECTIVE, "mult": 0}],                   # 0 = 不开仓，不是缩放
        [{"from": EFFECTIVE, "mult": -0.5}],
        [{"from": EFFECTIVE, "mult": 1.5}],                 # 这张表只许收
        [{"from": EFFECTIVE, "mult": float("nan")}],
        [{"from": EFFECTIVE, "mult": float("inf")}],
        [{"from": EFFECTIVE, "mult": True}],                # bool 是 int 子类
        [{"from": EFFECTIVE, "mult": "0.5"}],
        [{"from": EFFECTIVE, "mult": 0.5}, {"from": EFFECTIVE, "mult": 1.0}],   # 同日两条
    ]

    @pytest.mark.parametrize("table", BAD)
    def test_validate_raises(self, monkeypatch, table):
        monkeypatch.setitem(pp.CONFIG, "size_scale_schedule", table)
        with pytest.raises(ValueError, match="size_scale_schedule"):
            pp._validate_size_scale_schedule()

    def test_run_for_date_rejects_before_reading_state(self, monkeypatch):
        """没有候选要开仓的日子也必须炸：校验在读状态之前。"""
        monkeypatch.setitem(pp.CONFIG, "size_scale_schedule", [{"from": EFFECTIVE, "mult": 2.0}])
        monkeypatch.setattr(pp, "_load_meta", lambda: pytest.fail("校验必须发生在读状态之前"))
        with pytest.raises(ValueError, match="size_scale_schedule"):
            pp.run_for_date("2026-09-02")


class TestCardShowsIt:

    def test_rule_text_lists_the_schedule(self):
        txt = pp._sizing_rule_text()
        assert "波动率目标" in txt and f"{EFFECTIVE} 起新仓规模 ×0.5" in txt

    def test_tier_text_lists_it_too(self, monkeypatch):
        monkeypatch.setitem(pp.CONFIG, "sizing_mode", "tier")
        assert f"{EFFECTIVE} 起新仓规模 ×0.5" in pp._sizing_rule_text()

    def test_empty_schedule_leaves_text_as_before(self, monkeypatch):
        monkeypatch.setitem(pp.CONFIG, "size_scale_schedule", [])
        assert pp._sizing_rule_text() == pp._sizing_base_rule_text()
