"""Card 11：amazon/shadow.py 的 TDD 回归测试（E09 误否、E10 去重隔离、三分支边界与汇总口径）。"""

from __future__ import annotations

import math

import pytest

from cortex_agent.amazon.shadow import (
    dedup_key,
    deduplicate_records,
    evaluate_action,
    normalize_target,
    summarize_shadow_report,
)

TARGET = 0.30
HUGE = 10**400
BASE_RECORD = {"sid": "s1", "campaign_id": "c1", "target": "blue mug", "action_type": "negative_exact"}


def _neg(**kwargs):
    params = {"target_acos": TARGET, "after_spend": 10.0, "after_orders": 0, "after_acos": None}
    params.update(kwargs)
    return evaluate_action("negative_exact", **params)


def _reduce(**kwargs):
    params = {"before_acos": 0.4, "after_acos": 0.3, "order_change_pct": -10, "impression_change_pct": 0}
    params.update(kwargs)
    return evaluate_action("reduce_bid", **params)


def _scale(**kwargs):
    params = {"target_acos": TARGET, "after_acos": TARGET, "order_change_pct": 10, "spend_change_pct": 0}
    params.update(kwargs)
    return evaluate_action("scale_up", **params)


# ---- E09：被建议否定的词 7 天后出单 → 误否必须可见，不能只报喜 -----------------


def test_e09_false_negative_is_loss_with_missed_orders_and_visible_rate():
    loss = _neg(after_spend=12.5, after_orders=3, after_acos=TARGET * 1.2)
    assert loss["status"] == "LOSS"
    assert loss["missed_orders"] == 3
    assert loss["net_saved_amount"] == 0

    win = _neg(after_spend=8.0, after_orders=0)
    neutral = _neg(after_spend=6.0, after_orders=2, after_acos=TARGET * 1.5)
    assert neutral["status"] == "NEUTRAL"
    summary = summarize_shadow_report([loss, win, neutral])["USD"]
    assert summary["missed_orders"] == 3
    assert summary["false_negative_actions"] == 1
    assert summary["negative_exact_total"] == 3
    assert summary["false_negative_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert summary["win_rate"] == 0.5


# ---- E10：同一词在两个 Campaign → 按 campaign_id 隔离；同 campaign 跨周期只算一次 ----


def test_e10_two_campaigns_are_isolated_and_cross_period_duplicates_collapse():
    records = [
        {"sid": "s1", "campaign_id": "c1", "target": "  Blue   Mug ", "action_type": "negative_exact", "spend": 1},
        {"sid": "s1", "campaign_id": "c2", "target": "blue mug", "action_type": "negative_exact", "spend": 2},
        {"sid": "s1", "campaign_id": "c1", "target": "BLUE MUG", "action_type": "Negative_Exact", "spend": 3},
    ]
    kept = deduplicate_records(records)
    assert len(kept) == 2
    assert {row["campaign_id"] for row in kept} == {"c1", "c2"}
    assert [row["spend"] for row in kept] == [1, 2]  # 首次出现保留，绝不跨周期累加


# ---- 去重键：四元组每维都参与；归一化；非法输入不崩溃 ---------------------------


@pytest.mark.parametrize(
    "field, value",
    [("sid", "s2"), ("campaign_id", "c2"), ("target", "blue mug xl"), ("action_type", "reduce_bid")],
)
def test_dedup_key_uses_all_four_dimensions(field, value):
    base = dict(BASE_RECORD)
    other = {**base, field: value}
    assert dedup_key(base) != dedup_key(other)
    assert len(deduplicate_records([base, other])) == 2


def test_normalize_target_strips_lowercases_and_collapses_whitespace():
    assert normalize_target("  Blue\tMUG \n") == "blue mug"
    assert normalize_target("蓝 色 杯 子") == "蓝 色 杯 子"
    assert normalize_target(None) == ""
    assert normalize_target(123) == "123"


def test_dedup_key_is_normalized_and_merges_variants():
    assert dedup_key({**BASE_RECORD, "target": " Blue  MUG ", "action_type": " Negative_Exact "}) == (
        "s1", "c1", "blue mug", "negative_exact",
    )
    first = {**BASE_RECORD, "target": " Blue   Mug "}
    second = {**BASE_RECORD, "target": "blue mug", "action_type": " Negative_Exact "}
    assert deduplicate_records([first, second]) == [first]


def test_deduplicate_ignores_non_mapping_records():
    assert deduplicate_records([None, "x", 1, BASE_RECORD]) == [BASE_RECORD]
    assert deduplicate_records(None) == []


def test_non_string_targets_are_stringified_and_never_merge():
    first = {**BASE_RECORD, "target": 123}
    second = {**BASE_RECORD, "target": 456}
    assert dedup_key(first) != dedup_key(second)
    assert len(deduplicate_records([first, second])) == 2


# ---- negative_exact：WIN / LOSS / NEUTRAL 与 1.2 倍边界 ------------------------


@pytest.mark.parametrize(
    "spend, orders, acos, status, saved, missed",
    [
        (10.0, 0, None, "WIN", 10.0, 0),
        (10.0, 3, TARGET * 1.2, "LOSS", 0.0, 3),  # 恰好 1.2 倍 → 仍算误否
        (10.0, 3, TARGET * 1.2 + 0.001, "NEUTRAL", 0.0, 0),  # 超过 → 不算误否
        (10.0, 0.9, TARGET, "LOSS", 0.0, 1),  # 小数订单向上取整，绝不截断成 0
        (10.0, 3.7, TARGET, "LOSS", 0.0, 4),
        (0.0, 0, None, "NEUTRAL", 0.0, 0),  # 无流量
    ],
)
def test_negative_exact_branches(spend, orders, acos, status, saved, missed):
    result = _neg(after_spend=spend, after_orders=orders, after_acos=acos)
    assert result["status"] == status
    assert result["net_saved_amount"] == saved
    assert result["missed_orders"] == missed
    assert result["valid"] is True


def test_orders_without_after_acos_is_invalid_and_not_counted_as_negative_exact():
    result = _neg(after_spend=10.0, after_orders=1, after_acos=None)
    assert result["status"] == "NEUTRAL" and result["valid"] is False
    assert result["error"] == "missing_after_acos"
    row = summarize_shadow_report([result])["USD"]
    assert row["negative_exact_total"] == 0
    assert row["false_negative_rate"] == 0.0


def test_zero_spend_with_orders_is_invalid_instead_of_claiming_no_traffic():
    result = _neg(after_spend=0.0, after_orders=2, after_acos=0.1)
    assert result["valid"] is False
    assert "无流量" not in result["reason"]


# ---- reduce_bid：三分支与 -20 / -40 / -60 边界 --------------------------------


@pytest.mark.parametrize(
    "before, after, orders, impressions, status",
    [
        (0.4, 0.3, -19.9, 0, "WIN"),
        (0.4, 0.3, -20, 0, "NEUTRAL"),  # 恰好 -20% 不算“跌幅 < 20%”
        (0.4, 0.3, -39.9, 0, "NEUTRAL"),
        (0.4, 0.3, -40, 0, "LOSS"),  # 恰好 -40% 算暴跌
        (0.4, 0.5, 0, -60, "LOSS"),  # 曝光恰好 -60% 算骤降
        (0.4, 0.3, -10, -60, "LOSS"),  # 曝光骤降优先于 ACOS 下降的 WIN
        (0.4, 0.5, 0, -59.9, "NEUTRAL"),
        (0.4, 0.4, -10, 0, "NEUTRAL"),  # ACOS 未下降
        (0.4, 0.5, -39.9, 0, "NEUTRAL"),
    ],
)
def test_reduce_bid_branches_and_boundaries(before, after, orders, impressions, status):
    result = _reduce(before_acos=before, after_acos=after,
                     order_change_pct=orders, impression_change_pct=impressions)
    assert result["status"] == status
    assert result["valid"] is True


# ---- scale_up：三分支与 1.15 / 1.5 / 50% 边界 --------------------------------


@pytest.mark.parametrize(
    "acos, orders, spend, status",
    [
        (TARGET * 1.15, 10, 0, "WIN"),  # 恰好 1.15 倍且订单增长
        (TARGET * 1.15 + 0.001, 10, 0, "NEUTRAL"),
        (TARGET * 1.5, 10, 0, "LOSS"),  # 恰好 1.5 倍
        (TARGET, 0, 50, "LOSS"),  # 花费恰好 +50% 且无增量单
        (TARGET, 0, 49.9, "NEUTRAL"),
        (TARGET, -1, 80, "LOSS"),
        (TARGET, 0.1, 10, "WIN"),  # 任何正增长都算订单增长
        (TARGET * 1.6, -10, 0, "LOSS"),
    ],
)
def test_scale_up_branches_and_boundaries(acos, orders, spend, status):
    result = _scale(after_acos=acos, order_change_pct=orders, spend_change_pct=spend)
    assert result["status"] == status
    assert result["valid"] is True


# ---- 非法输入：确定性结构化 NEUTRAL，绝不抛 Traceback --------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"target_acos": math.nan},
        {"target_acos": math.inf},
        {"target_acos": "0.3"},
        {"target_acos": 0},
        {"after_spend": -1},
        {"after_spend": math.inf},
        {"after_orders": -2},
        {"after_orders": HUGE},
        {"after_acos": math.nan},
    ],
)
def test_invalid_negative_exact_inputs_are_structured_neutral(kwargs):
    params = {"target_acos": TARGET, "after_spend": 10.0, "after_orders": 0, "after_acos": None}
    params.update(kwargs)
    result = evaluate_action("negative_exact", **params)
    assert result["status"] == "NEUTRAL"
    assert result["valid"] is False
    assert result["error"]
    assert result["fix_hint"]


@pytest.mark.parametrize("action", ["pause_campaign", "", "   ", None, 123])
def test_unknown_action_type_is_structured_neutral(action):
    result = evaluate_action(action, target_acos=TARGET)
    assert result["status"] == "NEUTRAL"
    assert result["valid"] is False
    assert result["error"] == "unknown_action_type"


def test_missing_required_metrics_are_invalid():
    reduce_result = evaluate_action("reduce_bid", before_acos=0.4)
    assert reduce_result["status"] == "NEUTRAL" and reduce_result["valid"] is False
    scale_result = evaluate_action("scale_up", after_acos=0.1, order_change_pct=5, spend_change_pct=0)
    assert scale_result["status"] == "NEUTRAL" and scale_result["valid"] is False


# ---- summarize：按币种分组、胜率分母安全、误否率口径 ---------------------------


def test_summary_groups_by_currency_without_mixing():
    usd_win = _neg(after_spend=10, after_orders=0)
    usd_loss = _neg(after_spend=5, after_orders=2, after_acos=0.1)
    eur_loss = evaluate_action(
        "negative_exact", target_acos=TARGET, currency="eur",
        after_spend=7, after_orders=1, after_acos=0.1,
    )
    summary = summarize_shadow_report([usd_win, usd_loss, eur_loss])
    assert set(summary) == {"USD", "EUR"}

    usd, eur = summary["USD"], summary["EUR"]
    assert (usd["wins"], usd["losses"], usd["evaluated"]) == (1, 1, 2)
    assert usd["win_rate"] == 0.5
    assert usd["net_saved_amount"] == 10.0
    assert usd["missed_orders"] == 2
    assert eur["wins"] == 0 and eur["losses"] == 1
    assert eur["win_rate"] == 0.0
    assert eur["net_saved_amount"] == 0.0
    assert eur["missed_orders"] == 1
    assert eur["false_negative_rate"] == 1.0


def test_summary_win_rate_is_zero_when_denominator_is_empty():
    neutral = _neg(after_spend=0, after_orders=0)
    assert summarize_shadow_report([neutral])["USD"]["win_rate"] == 0.0
    assert summarize_shadow_report([]) == {}


def test_summary_keeps_invalid_results_out_of_metrics():
    bad = evaluate_action("nope", target_acos=TARGET)
    row = summarize_shadow_report([bad])["USD"]
    assert row["evaluated"] == 0
    assert row["invalid"] == 1
    assert row["win_rate"] == 0.0
    assert row["false_negative_rate"] == 0.0


def test_reason_carries_input_currency_and_never_hardcodes_yen():
    result = evaluate_action(
        "negative_exact", target_acos=TARGET, currency="eur", after_spend=5, after_orders=0,
    )
    assert "EUR" in result["reason"]
    assert "¥" not in result["reason"]
