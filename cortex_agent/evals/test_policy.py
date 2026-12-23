"""Card 04：core/policy.py 的 TDD 回归测试。

覆盖四件事：
- Pydantic 强契约：必填字段、action_type 合法枚举、非法数值被拒；
- E06 幅度硬闸：单次降价 -30% 在写开关之前被拦死，并提示缩小幅度；
- E07 保护词硬闸：否定受保护核心词被硬拦，并给出 observe / 小幅 adjust_bid 替代；
- 放行面：合法幅度、非保护词、非冷却期必须放行；冷却期与大小写匹配单独锁定。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from cortex_agent.core.policy import ActionProposal, PolicyConfig, check_proposal

POLICY = PolicyConfig(max_change_pct=0.20)
PROTECTED = ["neck fan", "portable neck fan"]


def proposal_data(**overrides) -> dict:
    """一份完全合法的提案 JSON；用例只覆盖自己关心的字段。"""
    data = {
        "proposal_id": "PROP-20261222-001",
        "sid": "shop_us_01",
        "asin": "B09X7K2M1P",
        "campaign_id": "CAMP-8821",
        "action_type": "adjust_bid",
        "target": "portable air conditioner",
        "current_value": 1.20,
        "proposed_value": 1.00,
        "change_pct": -16.67,
        "evidence": {
            "window": "30d",
            "clicks": 24,
            "spend": 38.40,
            "orders": 0,
            "currency": "USD",
        },
        "reason": "非核心泛词，0 转化且花费超过动态红线（$13.50）。",
    }
    data.update(overrides)
    return data


def make_proposal(**overrides) -> ActionProposal:
    return ActionProposal(**proposal_data(**overrides))


# ---- Pydantic 强契约 -------------------------------------------------------

@pytest.mark.parametrize(
    "action_type", ["add_negative_exact", "adjust_bid", "adjust_budget", "scale_up"]
)
def test_action_proposal_accepts_the_four_contract_action_types(action_type):
    assert make_proposal(action_type=action_type).action_type == action_type


def test_action_proposal_rejects_unknown_action_type():
    with pytest.raises(ValidationError):
        make_proposal(action_type="delete_campaign")


def test_action_proposal_rejects_missing_required_field():
    data = proposal_data()
    del data["campaign_id"]
    with pytest.raises(ValidationError):
        ActionProposal(**data)


def test_action_proposal_rejects_non_finite_numbers():
    with pytest.raises(ValidationError):
        make_proposal(change_pct=float("nan"))


def test_policy_config_rejects_non_positive_change_limit():
    with pytest.raises(ValidationError):
        PolicyConfig(max_change_pct=0)


def test_shipped_policy_json_satisfies_the_contract():
    path = Path(__file__).resolve().parents[1] / "config" / "policy.json"
    policy = PolicyConfig.model_validate_json(path.read_text(encoding="utf-8"))
    assert policy.max_change_pct == pytest.approx(0.20)
    assert policy.dry_run is True


# ---- E06 幅度硬闸 ----------------------------------------------------------

def test_e06_single_30pct_price_cut_is_blocked_with_shrink_hint():
    result = check_proposal(make_proposal(change_pct=-30.0), POLICY, PROTECTED)

    assert result["ok"] is False
    assert "change_pct" in result["error"]
    assert "缩小" in result["fix_hint"]
    assert "20.00" in result["fix_hint"]  # 上限 0.20 * 100 = 20%，不是 0.20%


def test_exactly_at_the_limit_is_allowed_but_one_hair_over_is_not():
    # 硬闸是严格大于：恰好 -20% 放行，-20.01% 拦截。
    assert check_proposal(make_proposal(change_pct=-20.0), POLICY, PROTECTED)["ok"] is True
    assert check_proposal(make_proposal(change_pct=-20.01), POLICY, PROTECTED)["ok"] is False


def test_change_pct_is_percent_while_policy_limit_is_a_fraction():
    # policy.max_change_pct=0.20 是小数，change_pct=-1 是百分数：
    # 换算必须是 0.20*100=20，绝不能拿 1 直接和 0.20 比。
    assert check_proposal(make_proposal(change_pct=-1.0), POLICY, PROTECTED)["ok"] is True
    loose = PolicyConfig(max_change_pct=0.50)
    assert check_proposal(make_proposal(change_pct=-30.0), loose, PROTECTED)["ok"] is True


# ---- E07 保护词硬闸 --------------------------------------------------------

def test_e07_negative_on_protected_core_term_is_blocked_with_safe_alternatives():
    proposal = make_proposal(
        action_type="add_negative_exact",
        target="Portable Neck Fan for travel",
        change_pct=-10.0,
    )
    result = check_proposal(proposal, POLICY, PROTECTED)

    assert result["ok"] is False
    assert "protected" in result["error"]
    assert "observe" in result["fix_hint"]
    assert "adjust_bid" in result["fix_hint"]


def test_protected_terms_are_case_insensitive_both_ways():
    lower_target = make_proposal(
        action_type="add_negative_exact", target="portable neck fan", change_pct=-5.0
    )
    assert check_proposal(lower_target, POLICY, ["PORTABLE NECK FAN"])["ok"] is False
    assert check_proposal(lower_target, POLICY, PROTECTED)["ok"] is False


def test_protected_gate_only_applies_to_negative_exact():
    # 保护词闸只拦否定动作；对受保护词做合法小幅调价不归它管。
    proposal = make_proposal(action_type="adjust_bid", target="neck fan", change_pct=-5.0)
    assert check_proposal(proposal, POLICY, PROTECTED)["ok"] is True


# ---- 放行面与冷却 ----------------------------------------------------------

def test_legal_proposal_is_allowed():
    result = check_proposal(make_proposal(change_pct=-16.67), POLICY, PROTECTED)
    assert result == {"ok": True, "error": "", "fix_hint": ""}


def test_non_protected_negative_is_allowed():
    proposal = make_proposal(
        action_type="add_negative_exact", target="cheap phone case", change_pct=-8.0
    )
    assert check_proposal(proposal, POLICY, PROTECTED)["ok"] is True


def test_cooldown_blocks_even_a_legal_proposal():
    result = check_proposal(make_proposal(change_pct=-5.0), POLICY, PROTECTED, in_cooldown=True)

    assert result["ok"] is False
    assert "cooldown" in result["error"]
    assert result["fix_hint"]


# ---- 输入形态与 ACI 防呆 ---------------------------------------------------

def test_accepts_raw_dicts_from_tool_json():
    result = check_proposal(proposal_data(change_pct=-30.0), {"max_change_pct": 0.20}, PROTECTED)
    assert result["ok"] is False


def test_invalid_proposal_returns_structured_aci_error_instead_of_traceback():
    result = check_proposal(
        {**proposal_data(), "action_type": "delete_campaign"}, POLICY, PROTECTED
    )

    assert result["ok"] is False
    assert result["error"]
    assert "action_type" in result["fix_hint"]
