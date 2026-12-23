"""写入提案的强契约与资金红线硬闸。

依据 docs/refactor/02_TARGET_ARCHITECTURE.md 的 ActionProposal 契约与
docs/refactor/05_EVALS_AND_MIGRATION.md 的 E06/E07：所有 AI 产出的写操作必须先过这里，
再进入审批与写开关。字段校验全部交给 pydantic v2，不手写 isinstance 大段检查。
只用标准库 + pydantic；严禁 import amazon/ 或 adapters/。
"""
from __future__ import annotations

from typing import Any, Literal, Mapping, Sequence, TypedDict

from pydantic import BaseModel, ConfigDict, Field, ValidationError

ActionType = Literal["add_negative_exact", "adjust_bid", "adjust_budget", "scale_up"]


class Evidence(BaseModel):
    """提案引用的真实广告数据证据；数字必须有限且非负，杜绝拿脏数据做决策。"""

    model_config = ConfigDict(extra="forbid")

    window: str = Field(min_length=1)
    clicks: int = Field(ge=0)
    spend: float = Field(ge=0, allow_inf_nan=False)
    orders: int = Field(ge=0)
    currency: str = Field(default="USD", min_length=1)


class ActionProposal(BaseModel):
    """一次写操作的唯一结构化语言（字段契约见 02_TARGET_ARCHITECTURE.md）。

    extra="forbid"：模型多给的字段名一律报错，避免拼错字段被静默忽略。
    change_pct 是百分数（-30 表示降价 30%），与 PolicyConfig.max_change_pct 的小数单位不同。
    """

    model_config = ConfigDict(extra="forbid")

    proposal_id: str = Field(min_length=1)
    sid: str = Field(min_length=1)
    asin: str = Field(min_length=1)
    campaign_id: str = Field(min_length=1)
    action_type: ActionType
    target: str = Field(min_length=1)
    current_value: float = Field(ge=0, allow_inf_nan=False)
    proposed_value: float = Field(ge=0, allow_inf_nan=False)
    change_pct: float = Field(allow_inf_nan=False)
    evidence: Evidence
    reason: str = Field(min_length=1)


class PolicyConfig(BaseModel):
    """config/policy.json 的强类型镜像；max_change_pct 是小数（0.20 = 20%）。"""

    model_config = ConfigDict(extra="ignore")

    max_change_pct: float = Field(default=0.20, gt=0, le=1)
    operate_ttl_minutes: int = Field(default=120, gt=0)
    max_batch_size: int = Field(default=20, gt=0)
    min_dos_for_scale_up: int = Field(default=14, ge=0)
    max_cost_per_run: float = Field(default=2.0, gt=0)
    max_daily_cost: float = Field(default=50.0, gt=0)
    dry_run: bool = True


class CheckResult(TypedDict):
    """统一的 ACI 信封：成功也带空串，失败必有 fix_hint。"""

    ok: bool
    error: str
    fix_hint: str


def _result(ok: bool, error: str = "", fix_hint: str = "") -> CheckResult:
    return {"ok": ok, "error": error, "fix_hint": fix_hint}


def _validation_hint(exc: ValidationError) -> str:
    first = exc.errors()[0]
    field = ".".join(str(part) for part in first.get("loc", ())) or "输入"
    return f"修正字段 `{field}`：{first.get('msg', '取值不合法')}"


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _protected_hit(target: str, protected_terms: Sequence[str]) -> str:
    """返回命中的保护词原文（子串、忽略大小写与多余空白）；未命中返回空串。"""
    normalized = _normalize(target)
    for term in protected_terms:
        if term and _normalize(term) in normalized:
            return term
    return ""


def check_proposal(
    proposal: ActionProposal | Mapping[str, Any],
    policy: PolicyConfig | Mapping[str, Any],
    protected_terms: Sequence[str],
    in_cooldown: bool = False,
) -> CheckResult:
    """三道资金硬闸依次校验一条写提案，永远返回结构化信封，绝不抛原始 Traceback。

    顺序：负反馈冷却 → 保护词 → 幅度。保护词排在幅度之前，是为了让「否定核心词」
    这种更危险的提案拿到正确的替代建议（observe / 小幅 adjust_bid），而不是被
    幅度提示掩盖。通过全部硬闸才允许进入审批与写开关。
    """
    try:
        p = proposal if isinstance(proposal, ActionProposal) else ActionProposal.model_validate(proposal)
        cfg = policy if isinstance(policy, PolicyConfig) else PolicyConfig.model_validate(policy)
    except ValidationError as exc:
        return _result(False, "invalid_input: 提案或 policy 不满足强契约", _validation_hint(exc))

    if in_cooldown:
        return _result(
            False,
            "cooldown_active: 该目标处于负反馈冷却期",
            "冷却期内禁止写操作；先 observe，等冷却结束再调整。",
        )

    if p.action_type == "add_negative_exact":
        hit = _protected_hit(p.target, protected_terms)
        if hit:
            return _result(
                False,
                f"protected_term: target 命中受保护核心词 `{hit}`，禁止否定",
                "改用 observe 持续观察；确需降本时对非核心词做小幅 adjust_bid（不超过幅度上限）。",
            )

    limit = cfg.max_change_pct * 100
    if abs(p.change_pct) > limit:
        return _result(
            False,
            f"change_pct_exceeds_limit: |change_pct|={abs(p.change_pct):.2f}% 超过上限 {limit:.2f}%",
            f"缩小幅度到 ±{limit:.2f}% 以内（分批小幅调整）后重试。",
        )

    return _result(True)
