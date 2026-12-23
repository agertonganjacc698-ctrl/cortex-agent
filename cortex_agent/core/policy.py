"""写提案强契约与资金硬闸；字段校验交给 pydantic v2，严禁 import amazon/ 或 adapters/。"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from itertools import accumulate
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, ValidationError

ActionType = Literal["add_negative_exact", "adjust_bid", "adjust_budget", "scale_up"]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: str = Field(min_length=1)
    clicks: int = Field(ge=0)
    spend: float = Field(ge=0, allow_inf_nan=False)
    orders: int = Field(ge=0)
    currency: str = Field(default="USD", min_length=1)


class ActionProposal(BaseModel):
    """写操作唯一结构化语言；frozen 防事后改字段绕过硬闸，change_pct 是百分数。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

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
    """config/policy.json 强类型镜像；max_change_pct 是小数（0.20 = 20%），frozen 防事后改上限。"""

    model_config = ConfigDict(extra="ignore", frozen=True)

    max_change_pct: float = Field(default=0.20, gt=0, le=1)
    operate_ttl_minutes: int = Field(default=120, gt=0)
    max_batch_size: int = Field(default=20, gt=0)
    min_dos_for_scale_up: int = Field(default=14, ge=0)
    max_cost_per_run: float = Field(default=2.0, gt=0)
    max_daily_cost: float = Field(default=50.0, gt=0)
    dry_run: bool = True


class CheckResult(TypedDict):
    ok: bool
    error: str
    fix_hint: str


def _result(ok: bool, error: str = "", fix_hint: str = "") -> CheckResult:
    return {"ok": ok, "error": error, "fix_hint": fix_hint}


_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _normalize(text: str) -> str:
    """统一大小写，并把连字符、下划线、逗号等标点视作分隔符。"""
    return " ".join(_TOKEN_RE.findall(text.casefold()))


def _matches(target_tokens: Sequence[str], term_tokens: Sequence[str]) -> bool:
    """连续词命中，或词拼接后与目标的一段连续词相等（neck fan ↔ neckfan）。"""
    if not term_tokens:
        return False
    term = " ".join(term_tokens)
    if f" {term} " in f" {' '.join(target_tokens)} ":
        return True
    compact = "".join(term_tokens)
    return any(compact in accumulate(target_tokens[start:]) for start in range(len(target_tokens)))


def _protected_hit(target: str, terms: Sequence[str]) -> str:
    target_tokens = _normalize(target).split()
    return next((term for term in terms if _matches(target_tokens, _normalize(term).split())), "")


def _coerce_protected_terms(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (bytes, bytearray, Mapping)):
        raise TypeError(f"需要字符串序列，收到 {type(value).__name__}")
    try:
        items = tuple(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise TypeError(f"需要字符串序列，收到 {type(value).__name__}") from exc
    for index, item in enumerate(items):
        if not isinstance(item, str):
            raise TypeError(f"第 {index} 项不是字符串（{type(item).__name__}）")
    return items


def check_proposal(
    proposal: ActionProposal | Mapping[str, Any],
    policy: PolicyConfig | Mapping[str, Any],
    protected_terms: Sequence[str] | None,
    in_cooldown: bool = False,
) -> CheckResult:
    """按「冷却 → 保护词 → 幅度」顺序过三道资金硬闸，永远返回结构化信封。"""
    try:
        p = proposal if isinstance(proposal, ActionProposal) else ActionProposal.model_validate(proposal)
        cfg = policy if isinstance(policy, PolicyConfig) else PolicyConfig.model_validate(policy)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "输入"
        return _result(False, "invalid_input: 提案或 policy 不满足强契约", f"修正字段 `{field}`：{first.get('msg', '取值不合法')}")
    try:
        terms = _coerce_protected_terms(protected_terms)
    except TypeError as exc:
        return _result(False, f"invalid_input: protected_terms 不合法（{exc}）", "传入字符串列表；None 表示无保护词。")
    if in_cooldown:
        return _result(False, "cooldown_active: 该目标处于负反馈冷却期",
                       "冷却期内禁止写操作；先 observe，等冷却结束再调整。")
    if p.action_type == "add_negative_exact":
        hit = _protected_hit(p.target, terms)
        if hit:
            return _result(False, f"protected_term: target 命中受保护核心词 `{hit}`，禁止否定",
                           "改用 observe 持续观察；确需降本时对非核心词做小幅 adjust_bid（不超过幅度上限）。")
    limit = cfg.max_change_pct * 100
    if abs(p.change_pct) > limit:
        return _result(False, f"change_pct_exceeds_limit: |change_pct|={abs(p.change_pct):.2f}% 超过上限 {limit:.2f}%",
                       f"缩小幅度到 ±{limit:.2f}% 以内（分批小幅调整）后重试。")
    return _result(True)
