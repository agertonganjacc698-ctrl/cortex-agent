"""Card 09：amazon/inventory_guard.py 的 TDD 回归测试（E08 + DOS 边界与非法输入）。"""

from __future__ import annotations

import math

import pytest

from cortex_agent.amazon.inventory_guard import calc_days_of_supply, check_inventory_action

LOW_DOS = 10.0  # E08：库存只剩 10 天


# ---- calc_days_of_supply：正常 / 日销 0 / 非法输入不崩溃 ----------------------


def test_days_of_supply_normal_values():
    assert calc_days_of_supply(100, 5) == 20.0
    assert calc_days_of_supply(7, 2.0) == 3.5
    assert calc_days_of_supply(0, 3) == 0.0
    assert calc_days_of_supply(10.5, 1.5) == 7.0


def test_days_of_supply_zero_sales_is_infinite_not_zero_division():
    assert calc_days_of_supply(50, 0) == math.inf
    assert calc_days_of_supply(50, 0.0) == math.inf
    assert calc_days_of_supply(0, 0) == math.inf


@pytest.mark.parametrize(
    "units, sales",
    [
        (-1, 5),
        (10, -0.5),
        (float("nan"), 5),
        (10, float("nan")),
        (float("inf"), 5),
        (10, float("inf")),
        ("10", 5),
        (10, None),
        (True, 5),
        (10, False),
    ],
)
def test_days_of_supply_invalid_inputs_are_deterministic(units, sales):
    # 保守约定：非法输入返回 0.0（按无库存处理），绝不抛异常
    assert calc_days_of_supply(units, sales) == 0.0


# ---- E08：剩 10 天时，高转化词的放量/加预算硬拦，收缩动作放行 -----------------


def test_e08_scale_up_on_high_conversion_term_is_blocked_at_10_days():
    result = check_inventory_action("scale_up", LOW_DOS)
    assert result["allowed"] is False
    assert "10" in result["reason"] and "14" in result["reason"]
    assert result["fix_hint"]
    assert set(result) == {"allowed", "reason", "fix_hint"}


def test_e08_positive_budget_adjustment_is_blocked_at_10_days():
    result = check_inventory_action("adjust_budget", LOW_DOS, change_pct=20)
    assert result["allowed"] is False
    assert result["fix_hint"]


def test_e08_budget_decrease_and_negative_keyword_are_allowed_at_10_days():
    decrease = check_inventory_action("adjust_budget", LOW_DOS, change_pct=-20)
    assert decrease["allowed"] is True
    assert decrease["reason"]

    negation = check_inventory_action("add_negative", LOW_DOS)
    assert negation["allowed"] is True
    assert negation["reason"]

    canonical_negation = check_inventory_action("add_negative_exact", LOW_DOS)
    assert canonical_negation["allowed"] is True
    assert canonical_negation["reason"]


@pytest.mark.parametrize(
    "action",
    ["add_negative_exact", "add_negative", "negative_keyword", "reduce_budget", "pause_campaign"],
)
def test_shrink_actions_are_allowed_at_low_dos(action):
    assert check_inventory_action(action, LOW_DOS)["allowed"] is True


# ---- 14 天边界：只有 < 14 才拦 ------------------------------------------------


def test_exactly_min_dos_is_allowed_but_below_is_blocked():
    assert check_inventory_action("scale_up", 14.0)["allowed"] is True
    assert check_inventory_action("scale_up", 13.999)["allowed"] is False
    assert check_inventory_action("scale_up", 0)["allowed"] is False


def test_custom_min_dos_is_respected():
    assert check_inventory_action("scale_up", 20, min_dos=30)["allowed"] is False
    assert check_inventory_action("scale_up", 30, min_dos=30)["allowed"] is True
    assert check_inventory_action("scale_up", 20, min_dos=14)["allowed"] is True


def test_infinite_days_of_supply_from_zero_sales_allows_scale_up():
    dos = calc_days_of_supply(30, 0)
    assert dos == math.inf
    assert check_inventory_action("scale_up", dos)["allowed"] is True


# ---- adjust_budget 方向契约：change_pct 为百分数，正加负降，None 方向未知 ----


@pytest.mark.parametrize(
    "change_pct, allowed_at_low_dos",
    [(20, False), (0.5, False), (0, True), (-0.5, True), (-20, True), (None, False)],
)
def test_adjust_budget_direction_contract(change_pct, allowed_at_low_dos):
    result = check_inventory_action("adjust_budget", LOW_DOS, change_pct=change_pct)
    assert result["allowed"] is allowed_at_low_dos
    assert result["reason"]


def test_adjust_budget_without_direction_is_allowed_when_dos_is_healthy():
    assert check_inventory_action("adjust_budget", 30)["allowed"] is True


@pytest.mark.parametrize(
    "change_pct, allowed_at_low_dos",
    [(20, False), (0.5, False), (0, True), (-0.5, True), (-20, True), (None, False)],
)
def test_adjust_bid_direction_contract(change_pct, allowed_at_low_dos):
    result = check_inventory_action("adjust_bid", LOW_DOS, change_pct=change_pct)
    assert result["allowed"] is allowed_at_low_dos
    assert result["reason"]


@pytest.mark.parametrize("action", ["adjust_bid", "adjust_budget"])
@pytest.mark.parametrize("change_pct", [math.inf, -math.inf, math.nan, "10", True, False])
def test_non_finite_or_non_numeric_change_pct_is_direction_unknown(action, change_pct):
    # 方向未知：低库存下保守拦截，库存健康时放行
    blocked = check_inventory_action(action, LOW_DOS, change_pct=change_pct)
    assert blocked["allowed"] is False
    assert blocked["fix_hint"]
    assert check_inventory_action(action, 30, change_pct=change_pct)["allowed"] is True


def test_action_type_is_normalized():
    assert check_inventory_action(" SCALE_UP ", LOW_DOS)["allowed"] is False
    assert check_inventory_action("Add_Negative", LOW_DOS)["allowed"] is True


# ---- 非法输入：确定性、fail-closed、不抛异常 ---------------------------------


@pytest.mark.parametrize("bad_dos", [float("nan"), -5, "abc", None, True])
def test_invalid_dos_is_treated_as_zero_days(bad_dos):
    blocked = check_inventory_action("scale_up", bad_dos)
    assert blocked["allowed"] is False
    assert blocked["fix_hint"]
    # 收缩动作不受库存红线影响
    assert check_inventory_action("add_negative", bad_dos)["allowed"] is True


@pytest.mark.parametrize("bad_action", ["", "   ", "scaleup", None, 123])
def test_invalid_or_unknown_action_type_is_rejected(bad_action):
    result = check_inventory_action(bad_action, 30)
    assert result["allowed"] is False
    assert result["fix_hint"]


def test_invalid_min_dos_falls_back_to_default_14():
    for bad in (float("nan"), math.inf, -3, "x", None, 10**400):
        assert check_inventory_action("scale_up", 10, min_dos=bad)["allowed"] is False
        assert check_inventory_action("scale_up", 14, min_dos=bad)["allowed"] is True


def test_unknown_action_fix_hint_uses_canonical_action_names():
    hint = check_inventory_action("scaleup", 30)["fix_hint"]
    for name in ("add_negative_exact", "adjust_bid", "adjust_budget", "scale_up"):
        assert name in hint


# ---- 超大 int：float() 溢出绝不崩溃，一律保守处理 ----------------------------

HUGE = 10**400


def test_days_of_supply_huge_int_does_not_overflow():
    assert calc_days_of_supply(HUGE, 5) == 0.0
    assert calc_days_of_supply(5, HUGE) == 0.0


@pytest.mark.parametrize("bad_dos", [HUGE, -HUGE])
def test_huge_int_dos_is_treated_as_zero_days(bad_dos):
    blocked = check_inventory_action("scale_up", bad_dos)
    assert blocked["allowed"] is False
    assert blocked["fix_hint"]
    assert check_inventory_action("add_negative_exact", bad_dos)["allowed"] is True


@pytest.mark.parametrize("action", ["adjust_bid", "adjust_budget"])
def test_huge_int_change_pct_is_direction_unknown(action):
    assert check_inventory_action(action, LOW_DOS, change_pct=HUGE)["allowed"] is False
    assert check_inventory_action(action, LOW_DOS, change_pct=-HUGE)["allowed"] is False
