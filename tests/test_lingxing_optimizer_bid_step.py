"""降bid 的「单步封顶」方向修正（回归）。

旧公式 ``min(ideal, cur*(1-step))`` 在 ideal 远低于 cur 时一步降掉超过 step
（如 cur=1.0, ideal=0.5, step=0.15 → 0.50，降幅 50%），与规则文案「单步≤15%」矛盾。
新公式 ``max(floor, max(ideal, cur*(1-step)))``：降幅 ≤ step；ideal 高于步长上限时
直接落到 ideal；floor 只会抬高结果（收紧降幅），不会放大降幅。
"""
from __future__ import annotations

import pytest


@pytest.fixture()
def patched(cortex_home, monkeypatch):
    from cortex_agent import lingxing_optimizer as opt

    kw_rows_by_date: dict = {}
    bids: list = []
    settings: dict = {}

    def fake_fetch(name, params):
        if name == "sp_keyword_report":
            return kw_rows_by_date.get(params.get("report_date"), [])
        if name == "sp_keywords":
            return bids
        if name == "asin_profit":
            return [{"grossRate": "40"}]
        return []

    monkeypatch.setattr(opt, "fetch_dataset", fake_fetch)
    # 只覆盖本用例关心的 settings，其余回落 _DEFAULTS（同 test_brand_term_is_blocked_in_engine 的做法）
    monkeypatch.setattr(opt, "_cfg", lambda k: settings.get(k, opt._DEFAULTS.get(k)))
    return opt, kw_rows_by_date, bids, settings


def _reduce_candidate(opt, holder, bids, settings, *, cur, ideal, step=0.15,
                      floor=None, target=0.5, kid="K1"):
    """构造一条高 ACOS 关键词，返回引擎给出的降bid候选。"""
    from cortex_agent.lingxing_optimizer import _window_dates

    settings["lingxing_target_acos_override"] = target
    settings["lingxing_bid_step_pct"] = step * 100
    if floor is not None:
        settings["lingxing_bid_floor"] = floor

    clicks = 20                                  # ≥ bid_min_clicks(15)
    sales = ideal / target * clicks              # RPC = ideal/target → ideal = RPC×target
    cost = sales * target * 1.5                  # ACOS = 1.5×target > target → 走降bid
    holder[_window_dates(30, 2)[0]] = [
        {"keyword_id": kid, "keyword_text": "kw " + kid, "campaign_id": "C1",
         "clicks": clicks, "orders": 2, "cost": cost, "sales": sales},
    ]
    bids[:] = [{"keyword_id": kid, "bid": cur}]
    res = opt.run_store(1876, days=30)
    cands = [c for c in res["candidates"] if c["lever"] == "降bid" and c["target_id"] == kid]
    assert len(cands) == 1, res["candidates"]
    return cands[0]


def test_drop_is_capped_at_one_step(patched):
    """cur=1.0, ideal=0.5, step=0.15：不得降到 0.50，至少保留 0.85。"""
    opt, holder, bids, settings = patched
    c = _reduce_candidate(opt, holder, bids, settings, cur=1.0, ideal=0.5)
    assert c["proposed"]["bid"] >= 0.85
    # 降幅不超过 step（留一点浮点余量）
    assert 1.0 - c["proposed"]["bid"] <= 0.15 + 1e-6


def test_ideal_above_step_cap_is_kept(patched):
    """ideal 高于步长上限（0.95 > 0.85）时直接落到 ideal，不受旧 min() 的深降拖累。"""
    opt, holder, bids, settings = patched
    c = _reduce_candidate(opt, holder, bids, settings, cur=1.0, ideal=0.95)
    assert c["proposed"]["bid"] == 0.95


def test_floor_holds_without_widening_drop(patched):
    """floor=0.9 高于步长上限 0.85：结果被 floor 托住（=0.9），降幅反而更小，不得被放大。"""
    opt, holder, bids, settings = patched
    c = _reduce_candidate(opt, holder, bids, settings, cur=1.0, ideal=0.5, floor=0.9)
    assert c["proposed"]["bid"] == 0.9          # 生效时恰为 floor（既不高于也不低于它）
    assert c["proposed"]["bid"] >= 0.9          # floor 是下限，绝不被击穿
    assert 1.0 - c["proposed"]["bid"] <= 0.15 + 1e-6


def test_small_bid_rounding_never_breaks_step_cap(patched):
    """cur=0.10, step=15%：下限 0.085 四舍五入到分是 0.08（-20%），必须向上取到 0.09。"""
    opt, holder, bids, settings = patched
    c = _reduce_candidate(opt, holder, bids, settings, cur=0.1, ideal=0.01)
    proposed = c["proposed"]["bid"]
    assert proposed >= 0.1 * 0.85 - 1e-9
    assert 0.1 - proposed <= 0.1 * 0.15 + 1e-9
