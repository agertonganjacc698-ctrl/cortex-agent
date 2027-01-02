"""amazon/calc_profit.py — 单件利润确定性核算（纯标准库 Decimal，零外部依赖）。

契约：
- 成功返回 {"ok": True, ...4 位小数指标}，可直接作为工具结果回传模型；
- 非法输入返回 {"ok": False, "error": ..., "fix_hint": ...}，绝不抛异常（售价 <= 0 也不除零）。

return_rate 按期望值建模：收入与佣金按 (1 - return_rate) 折算，
商品/头程/FBA 成本按每发出件全额计入（退货件的成本不退）。
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_Q4 = Decimal("0.0001")
# 金额量级上限：超过后 quantize 会超出 Decimal 上下文精度并抛 InvalidOperation。
_MAX_ABS = Decimal("1e12")

# 比例字段合法区间 (下界, 上界, 上界是否开区间)；小数语义：0.15 即 15%。
_RANGES = {
    "referral_fee_pct": (Decimal(0), Decimal(1), False),
    "return_rate": (Decimal(0), Decimal(1), True),
    "target_acos": (Decimal(0), Decimal(1), False),
}


def _q4(value: Decimal) -> float:
    """统一保留 4 位小数（四舍五入），以 float 返回保证 JSON 可序列化。"""
    return float(value.quantize(_Q4, rounding=ROUND_HALF_UP))


def _error(field: str, reason: str, fix_hint: str) -> dict:
    return {"ok": False, "error": f"{field}: {reason}", "fix_hint": fix_hint}


def _parse(field: str, raw: object) -> tuple[Decimal | None, dict | None]:
    if isinstance(raw, bool) or raw is None:
        return None, _error(field, "必须是数字", f"传入 {field} 的数值，例如 0.15")
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None, _error(field, f"无法解析为数字（{raw!r}）", f"传入 {field} 的数值，例如 0.15")
    if not number.is_finite():
        return None, _error(field, "必须是有限数字", f"传入有限的 {field} 数值，不接受 NaN / Infinity")
    if abs(number) > _MAX_ABS:
        return None, _error(field, "数量级过大", f"{field} 绝对值需 <= 1e12，请检查是否误传了超大数")
    return number, None


def calc_profit(
    product_price,
    cogs,
    first_leg_shipping,
    fba_fee,
    referral_fee_pct,
    return_rate=0,
    target_acos=0.30,
) -> dict:
    """按单件经济模型计算利润；比例参数均为小数（0.15 = 15%），结果保留 4 位小数。"""
    raw = {
        "product_price": product_price,
        "cogs": cogs,
        "first_leg_shipping": first_leg_shipping,
        "fba_fee": fba_fee,
        "referral_fee_pct": referral_fee_pct,
        "return_rate": return_rate,
        "target_acos": target_acos,
    }
    values: dict[str, Decimal] = {}
    for field, value in raw.items():
        number, error = _parse(field, value)
        if error:
            return error
        values[field] = number

    price = values["product_price"]
    if price <= 0:
        return _error("product_price", "必须大于 0", "传入正数售价（如 29.99），不能用 0 或负数")

    for field in ("cogs", "first_leg_shipping", "fba_fee"):
        if values[field] < 0:
            return _error(field, "不能为负数", f"{field} 传入 >= 0 的成本")

    for field, (low, high, upper_open) in _RANGES.items():
        value = values[field]
        in_range = low <= value < high if upper_open else low <= value <= high
        if not in_range:
            bound = "[0, 1)" if upper_open else "[0, 1]"
            return _error(field, f"必须在 {bound} 内", f"按小数传入 {field}，例如 15% 传 0.15")

    keep = Decimal(1) - values["return_rate"]
    referral_fee = price * values["referral_fee_pct"] * keep
    product_cost = values["cogs"] + values["first_leg_shipping"] + values["fba_fee"]
    unit_profit = price * keep - referral_fee - product_cost
    ad_cost = price * values["target_acos"]

    metrics = {
        "product_price": price,
        "referral_fee": referral_fee,
        "product_cost": product_cost,
        "unit_profit": unit_profit,
        "profit_margin": unit_profit / price,
        "breakeven_acos": unit_profit / price,
        "target_acos": values["target_acos"],
        "ad_cost_per_unit": ad_cost,
        "target_profit_after_ads": unit_profit - ad_cost,
        "return_rate": values["return_rate"],
    }
    try:
        rounded = {field: _q4(value) for field, value in metrics.items()}
    except InvalidOperation:
        return _error("product_price", "数值量级超出可计算范围", "售价过小或金额过大导致比率溢出，请传入常规美元金额")
    return {"ok": True, **rounded, "is_profitable": rounded["unit_profit"] > 0}
