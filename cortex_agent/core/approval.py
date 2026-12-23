"""资金安全状态机：审批 → 执行 → 熔断 → 回滚（02 架构第 4 节 / 第 5 节补丁 #2）。
PENDING -> APPROVED -> EXECUTED | FAILED | PENDING_VERIFY | ROLLED_BACK 全走 store CAS；执行前
policy 硬闸 -> operate 写开关 -> sha256 幂等键；真实快照、熔断、超时不重试；严禁 import amazon/。
"""
from __future__ import annotations

import hashlib
import json
import time

from .policy import ActionProposal, PolicyConfig, check_proposal
from .store import Store

PENDING, APPROVED, EXECUTED = "PENDING", "APPROVED", "EXECUTED"
FAILED, PENDING_VERIFY, ROLLED_BACK = "FAILED", "PENDING_VERIFY", "ROLLED_BACK"
APPROVAL_TTL_SECONDS, MAX_OPERATE_MINUTES = 24 * 60 * 60, 480  # 审批 24h；写开关旧上限 480 分钟

def idempotency_key(proposal, now=None) -> str:
    """sha256(sid|campaign_id|target|action_type|UTC date)：同一天同一动作只写一次。"""
    p = proposal if isinstance(proposal, ActionProposal) else ActionProposal.model_validate(proposal)
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else float(now)))
    raw = "|".join((p.sid, p.campaign_id, p.target, p.action_type, day))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def _envelope(ok, *, reason="", state="", error="", fix_hint="", **extra):
    return {"ok": ok, "reason": reason, "state": state, "error": error, "fix_hint": fix_hint, **extra}

class ApprovalManager:
    """单个 Store 上的审批状态机；写接口/回滚/线上读取由 adapters 注入，core 不认识领星。"""
    def __init__(self, store: Store, *, policy=None, protected_terms=(), execute_fn=None,
                 rollback_fn=None, read_current_fn=None, clock=None, operate_ttl_minutes=None):
        self.store = store
        self.policy = policy if isinstance(policy, PolicyConfig) else PolicyConfig.model_validate(policy or {})
        self.protected_terms = ((protected_terms,) if isinstance(protected_terms, str)
                                else tuple(protected_terms or ()))
        self._execute_fn, self._rollback_fn = execute_fn, rollback_fn
        self._read_current_fn, self._clock = read_current_fn, clock or time.time
        ttl = int(operate_ttl_minutes or self.policy.operate_ttl_minutes)
        self._ttl_seconds = min(ttl, MAX_OPERATE_MINUTES) * 60
        self._operate_expires_at = 0.0  # 写开关目前只在进程内生效，跨进程持久化留给后续切片。
    def operate_on(self, minutes=None, now=None) -> dict:
        try:
            want = self._ttl_seconds // 60 if minutes is None else int(minutes)
        except (TypeError, ValueError):
            return _envelope(False, reason="invalid_minutes", error=f"写开关时长必须是整数分钟：{minutes!r}",
                             fix_hint=f"传入 1~{MAX_OPERATE_MINUTES} 的整数分钟，如 operate_on(minutes=120)。")
        if want > MAX_OPERATE_MINUTES:
            return _envelope(False, reason="operate_ttl_exceeds_limit", error=f"写开关时长 {want} 分钟超过上限",
                             fix_hint=f"把 minutes 调到 {MAX_OPERATE_MINUTES} 以内再开启。")
        self._operate_expires_at = self._now(now) + max(1, want) * 60
        return {"ok": True, "active": True, "expires_at": self._operate_expires_at}
    def operate_off(self) -> dict:
        self._operate_expires_at = 0.0
        return {"ok": True, "active": False}
    def operate_active(self, now=None) -> bool:
        if self._operate_expires_at <= self._now(now):  # TTL 到期即失效清零，绝不允许残留时间戳复燃
            self._operate_expires_at = 0.0
            return False
        return True
    def _now(self, now=None) -> float:
        return float(self._clock() if now is None else now)
    def _cas_conflict(self, approval_id, action) -> dict:
        current = self.store.get_approval(approval_id)  # CAS 抢占失败：如实回报状态，绝不假装已提交
        return _envelope(False, reason="cas_lost", state=current["status"] if current else "",
                         error=f"{action}时状态已被并发修改，未写入本状态",
                         fix_hint="刷新后查看当前状态；外部动作已发出时先核对线上值，不要重复执行。")
    def enqueue(self, proposal, approval_id=None) -> dict:
        try:
            p = proposal if isinstance(proposal, ActionProposal) else ActionProposal.model_validate(proposal)
        except Exception as exc:  # noqa: BLE001 - ACI：任何非法入参都回信封
            return _envelope(False, reason="invalid_proposal", error=f"提案不满足强契约：{exc}",
                             fix_hint="按 ActionProposal 契约补齐必填字段并使用合法 action_type。")
        now = self._now()
        key = idempotency_key(p, now=now)
        aid = approval_id or p.proposal_id
        expires_at = int(now) + APPROVAL_TTL_SECONDS
        if not self.store.create_approval(aid, p.model_dump(), status=PENDING,
                                          idempotency_key=key, expires_at=expires_at):
            return _envelope(False, reason="duplicate", state=PENDING, error="同一审批单号或幂等键已存在",
                             fix_hint="同一天同一动作只入单一次；请复用原审批单。")
        return {"ok": True, "approval_id": aid, "state": PENDING, "idempotency_key": key, "expires_at": expires_at}
    def _expired(self, row) -> bool:
        exp = row["expires_at"]
        return not exp or int(exp) <= int(self._now())  # 无有效期也按过期处理（fail-closed）
    def _expire(self, approval_id, row) -> dict:
        if not self.store.cas_update_approval(approval_id, row["status"], FAILED, detail="expired"):
            return self._cas_conflict(approval_id, "标记过期")
        return _envelope(False, reason="expired", state=FAILED, error="审批已超过有效期",
                         fix_hint="重新发起提案并审批；过期单必须重新入单。")
    def approve(self, approval_id: str) -> dict:
        row = self.store.get_approval(approval_id)
        if row is None:
            return self._unknown()
        if row["status"] == PENDING and self._expired(row):
            return self._expire(approval_id, row)
        if not self.store.cas_update_approval(approval_id, PENDING, APPROVED, detail="approved"):
            current = self.store.get_approval(approval_id)
            return _envelope(False, reason="already_resolved", state=current["status"] if current else "",
                             error="该审批已被处理过（重复点击无效）", fix_hint="先查看当前状态再决定下一步。")
        return {"ok": True, "approval_id": approval_id, "state": APPROVED}
    def execute(self, approval_id: str) -> dict:
        row = self.store.get_approval(approval_id)
        if row is None:
            return self._unknown()
        if row["status"] != APPROVED:
            return _envelope(False, reason="not_executable", state=row["status"],
                             error=f"当前状态 {row['status']} 不可执行", fix_hint="只有 APPROVED 状态的审批才能执行。")
        if self._expired(row):
            return self._expire(approval_id, row)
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
            return _envelope(False, reason="guardrail", state=FAILED, error=verdict["error"],
                             fix_hint=verdict["fix_hint"])
        # 关 ②：写开关。关着时保持 APPROVED 可重试，绝不判 FAILED。
        if not self.operate_active():
            return _envelope(False, reason="operate_off", state=APPROVED, error="写开关未开启，动作不可执行",
                             fix_hint="先 operate_on() 开启写开关（默认 120 分钟后自动失效）再重试。")
        # 关 ③：幂等键。审批记录唯一存键，外环账本再唯一插一次，重复即拒绝。
        key = row["idempotency_key"] or idempotency_key(p, now=self._now())
        if self.store.get_ledger(approval_id) is not None:
            return _envelope(False, reason="duplicate", state=APPROVED, error="该审批已写入外环账本，禁止重复执行",
                             fix_hint="同一动作只执行一次；需要修正先回滚再重新提案。")
        if self._execute_fn is None:  # 无执行器绝不落账本，避免幽灵 PENDING_CHECK
            self.store.cas_update_approval(approval_id, APPROVED, FAILED, detail="未配置外部写接口")
            return _envelope(False, reason="no_executor", state=FAILED, error="未注入 execute_fn，无法真实写入",
                             fix_hint="由 adapters 注入外部写接口后再执行。")
        # 真实写前快照：只能由注入的线上读取函数现场读取，绝不用提案字段冒充。
        snapshot, why, err = self._snapshot(p, approval_id)
        if snapshot is None:
            return _envelope(False, reason=why, state=APPROVED, error=err,
                             fix_hint="注入 read_current_fn 并确保线上值可读后重试；绝不拿提案字段冒充快照。")
        if not self.store.cas_update_approval(approval_id, APPROVED, APPROVED, snapshot=snapshot):
            return _envelope(False, reason="not_executable", state="",
                             error="状态已被其他操作改变", fix_hint="刷新后查看当前状态。")
        try:
            ledger_id = self.store.add_ledger_entry(
                action_id=approval_id, idempotency_key=key, sid=p.sid, asin=p.asin,
                campaign_id=p.campaign_id, mode="live", action_type=p.action_type, target=p.target,
                currency=p.evidence.currency, before_snapshot=snapshot,
                expected_outcome={"change_pct": p.change_pct, "reason": p.reason})
        except Exception:  # noqa: BLE001 - UNIQUE 幂等键冲突 = 已执行过
            return _envelope(False, reason="duplicate", state=APPROVED, error="幂等键已存在于外环账本，拒绝重复写入",
                             fix_hint="同一动作一天只写一次；先核对线上值。")
        try:
            result = self._execute_fn(p)
        except TimeoutError as exc:
            return self._envelope_timeout(
                f"写接口超时，结果未知：{exc}",
                self._settle(ledger_id, approval_id, PENDING_VERIFY, f"写接口超时，待回查：{exc}"))
        except Exception as exc:  # noqa: BLE001 - 业务异常一律熔断
            self.operate_off()
            extra = self._settle(ledger_id, approval_id, FAILED, f"写接口异常：{exc}")
            return _envelope(False, reason="exception", state=FAILED, error=f"写接口异常：{exc}",
                             fix_hint="写开关已自动关闭；核对线上值后可 rollback 快照。", **extra)
        if isinstance(result, dict) and result.get("timeout"):
            return self._envelope_timeout(
                "写接口超时，结果未知",
                self._settle(ledger_id, approval_id, PENDING_VERIFY, "写接口超时，待回查"))
        if not isinstance(result, dict) or not result.get("ok"):
            status = result.get("status") if isinstance(result, dict) else None
            detail = str(result.get("detail") or "写入失败") if isinstance(result, dict) else str(result)
            detail = f"HTTP {status}：{detail}" if status else detail
            self.operate_off()
            extra = self._settle(ledger_id, approval_id, FAILED, detail)
            return _envelope(False, reason="write_failed", state=FAILED, error=detail,
                             fix_hint="写开关已自动关闭；核对线上值后可 rollback 快照。", **extra)
        audit_id = str(result.get("audit_id") or "")
        detail = str(result.get("detail") or "written")
        done = dict(snapshot, audit_id=audit_id)
        if p.action_type == "add_negative_exact" or result.get("target_ids"):
            done["target_ids"] = list(result.get("target_ids") or [])
        if not self.store.cas_update_approval(approval_id, APPROVED, EXECUTED, audit_id=audit_id,
                                             detail=detail, snapshot=done):
            return self._cas_conflict(approval_id, "记录执行成功")
        return {"ok": True, "approval_id": approval_id, "state": EXECUTED,
                "audit_id": audit_id, "detail": detail, "snapshot": done}
    def _settle(self, ledger_id, approval_id, new_status, detail) -> dict:
        ledger_ok = bool(self.store.cas_update_ledger(ledger_id, "PENDING_CHECK", new_status))
        approval_ok = bool(self.store.cas_update_approval(approval_id, APPROVED, new_status, detail=detail))
        return {} if ledger_ok and approval_ok else {"ledger_updated": ledger_ok, "approval_updated": approval_ok}
    @staticmethod
    def _envelope_timeout(error: str, extra=None) -> dict:
        return _envelope(False, reason="timeout", state=PENDING_VERIFY, error=error,
                         fix_hint="严禁自动重试；先回查线上当前值，再决定回滚或放行。", **(extra or {}))
    def rollback(self, approval_id: str) -> dict:  # EXECUTED / FAILED / PENDING_VERIFY -> ROLLED_BACK
        row = self.store.get_approval(approval_id)
        if row is None:
            return self._unknown()
        state = row["status"]
        if state not in {EXECUTED, FAILED, PENDING_VERIFY}:
            return _envelope(False, reason="not_rollbackable", state=state, error=f"当前状态 {state} 不可回滚",
                             fix_hint="只有已执行/失败/待回查的审批才可回滚。")
        if not row["snapshot"]:
            return _envelope(False, reason="no_snapshot", state=state, error="没有写前快照，无从回滚",
                             fix_hint="只有真正尝试过外部写入的审批才带快照。")
        snapshot = json.loads(row["snapshot"])
        if self._rollback_fn is None:  # 有快照就必须真的有回滚执行器，绝不假成功
            return _envelope(False, reason="no_rollback_fn", state=state, error="未注入 rollback_fn，不能假装回滚成功",
                             fix_hint="由 adapters 注入回滚接口后再试；当前状态保持不变。")
        try:
            result = self._rollback_fn(snapshot)
        except Exception as exc:  # noqa: BLE001
            return _envelope(False, reason="rollback_exception", state=state, error=f"回滚异常：{exc}",
                             fix_hint="人工核对线上值，未确认前不要重复回滚。")
        if not isinstance(result, dict) or not result.get("ok"):
            detail = str(result.get("detail")) if isinstance(result, dict) else str(result)
            return _envelope(False, reason="rollback_failed", state=state, error=detail or "回滚接口未成功",
                             fix_hint="线上值未确认前不要重试回滚。")
        if not self.store.cas_update_approval(approval_id, state, ROLLED_BACK, detail="rolled back"):
            current = self.store.get_approval(approval_id)
            return _envelope(False, reason="cas_lost", state=current["status"] if current else "",
                             error="状态已被其他操作改变", fix_hint="刷新后查看当前状态。")
        ledger = self.store.get_ledger(approval_id)
        if ledger is not None and not self.store.cas_update_ledger(ledger["id"], ledger["status"], ROLLED_BACK):
            return _envelope(False, reason="ledger_cas_lost", state=ROLLED_BACK,
                             error="审批已回滚但账本状态被并发修改", fix_hint="核对账本后人工同步；不要重复回滚。")
        return {"ok": True, "approval_id": approval_id, "state": ROLLED_BACK, "snapshot": snapshot}
    def status(self, approval_id: str):
        row = self.store.get_approval(approval_id)
        if row is None:
            return None
        snap = json.loads(row["snapshot"]) if row["snapshot"] else None
        return {"approval_id": row["id"], "state": row["status"], "idempotency_key": row["idempotency_key"],
                "audit_id": row["audit_id"], "detail": row["detail"], "expires_at": row["expires_at"], "snapshot": snap}
    def _snapshot(self, p: ActionProposal, approval_id: str):
        if self._read_current_fn is None:
            return None, "no_reader", "未注入线上读取函数，无法生成真实写前快照"
        try:
            current = self._read_current_fn(p)
        except Exception as exc:  # noqa: BLE001
            return None, "snapshot_failed", f"线上当前值读取失败：{exc}"
        if current is None:
            return None, "snapshot_failed", "线上当前值为空，拒绝写入"
        return {"approval_id": approval_id, "proposal_id": p.proposal_id, "sid": p.sid, "asin": p.asin,
                "campaign_id": p.campaign_id, "action_type": p.action_type, "target": p.target,
                "before": current, "proposed_value": p.proposed_value, "change_pct": p.change_pct,
                "currency": p.evidence.currency, "captured_at": int(self._now())}, "", ""
    @staticmethod
    def _unknown() -> dict:
        return _envelope(False, reason="unknown", error="审批项不存在或已被清理",
                         fix_hint="确认 approval_id；必要时重新 enqueue。")
