"""amazon/inventory_guard.py — 库存天数（DOS）与放量/加预算硬闸（纯标准库，零外部依赖）。

契约：
- calc_days_of_supply 永不抛异常：日销为 0 返回 inf；非法输入（含超大 int 溢出）保守返回 0.0。
- check_inventory_action：dos < min_dos 时硬拦 scale_up 与正向 adjust_bid / adjust_budget；
  降幅、否词（add_negative_exact 及旧别名）、暂停等收缩动作放行。change_pct 是百分数（20 = +20%），
  非有限值、非数字或缺省均视为方向未知，按加预算保守拦截。返回 {"allowed", "reason"}，拦截时附 "fix_hint"。
"""

from __future__ import annotations

import math

DEFAULT_MIN_DOS = 14.0
_SHRINK_ACTIONS = frozenset({"add_negative_exact", "add_negative", "negative_keyword", "reduce_budget", "pause_campaign"})
_DIRECTIONAL_ACTIONS = frozenset({"adjust_bid", "adjust_budget"})
_ACTION_HINT = "使用受支持的动作：add_negative_exact / adjust_bid / adjust_budget / scale_up（兼容 add_negative 等旧别名）"


def _as_float(value: object) -> float | None:
    """数字转 float；bool、非数字与超出 float 范围的超大 int 返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value)
    except OverflowError:
        return None


def _non_negative_finite(value: object) -> float | None:
    """合法（有限且 >= 0 的数字）返回 float，否则 None。"""
    number = _as_float(value)
    return number if number is not None and math.isfinite(number) and number >= 0 else None


def calc_days_of_supply(available_units: int, avg_daily_sales: float) -> float:
    """可售天数 = 库存 / 日均销量；日销 0 返回 inf，非法输入返回 0.0（按无库存保守处理）。"""
    units = _non_negative_finite(available_units)
    sales = _non_negative_finite(avg_daily_sales)
    if units is None or sales is None:
        return 0.0
    return math.inf if sales == 0 else units / sales


def _normalize_dos(value: object) -> float | None:
    """DOS 允许 inf（零日销），拒绝 NaN、负数、非数字与溢出 int。"""
    number = _as_float(value)
    return None if number is None or math.isnan(number) or number < 0 else number


def _change_direction(change_pct: object) -> int | None:
    """+1 加、-1 减、0 不变；非数字或非有限值（inf/-inf/NaN）方向未知返回 None。"""
    number = _as_float(change_pct)
    if number is None or not math.isfinite(number):
        return None
    return (number > 0) - (number < 0)


def _blocked(reason: str, fix_hint: str) -> dict:
    return {"allowed": False, "reason": reason, "fix_hint": fix_hint}


def check_inventory_action(
    action_type: str, dos: float, min_dos: float = DEFAULT_MIN_DOS, change_pct: float | None = None
) -> dict:
    """库存红线闸：低库存时拦截放量/加预算，收缩动作始终放行。"""
    if not isinstance(action_type, str) or not action_type.strip():
        return _blocked("action_type 必须是非空字符串", _ACTION_HINT)
    action = action_type.strip().lower()

    limit = _non_negative_finite(min_dos)
    if limit is None:
        limit = DEFAULT_MIN_DOS

    raw_dos = _normalize_dos(dos)
    days = 0.0 if raw_dos is None else raw_dos

    if action == "scale_up":
        risky = True
    elif action in _DIRECTIONAL_ACTIONS:
        direction = _change_direction(change_pct)
        risky = direction is None or direction > 0
    elif action in _SHRINK_ACTIONS:
        risky = False
    else:
        return _blocked(f"未知动作类型 {action_type!r}", _ACTION_HINT)

    if risky and days < limit:
        note = "（dos 非法，按 0 天保守处理）" if raw_dos is None else ""
        return _blocked(
            f"可售库存天数 {days:g} 天低于 {limit:g} 天红线，禁止放量/加预算{note}",
            "先补货或等待入库；急用可改为降幅、否词或暂停等收缩动作",
        )
    if risky:
        return {"allowed": True, "reason": f"库存 {days:g} 天不低于 {limit:g} 天红线，允许放量/加预算"}
    return {"allowed": True, "reason": "收缩动作（降幅/否词/暂停）不受库存红线限制"}
