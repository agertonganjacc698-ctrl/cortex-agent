"""资金安全状态机：审批 → 执行 → 熔断 → 回滚。

依据 02_TARGET_ARCHITECTURE.md 第 4 节与第 5 节补丁 #2：状态流转
PENDING -> APPROVED -> EXECUTED | FAILED | PENDING_VERIFY | ROLLED_BACK 全部走 store 的
CAS 原子更新防重复点击；执行前三关为 policy 硬闸 -> operate 写开关（120 分钟 TTL）->
sha256 幂等键；写前快照，500/业务异常熔断，超时严禁重试。
只用标准库 hashlib/time/json 与 core/store.py、core/policy.py；严禁 import amazon/ 或 adapters/。
"""
from __future__ import annotations

import hashlib
import json
import time

from .policy import ActionProposal, PolicyConfig, check_proposal
from .store import Store

PENDING = "PENDING"
APPROVED = "APPROVED"
EXECUTED = "EXECUTED"
FAILED = "FAILED"
PENDING_VERIFY = "PENDING_VERIFY"
ROLLED_BACK = "ROLLED_BACK"
_ROLLBACKABLE = frozenset({EXECUTED, FAILED, PENDING_VERIFY})


def idempotency_key(proposal, now=None) -> str:
    """sha256(sid|campaign_id|target|action_type|UTC date)：同一天同一动作只写一次。"""
    p = proposal if isinstance(proposal, ActionProposal) else ActionProposal.model_validate(proposal)
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else float(now)))
    raw = "|".join((p.sid, p.campaign_id, p.target, p.action_type, day))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _envelope(ok, *, reason="", state="", error="", fix_hint="", **extra):
    """统一 ACI 信封：失败必带可自愈的 fix_hint，绝不抛原始 Traceback。"""
    return {"ok": ok, "reason": reason, "state": state, "error": error,
            "fix_hint": fix_hint, **extra}


class ApprovalManager:
    """单个 Store 上的审批状态机；写接口/回滚函数由 adapters 注入，core 不认识领星。"""

    def __init__(self, store: Store, *, policy=None, protected_terms=(), execute_fn=None,
                 rollback_fn=None, clock=None, operate_ttl_minutes=None):
        self.store = store
        self.policy = policy if isinstance(policy, PolicyConfig) else PolicyConfig.model_validate(policy or {})
        self.protected_terms = ((protected_terms,) if isinstance(protected_terms, str)
                                else tuple(protected_terms or ()))
        self._execute_fn, self._rollback_fn = execute_fn, rollback_fn
        self._clock = clock or time.time
        self._ttl_seconds = int(operate_ttl_minutes or self.policy.operate_ttl_minutes) * 60
        self._operate_expires_at = 0.0

    # ---- 写开关（默认关闭，开启后 TTL 自动失效） ---------------------------
    def operate_on(self, minutes=None, now=None) -> dict:
        ttl = self._ttl_seconds if minutes is None else max(1, int(minutes)) * 60
        self._operate_expires_at = self._now(now) + ttl
        return {"ok": True, "active": True, "expires_at": self._operate_expires_at}

    def operate_off(self) -> dict:
        self._operate_expires_at = 0.0
        return {"ok": True, "active": False}

    def operate_active(self, now=None) -> bool:
        """TTL 到期即自动失效并清零，绝不允许残留时间戳复燃。"""
        if self._operate_expires_at <= self._now(now):
            self._operate_expires_at = 0.0
            return False
        return True

    def _now(self, now=None) -> float:
        return float(self._clock() if now is None else now)

    # ---- PENDING：入单 -----------------------------------------------------
    def enqueue(self, proposal, approval_id=None) -> dict:
        try:
            p = proposal if isinstance(proposal, ActionProposal) else ActionProposal.model_validate(proposal)
        except Exception as exc:  # noqa: BLE001 - ACI：任何非法入参都回信封
            return _envelope(False, reason="invalid_proposal", error=f"提案不满足强契约：{exc}",
                             fix_hint="按 ActionProposal 契约补齐必填字段并使用合法 action_type。")
        key = idempotency_key(p, now=self._now())
        aid = approval_id or p.proposal_id
        if not self.store.create_approval(aid, p.model_dump(), status=PENDING, idempotency_key=key):
            return _envelope(False, reason="duplicate", state=PENDING, error="同一审批单号或幂等键已存在",
                             fix_hint="同一天同一动作只入单一次；请复用原审批单。")
        return {"ok": True, "approval_id": aid, "state": PENDING, "idempotency_key": key}

    # ---- PENDING -> APPROVED：CAS 消费第一次点击 ----------------------------
    def approve(self, approval_id: str) -> dict:
        if self.store.get_approval(approval_id) is None:
            return self._unknown()
        if not self.store.cas_update_approval(approval_id, PENDING, APPROVED, detail="approved"):
            current = self.store.get_approval(approval_id)
            return _envelope(False, reason="already_resolved", state=current["status"] if current else "",
                             error="该审批已被处理过（重复点击无效）",
                             fix_hint="不要重复点击；先查看当前状态再决定下一步。")
        return {"ok": True, "approval_id": approval_id, "state": APPROVED}

    # ---- APPROVED -> EXECUTED | FAILED | PENDING_VERIFY ---------------------
    def execute(self, approval_id: str) -> dict:
        row = self.store.get_approval(approval_id)
        if row is None:
            return self._unknown()
        if row["status"] != APPROVED:
            return _envelope(False, reason="not_executable", state=row["status"],
                             error=f"当前状态 {row['status']} 不可执行",
                             fix_hint="只有 APPROVED 状态的审批才能执行。")
        try:
            p = ActionProposal.model_validate(json.loads(row["proposal"]))
        except Exception as exc:  # noqa: BLE001
            self.store.cas_update_approval(approval_id, APPROVED, FAILED, detail=f"提案解析失败：{exc}")
            return _envelope(False, reason="invalid_proposal", state=FAILED, error=str(exc),
                             fix_hint="重新生成合法提案并重新入单。")

        # 关 ①：幅度/保护词/冷却硬闸，必须先于写开关；越界直接 FAILED。
        in_cooldown = self.store.is_rejected_in_cooldown(p.sid, p.campaign_id, p.target, p.action_type)
        verdict = check_proposal(p, self.policy, self.protected_terms, in_cooldown=in_cooldown)
        if not verdict["ok"]:
            self.store.cas_update_approval(approval_id, APPROVED, FAILED, detail=verdict["error"])
            return _envelope(False, reason="guardrail", state=FAILED,
                             error=verdict["error"], fix_hint=verdict["fix_hint"])

        # 关 ②：写开关。关着时保持 APPROVED 可重试，绝不判 FAILED。
        if not self.operate_active():
            return _envelope(False, reason="operate_off", state=APPROVED,
                             error="写开关未开启，动作不可执行",
                             fix_hint="先 operate_on() 开启写开关（默认 120 分钟后自动失效）再重试。")

        # 关 ③：幂等键。审批记录唯一存键，外环账本再唯一插一次，重复即拒绝。
        key = row["idempotency_key"] or idempotency_key(p, now=self._now())
        if self.store.get_ledger(approval_id) is not None:
            return _envelope(False, reason="duplicate", state=APPROVED,
                             error="该审批已写入外环账本，禁止重复执行",
                             fix_hint="同一动作只执行一次；需要修正先回滚再重新提案。")

        snapshot = self._snapshot(p, approval_id)
        if not self.store.cas_update_approval(approval_id, APPROVED, APPROVED, snapshot=snapshot):
            return _envelope(False, reason="not_executable", state="",
                             error="状态已被其他操作改变", fix_hint="刷新后查看当前状态。")
        try:
            self.store.add_ledger_entry(
                action_id=approval_id, idempotency_key=key, sid=p.sid, asin=p.asin,
                campaign_id=p.campaign_id, mode="live", action_type=p.action_type,
                target=p.target, currency=p.evidence.currency, before_snapshot=snapshot,
                expected_outcome={"change_pct": p.change_pct, "reason": p.reason})
        except Exception:  # noqa: BLE001 - UNIQUE 幂等键冲突 = 已执行过
            return _envelope(False, reason="duplicate", state=APPROVED,
                             error="幂等键已存在于外环账本，拒绝重复写入",
                             fix_hint="同一动作一天只写一次；先核对线上值。")

        if self._execute_fn is None:
            self.store.cas_update_approval(approval_id, APPROVED, FAILED, detail="未配置外部写接口")
            return _envelope(False, reason="no_executor", state=FAILED, error="未注入 execute_fn，无法真实写入",
                             fix_hint="由 adapters 注入外部写接口后再执行。")

        try:
            result = self._execute_fn(p)
        except TimeoutError as exc:
            # 超时 = 结果未知：严禁重试，等回查线上当前值。
            self.store.cas_update_approval(approval_id, APPROVED, PENDING_VERIFY,
                                           detail=f"写接口超时，待回查：{exc}")
            return self._envelope_timeout(f"写接口超时，结果未知：{exc}")
        except Exception as exc:  # noqa: BLE001 - 业务异常一律熔断
            self.operate_off()
            self.store.cas_update_approval(approval_id, APPROVED, FAILED, detail=f"写接口异常：{exc}")
            return _envelope(False, reason="exception", state=FAILED, error=f"写接口异常：{exc}",
                             fix_hint="写开关已自动关闭；核对线上值后可 rollback 快照。")

        if isinstance(result, dict) and result.get("timeout"):
            self.store.cas_update_approval(approval_id, APPROVED, PENDING_VERIFY, detail="写接口超时，待回查")
            return self._envelope_timeout("写接口超时，结果未知")
        if not isinstance(result, dict) or not result.get("ok"):
            status = result.get("status") if isinstance(result, dict) else None
            detail = str(result.get("detail") or "写入失败") if isinstance(result, dict) else str(result)
            detail = f"HTTP {status}：{detail}" if status else detail
            self.operate_off()
            self.store.cas_update_approval(approval_id, APPROVED, FAILED, detail=detail)
            return _envelope(False, reason="write_failed", state=FAILED, error=detail,
                             fix_hint="写开关已自动关闭；核对线上值后可 rollback 快照。")

        audit_id = str(result.get("audit_id") or "")
        detail = str(result.get("detail") or "written")
        self.store.cas_update_approval(approval_id, APPROVED, EXECUTED, audit_id=audit_id, detail=detail)
        return {"ok": True, "approval_id": approval_id, "state": EXECUTED,
                "audit_id": audit_id, "detail": detail, "snapshot": snapshot}

    @staticmethod
    def _envelope_timeout(error: str) -> dict:
        return _envelope(False, reason="timeout", state=PENDING_VERIFY, error=error,
                         fix_hint="严禁自动重试；先回查线上当前值，再决定回滚或放行。")

    # ---- EXECUTED / FAILED / PENDING_VERIFY -> ROLLED_BACK ------------------
    def rollback(self, approval_id: str) -> dict:
        row = self.store.get_approval(approval_id)
        if row is None:
            return self._unknown()
        state = row["status"]
        if state not in _ROLLBACKABLE:
            return _envelope(False, reason="not_rollbackable", state=state,
                             error=f"当前状态 {state} 不可回滚",
                             fix_hint="只有已执行/失败/待回查的审批才可回滚。")
        if not row["snapshot"]:
            return _envelope(False, reason="no_snapshot", state=state, error="没有写前快照，无从回滚",
                             fix_hint="只有真正尝试过外部写入的审批才带快照。")
        snapshot = json.loads(row["snapshot"])
        if self._rollback_fn is not None:
            try:
                result = self._rollback_fn(snapshot)
            except Exception as exc:  # noqa: BLE001
                return _envelope(False, reason="rollback_exception", state=state, error=f"回滚异常：{exc}",
                                 fix_hint="人工核对线上值，未确认前不要重复回滚。")
            if not isinstance(result, dict) or not result.get("ok"):
                detail = str(result.get("detail")) if isinstance(result, dict) else str(result)
                return _envelope(False, reason="rollback_failed", state=state,
                                 error=detail or "回滚接口未成功",
                                 fix_hint="线上值未确认前不要重试回滚。")
        if not self.store.cas_update_approval(approval_id, state, ROLLED_BACK, detail="rolled back"):
            current = self.store.get_approval(approval_id)
            return _envelope(False, reason="cas_lost", state=current["status"] if current else "",
                             error="状态已被其他操作改变", fix_hint="刷新后查看当前状态。")
        ledger = self.store.get_ledger(approval_id)
        if ledger is not None:
            self.store.cas_update_ledger(ledger["id"], ledger["status"], ROLLED_BACK)
        return {"ok": True, "approval_id": approval_id, "state": ROLLED_BACK, "snapshot": snapshot}

    # ---- 查询与内部工具 ----------------------------------------------------
    def status(self, approval_id: str):
        row = self.store.get_approval(approval_id)
        if row is None:
            return None
        return {"approval_id": row["id"], "state": row["status"], "idempotency_key": row["idempotency_key"],
                "audit_id": row["audit_id"], "detail": row["detail"],
                "snapshot": json.loads(row["snapshot"]) if row["snapshot"] else None}

    def _snapshot(self, p: ActionProposal, approval_id: str) -> dict:
        return {"approval_id": approval_id, "proposal_id": p.proposal_id, "sid": p.sid, "asin": p.asin,
                "campaign_id": p.campaign_id, "action_type": p.action_type, "target": p.target,
                "before": {"current_value": p.current_value}, "proposed_value": p.proposed_value,
                "change_pct": p.change_pct, "currency": p.evidence.currency,
                "captured_at": int(self._now())}

    @staticmethod
    def _unknown() -> dict:
        return _envelope(False, reason="unknown", error="审批项不存在或已被清理",
                         fix_hint="确认 approval_id；必要时重新 enqueue。")
