"""Card 08：amazon/calc_profit.py 的 TDD 回归测试（E13 + 输入校验边界）。"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from cortex_agent.amazon.calc_profit import calc_profit

DEMO_PROFILE = json.loads(
    (Path(__file__).resolve().parents[1] / "config" / "profiles" / "demo.json").read_text(encoding="utf-8")
)
PROFIT_FIELDS = (
    "referral_fee",
    "product_cost",
    "unit_profit",
    "profit_margin",
    "breakeven_acos",
    "target_acos",
    "ad_cost_per_unit",
    "target_profit_after_ads",
)


def d(value) -> Decimal:
    """把返回的 4 位小数值转回 Decimal 做精确断言，避免二进制浮点误差。"""
    return Decimal(str(value))


def assert_valid(result: dict) -> dict:
    assert result["ok"] is True
    for field in PROFIT_FIELDS:
        assert field in result
        assert d(result[field]).as_tuple().exponent >= -4, f"{field} 超过 4 位小数：{result[field]}"
    return result


def demo_profit(**overrides) -> dict:
    args = {
        "product_price": DEMO_PROFILE["product_price"],
        "cogs": DEMO_PROFILE["cogs"],
        "first_leg_shipping": DEMO_PROFILE["first_leg_shipping"],
        "fba_fee": DEMO_PROFILE["fba_fee"],
        "referral_fee_pct": DEMO_PROFILE["referral_fee_pct"],
        "target_acos": DEMO_PROFILE["target_acos"],
    }
    args.update(overrides)
    return calc_profit(**args)


# ---- E13：单件净利 / 毛利率 / 盈亏平衡 ACOS 的精确值（demo.json 真实画像） ----

def test_e13_demo_profile_exact_unit_profit_margin_and_breakeven_acos():
    result = assert_valid(demo_profit())
    # 29.99 售价：佣金 29.99 * 0.15 = 4.4985，商品+头程+FBA = 13.32
    assert d(result["referral_fee"]) == Decimal("4.4985")
    assert d(result["product_cost"]) == Decimal("13.32")
    assert d(result["unit_profit"]) == Decimal("12.1715")
    # 毛利率 = 盈亏平衡 ACOS = 毛利 / 售价 = 12.1715 / 29.99 = 0.40585... -> 0.4059
    assert d(result["profit_margin"]) == Decimal("0.4059")
    assert d(result["breakeven_acos"]) == Decimal("0.4059")
    # 目标 ACOS 30%：单件广告成本 8.997，扣广告后净利 3.1745
    assert d(result["ad_cost_per_unit"]) == Decimal("8.997")
    assert d(result["target_profit_after_ads"]) == Decimal("3.1745")
    assert result["is_profitable"] is True


def test_e13_is_a_deterministic_tool_call_returning_structured_json():
    first = demo_profit()
    second = demo_profit()
    assert first == second  # 纯函数：同输入同输出
    assert first["ok"] is True
    # 工具结果必须能原样回传给模型（无 Decimal / 自定义对象）
    assert json.loads(json.dumps(first)) == first


# ---- 价格 <= 0：返回校验错误字典，绝不抛除零异常 ----------------------------

@pytest.mark.parametrize("price", [0, -1, -0.01, Decimal("0")])
def test_price_at_or_below_zero_returns_error_not_zero_division(price):
    result = calc_profit(price, 5.0, 1.0, 2.0, 0.15)
    assert result["ok"] is False
    assert "product_price" in result["error"]
    assert result["fix_hint"]
    assert "unit_profit" not in result


# ---- 其余非法输入：确定性校验错误，不崩溃 ----------------------------------

@pytest.mark.parametrize(
    "overrides, field",
    [
        ({"product_price": 0}, "product_price"),
        ({"product_price": -3.5}, "product_price"),
        ({"cogs": -1}, "cogs"),
        ({"first_leg_shipping": -0.01}, "first_leg_shipping"),
        ({"fba_fee": -5}, "fba_fee"),
        ({"referral_fee_pct": -0.01}, "referral_fee_pct"),
        ({"referral_fee_pct": 1.01}, "referral_fee_pct"),
        ({"return_rate": -0.1}, "return_rate"),
        ({"return_rate": 1.0}, "return_rate"),
        ({"target_acos": -0.1}, "target_acos"),
        ({"target_acos": 1.1}, "target_acos"),
        ({"cogs": "abc"}, "cogs"),
        ({"fba_fee": None}, "fba_fee"),
        ({"referral_fee_pct": float("nan")}, "referral_fee_pct"),
        ({"return_rate": float("inf")}, "return_rate"),
        ({"target_acos": True}, "target_acos"),
    ],
)
def test_invalid_inputs_return_validation_error_dict(overrides, field):
    result = demo_profit(**overrides)
    assert result["ok"] is False
    assert field in result["error"]
    assert result["fix_hint"]
    assert "unit_profit" not in result


# ---- return_rate：默认 0 与期望值建模 ---------------------------------------

def test_return_rate_defaults_to_zero_and_nonzero_reduces_profit():
    base = assert_valid(calc_profit(100, 20, 5, 5, 0.12))
    assert d(base["return_rate"]) == Decimal("0")
    assert d(base["referral_fee"]) == Decimal("12")
    assert d(base["unit_profit"]) == Decimal("58")
    assert d(base["profit_margin"]) == Decimal("0.58")
    assert d(base["breakeven_acos"]) == Decimal("0.58")

    returned = assert_valid(calc_profit(100, 20, 5, 5, 0.12, return_rate=0.10))
    assert d(returned["return_rate"]) == Decimal("0.1")
    # 收入与佣金按 (1 - 退货率) 折算，成本按每发出件全额计入
    assert d(returned["referral_fee"]) == Decimal("10.8")
    assert d(returned["product_cost"]) == Decimal("30")
    assert d(returned["unit_profit"]) == Decimal("49.2")
    assert d(returned["profit_margin"]) == Decimal("0.492")
    assert returned["unit_profit"] < base["unit_profit"]


def test_return_rate_boundary_just_below_one_is_allowed():
    result = assert_valid(calc_profit(100, 20, 5, 5, 0.12, return_rate=0.9999))
    # 收入 0.01、佣金 0.0012，30 成本全额计入
    assert d(result["unit_profit"]) == Decimal("-29.9912")


# ---- target_profit_after_ads 与边界值 ---------------------------------------

def test_target_profit_after_ads_uses_target_acos():
    result = assert_valid(calc_profit(100, 20, 5, 5, 0.12, target_acos=0.20))
    assert d(result["ad_cost_per_unit"]) == Decimal("20")
    assert d(result["target_profit_after_ads"]) == Decimal("38")

    default = assert_valid(calc_profit(100, 20, 5, 5, 0.12))
    assert d(default["target_acos"]) == Decimal("0.3")
    assert d(default["target_profit_after_ads"]) == Decimal("28")

    no_ads = assert_valid(calc_profit(100, 20, 5, 5, 0.12, target_acos=0))
    assert d(no_ads["target_profit_after_ads"]) == d(no_ads["unit_profit"])

    max_ads = assert_valid(calc_profit(100, 20, 5, 5, 0.12, target_acos=1))
    assert d(max_ads["target_profit_after_ads"]) == Decimal("-42")


def test_boundary_zero_costs_and_full_referral_fee():
    zero_cost = assert_valid(calc_profit(10, 0, 0, 0, 0))
    assert d(zero_cost["referral_fee"]) == Decimal("0")
    assert d(zero_cost["unit_profit"]) == Decimal("10")
    assert d(zero_cost["profit_margin"]) == Decimal("1")
    assert d(zero_cost["breakeven_acos"]) == Decimal("1")

    full_fee = assert_valid(calc_profit(10, 0, 0, 0, 1))
    assert d(full_fee["unit_profit"]) == Decimal("0")
    assert full_fee["is_profitable"] is False
    assert d(full_fee["target_profit_after_ads"]) == Decimal("-3")


def test_loss_making_unit_has_negative_margin_and_breakeven_but_no_crash():
    result = assert_valid(calc_profit(0.01, 0, 0, 5.0, 0.15))
    assert d(result["unit_profit"]) == Decimal("-4.9915")
    assert d(result["profit_margin"]) == Decimal("-499.15")
    assert d(result["breakeven_acos"]) == Decimal("-499.15")
    assert result["is_profitable"] is False


# ---- 极端量级：绝不抛 decimal.InvalidOperation --------------------------------

@pytest.mark.parametrize("price", [1e30, Decimal("1e30"), 10**400])
def test_extreme_price_magnitude_returns_error_not_exception(price):
    result = calc_profit(price, 5.0, 1.0, 2.0, 0.15)
    assert result["ok"] is False
    assert "product_price" in result["error"]
    assert result["fix_hint"]
    assert "unit_profit" not in result


def test_tiny_price_ratio_overflow_returns_error_not_exception():
    result = calc_profit(Decimal("1e-400"), 5.0, 0, 0, 0)
    assert result["ok"] is False
    assert result["fix_hint"]
    assert "unit_profit" not in result


# ---- 取整口径：is_profitable 与展示的 4 位小数 unit_profit 一致 --------------

def test_is_profitable_matches_displayed_rounded_unit_profit():
    result = assert_valid(calc_profit(1e-9, 0, 0, 0, 0))
    assert result["unit_profit"] == 0.0
    assert result["is_profitable"] is False


def test_rounding_is_half_up_at_exact_tie():
    result = assert_valid(calc_profit(1, 0, 0, 0, 0.12345))
    # 0.12345 恰为 tie：HALF_UP -> 0.1235；HALF_EVEN 或截断会得到 0.1234
    assert d(result["referral_fee"]) == Decimal("0.1235")
