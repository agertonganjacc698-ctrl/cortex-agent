"""amazon/shadow.py — 影子回测与外环 7 天验收算账（纯标准库，零外部依赖）。

- evaluate_action 纯确定性、永不抛异常：非法输入返回结构化 NEUTRAL（valid=False + error + fix_hint）。
- 判定严格按 06_DUAL_LOOPING_SYSTEM.md 第三节：negative_exact / reduce_bid / scale_up。
- 去重键 (sid, campaign_id, normalized_target, action_type)：重复保留首次出现，不同 Campaign 绝不合并，
  同 Campaign 跨周期绝不重复累加。
- 币种由入参/记录携带并按 currency 分组，源码不出现任何固定币种符号。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

WIN, LOSS, NEUTRAL = "WIN", "LOSS", "NEUTRAL"
DEFAULT_CURRENCY = "USD"
_ACTIONS = frozenset({"negative_exact", "reduce_bid", "scale_up"})
_STATUS_FIELD = {WIN: "wins", LOSS: "losses", NEUTRAL: "neutrals"}
_ACTION_HINT = "使用受支持的动作：negative_exact / reduce_bid / scale_up"


def normalize_target(target: object) -> str:
    """搜索词归一化：strip + lower + 压缩空白；None 为空串，其余转字符串避免不同目标合并。"""
    if target is None:
        return ""
    return " ".join(str(target).split()).lower()


def _key_text(value: object, *, lower: bool = False) -> str:
    text = "" if value is None else value.strip() if isinstance(value, str) else str(value).strip()
    return text.lower() if lower else text


def dedup_key(record: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """去重键四元组：(sid, campaign_id, normalized_target, action_type)。"""
    source = record if isinstance(record, Mapping) else {}
    return (_key_text(source.get("sid")), _key_text(source.get("campaign_id")),
            normalize_target(source.get("target")), _key_text(source.get("action_type"), lower=True))


def deduplicate_records(records: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """按 dedup_key 去重，保留首次出现；None 视为空，非 Mapping 记录跳过，绝不崩溃。"""
    seen: set[tuple[str, str, str, str]] = set()
    kept: list[dict[str, Any]] = []
    for record in records or ():
        if isinstance(record, Mapping) and (key := dedup_key(record)) not in seen:
            seen.add(key)
            kept.append(dict(record))
    return kept


def _number(value: object, *, minimum: float | None = None) -> float | None:
    """有限数字转 float；bool、非数字、NaN/inf 与溢出 int 返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or (minimum is not None and number < minimum):
        return None
    return number


def _positive(value: object) -> float | None:
    number = _number(value, minimum=0)
    return number if number is not None and number > 0 else None


def _currency(value: object) -> str:
    return (value.strip().upper() if isinstance(value, str) else "") or DEFAULT_CURRENCY


def _result(status: str, action: str, currency: str, reason: str, *,
            net_saved: float = 0.0, missed: int = 0) -> dict[str, Any]:
    return {"status": status, "action_type": action, "currency": currency, "net_saved_amount": net_saved,
            "missed_orders": missed, "reason": reason, "valid": True}


def _invalid(action: str, currency: str, reason: str, error: str) -> dict[str, Any]:
    return {"status": NEUTRAL, "action_type": action, "currency": currency, "net_saved_amount": 0.0,
            "missed_orders": 0, "reason": reason, "valid": False, "error": error, "fix_hint": _ACTION_HINT}


def _eval_negative(target_acos: object, after_spend: object, after_orders: object,
                   after_acos: object, currency: str) -> dict[str, Any]:
    action = "negative_exact"
    target = _positive(target_acos)
    spend = _number(after_spend, minimum=0)
    orders = _number(after_orders, minimum=0)
    acos = _number(after_acos, minimum=0) if after_acos is not None else None
    if target is None or spend is None or orders is None or (after_acos is not None and acos is None):
        return _invalid(action, currency, "target_acos 须为正、after_spend/after_orders/after_acos 须为有限非负数",
                        "invalid_negative_exact_metrics")
    if spend == 0 and orders == 0:
        return _result(NEUTRAL, action, currency, "after_spend == 0：无流量，无法验收")
    if orders == 0:
        return _result(WIN, action, currency, f"否词后仍花费 {spend:g} {currency} 且 0 单，计入净省",
                       net_saved=spend)
    if spend == 0:
        return _invalid(action, currency, "出单但 after_spend == 0：花费数据缺失，无法验收", "missing_after_spend")
    if acos is None:
        return _invalid(action, currency, "出单但缺少 after_acos，无法判定是否误否", "missing_after_acos")
    if acos <= target * 1.2:
        return _result(LOSS, action, currency,
                       f"误否：否词后仍出单且 ACOS {acos:.4f} <= 目标×1.2", missed=math.ceil(orders))
    return _result(NEUTRAL, action, currency, "出单但 ACOS 超过目标×1.2，不构成误否")


def _eval_reduce(before_acos: object, after_acos: object, order_change_pct: object,
                 impression_change_pct: object, currency: str) -> dict[str, Any]:
    action = "reduce_bid"
    before = _number(before_acos, minimum=0)
    after = _number(after_acos, minimum=0)
    orders = _number(order_change_pct)
    impressions = _number(impression_change_pct)
    if None in (before, after, orders, impressions):
        return _invalid(action, currency, "before_acos/after_acos 须为非负数，order/impression_change_pct 须为有限数字",
                        "invalid_reduce_bid_metrics")
    if orders <= -40:
        return _result(LOSS, action, currency, f"7d 订单跌幅 {abs(orders):g}% >= 40%，打崩流量")
    if impressions <= -60:
        return _result(LOSS, action, currency, f"曝光骤降 {abs(impressions):g}% >= 60%，打崩流量")
    if after < before and orders > -20:
        return _result(WIN, action, currency, f"ACOS {before:.4f}→{after:.4f} 下降且订单跌幅 < 20%")
    return _result(NEUTRAL, action, currency, "指标波动在正常区间内")


def _eval_scale(target_acos: object, after_acos: object, order_change_pct: object,
                spend_change_pct: object, currency: str) -> dict[str, Any]:
    action = "scale_up"
    target = _positive(target_acos)
    after = _number(after_acos, minimum=0)
    orders = _number(order_change_pct)
    spend = _number(spend_change_pct)
    if None in (target, after, orders, spend):
        return _invalid(action, currency, "target_acos 须为正，after_acos 须为非负数，order/spend_change_pct 须为有限数字",
                        "invalid_scale_up_metrics")
    if after >= target * 1.5:
        return _result(LOSS, action, currency, f"after_acos {after:.4f} >= 目标×1.5，烧钱失控")
    if spend >= 50 and orders <= 0:
        return _result(LOSS, action, currency, f"花费增幅 {spend:g}% >= 50% 且无增量单，烧钱失控")
    if orders > 0 and after <= target * 1.15:
        return _result(WIN, action, currency, f"订单增长且 after_acos {after:.4f} <= 目标×1.15")
    return _result(NEUTRAL, action, currency, "变化不显著")


def evaluate_action(
    action_type: object,
    *,
    target_acos: object = None,
    currency: object = DEFAULT_CURRENCY,
    after_spend: object = 0.0,
    after_orders: object = 0.0,
    before_acos: object = None,
    after_acos: object = None,
    order_change_pct: object = None,
    impression_change_pct: object = None,
    spend_change_pct: object = None,
) -> dict[str, Any]:
    """按 06 第三节公式判定单个外环动作，返回 WIN/LOSS/NEUTRAL 与净省、误否单数。

    negative_exact 用 after_spend/after_orders/after_acos；reduce_bid 用 before_acos/after_acos/
    order_change_pct/impression_change_pct；scale_up 用 target_acos/after_acos/order_change_pct/
    spend_change_pct。百分比入参均为百分数（-40 表示 -40%）。
    """
    cur = _currency(currency)
    action = _key_text(action_type, lower=True)
    if action not in _ACTIONS:
        return _invalid(action, cur, f"未知 action_type: {action_type!r}", "unknown_action_type")
    if action == "negative_exact":
        return _eval_negative(target_acos, after_spend, after_orders, after_acos, cur)
    if action == "reduce_bid":
        return _eval_reduce(before_acos, after_acos, order_change_pct, impression_change_pct, cur)
    return _eval_scale(target_acos, after_acos, order_change_pct, spend_change_pct, cur)


def _empty_row(currency: str) -> dict[str, Any]:
    return {"currency": currency, "evaluated": 0, "invalid": 0, "wins": 0, "losses": 0,
            "neutrals": 0, "net_saved_amount": 0.0, "missed_orders": 0,
            "negative_exact_total": 0, "false_negative_actions": 0}


def summarize_shadow_report(results: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """按 currency 分组汇总验收结果。

    evaluated 为有效验收总数（WIN + LOSS + NEUTRAL），invalid 单列不混入指标。win_rate =
    WIN / (WIN + LOSS)，分母为 0 返回 0.0。false_negative_rate = 判 LOSS 的 negative_exact
    动作数 / 全部有效 negative_exact 验收数（分母含 WIN 与 NEUTRAL，防幸存者偏差），分母为 0 返回 0.0。
    missed_orders 逐条向上取整后累计，正数订单绝不因截断记成 0。
    """
    groups: dict[str, dict[str, Any]] = {}
    for result in results or ():
        if not isinstance(result, Mapping):
            continue
        currency = _currency(result.get("currency"))
        row = groups.setdefault(currency, _empty_row(currency))
        status = result.get("status")
        if result.get("valid") is False or status not in _STATUS_FIELD:
            row["invalid"] += 1
            continue
        row["evaluated"] += 1
        row[_STATUS_FIELD[status]] += 1
        if _key_text(result.get("action_type"), lower=True) == "negative_exact":
            row["negative_exact_total"] += 1
            if status == LOSS:
                row["false_negative_actions"] += 1
        row["net_saved_amount"] += _number(result.get("net_saved_amount"), minimum=0) or 0.0
        row["missed_orders"] += math.ceil(_number(result.get("missed_orders"), minimum=0) or 0)

    for row in groups.values():
        row["net_saved_amount"] = round(row["net_saved_amount"], 2)
        decided = row["wins"] + row["losses"]
        row["win_rate"] = round(row["wins"] / decided, 4) if decided else 0.0
        base = row["negative_exact_total"]
        row["false_negative_rate"] = round(row["false_negative_actions"] / base, 4) if base else 0.0
    return {currency: groups[currency] for currency in sorted(groups)}
