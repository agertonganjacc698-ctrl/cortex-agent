"""Card 05：core/approval.py 状态机与 E14/E15/E16 回归测试。

- E14 连续审批/执行两次：CAS 只让第一次生效，第二次幂等拒绝；
- E15 写接口 500：立刻关写开关，真实写前快照可一键回滚并落 ROLLED_BACK；
- E16 写接口 5s 超时：严禁重试，直接标 PENDING_VERIFY 待回查；
- 外加：硬闸排在写开关之前、开关关闭保持 APPROVED、120 分钟 TTL、
  幂等键确定性与重复拒绝、回滚边界与 ACI 防呆。
"""
from __future__ import annotations

import json

import pytest

from cortex_agent.core.approval import (
    APPROVED,
    EXECUTED,
    FAILED,
    PENDING,
    PENDING_VERIFY,
    ROLLED_BACK,
)
from cortex_agent.core.store import Store
from cortex_agent.evals.approval_fakes import (
    T0,
    FakeRollback,
    FakeWriter,
    make_manager,
    proposal_data,
)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "cortex.db")
    yield s
    s.close()


@pytest.fixture
def clock():
    return {"now": T0}


# ---- 正常状态机 ------------------------------------------------------------

def test_pending_to_approved_to_executed_with_audit_id(store, clock):
    writer = FakeWriter()
    m = make_manager(store, clock, writer)
    m.operate_on()

    queued = m.enqueue(proposal_data(), approval_id="APR-1")
    assert queued["ok"] is True
    assert queued["state"] == PENDING
    assert queued["expires_at"] == T0 + 86400
    assert store.get_approval("APR-1")["expires_at"] == T0 + 86400

    assert m.approve("APR-1")["state"] == APPROVED
    done = m.execute("APR-1")

    assert done["ok"] is True
    assert done["state"] == EXECUTED
    assert done["audit_id"] == "AUD-20261223-001"
    assert len(writer.calls) == 1

    row = store.get_approval("APR-1")
    assert row["status"] == EXECUTED
    ledger = store.get_ledger("APR-1")
    assert ledger["status"] == "PENDING_CHECK"
    assert ledger["idempotency_key"] == queued["idempotency_key"]
    # 快照来自线上读取替身（1.35），不是提案里的 current_value（1.20）
    assert json.loads(ledger["before_snapshot"])["before"]["current_value"] == 1.35


# ---- E14：连续点击只执行一次 ------------------------------------------------

def test_e14_double_approval_only_executes_once(store, clock):
    writer = FakeWriter()
    m = make_manager(store, clock, writer)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")

    assert m.approve("APR-1")["ok"] is True
    second_click = m.approve("APR-1")
    assert second_click["ok"] is False
    assert second_click["reason"] == "already_resolved"
    assert second_click["state"] == APPROVED

    assert m.execute("APR-1")["ok"] is True
    second_exec = m.execute("APR-1")
    assert second_exec["ok"] is False
    assert second_exec["state"] == EXECUTED

    assert len(writer.calls) == 1
    assert store.conn.execute("SELECT COUNT(*) AS n FROM loop_ledger").fetchone()["n"] == 1


# ---- 写开关之前：幅度与保护词硬闸 -------------------------------------------

def test_magnitude_gate_fails_before_write_switch(store, clock):
    writer = FakeWriter()
    m = make_manager(store, clock, writer)  # 开关保持默认关闭
    m.enqueue(proposal_data(change_pct=-30.0), approval_id="APR-1")
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "guardrail"  # 不是 operate_off
    assert result["state"] == FAILED
    assert "change_pct" in result["error"]
    assert "缩小" in result["fix_hint"]
    assert writer.calls == []
    assert m.operate_active() is False


def test_protected_term_gate_fails_before_write_switch(store, clock):
    m = make_manager(store, clock)
    m.enqueue(
        proposal_data(action_type="add_negative_exact",
                      target="Portable Neck Fan", change_pct=-5.0),
        approval_id="APR-1",
    )
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["reason"] == "guardrail"
    assert result["state"] == FAILED
    assert "protected" in result["error"]
    assert "observe" in result["fix_hint"]


# ---- 写开关：关闭保持 APPROVED，补开后重试 ---------------------------------

def test_switch_off_keeps_approved_and_is_not_a_failure(store, clock):
    writer = FakeWriter()
    m = make_manager(store, clock, writer)
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    blocked = m.execute("APR-1")
    assert blocked["ok"] is False
    assert blocked["reason"] == "operate_off"
    assert blocked["state"] == APPROVED
    assert store.get_approval("APR-1")["status"] == APPROVED
    assert writer.calls == []

    m.operate_on()
    done = m.execute("APR-1")
    assert done["ok"] is True
    assert done["state"] == EXECUTED
    assert len(writer.calls) == 1


def test_operate_switch_defaults_off_and_expires_after_120_minutes(store, clock):
    m = make_manager(store, clock)

    assert m.operate_active() is False  # 默认关闭

    m.operate_on()
    clock["now"] = T0 + 119 * 60
    assert m.operate_active() is True
    clock["now"] = T0 + 120 * 60 + 1
    assert m.operate_active() is False  # TTL 到期自动失效
    assert m.operate_active() is False  # 过期后不会复燃

    started = clock["now"]
    m.operate_on(minutes=1)
    clock["now"] = started + 61
    assert m.operate_active() is False


# ---- E15：500 熔断 + 快照回滚 ----------------------------------------------

def test_e15_write_500_opens_circuit_and_snapshot_can_be_rolled_back(store, clock):
    writer = FakeWriter("500")
    rollback = FakeRollback()
    m = make_manager(store, clock, writer, rollback)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    failed = m.execute("APR-1")

    assert failed["ok"] is False
    assert failed["state"] == FAILED
    assert failed["reason"] == "write_failed"
    assert "500" in failed["error"]
    assert m.operate_active() is False  # 500 立刻熔断关写开关

    rolled = m.rollback("APR-1")

    assert rolled["ok"] is True
    assert rolled["state"] == ROLLED_BACK
    assert len(rollback.snapshots) == 1
    snapshot = rollback.snapshots[0]
    assert snapshot["before"]["current_value"] == 1.35  # 真实读取值
    assert snapshot["proposed_value"] == 1.00

    row = store.get_approval("APR-1")
    assert row["status"] == ROLLED_BACK
    assert json.loads(row["snapshot"]) == snapshot
    assert store.get_ledger("APR-1")["status"] == ROLLED_BACK

    again = m.rollback("APR-1")
    assert again["ok"] is False
    assert again["reason"] == "not_rollbackable"


def test_business_exception_also_opens_the_circuit(store, clock):
    writer = FakeWriter(RuntimeError("lingxing rejected: campaign archived"))
    m = make_manager(store, clock, writer)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["state"] == FAILED
    assert result["reason"] == "exception"
    assert m.operate_active() is False


# ---- E16：超时严禁重试 ------------------------------------------------------

def test_e16_timeout_never_retries_and_marks_pending_verify(store, clock):
    writer = FakeWriter("timeout")
    m = make_manager(store, clock, writer)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "timeout"
    assert result["state"] == PENDING_VERIFY
    assert len(writer.calls) == 1  # 严禁自动重试
    assert store.get_approval("APR-1")["status"] == PENDING_VERIFY

    retry = m.execute("APR-1")
    assert retry["ok"] is False
    assert len(writer.calls) == 1  # 再点也不会再写一次


# ---- 回滚边界 --------------------------------------------------------------

def test_rollback_requires_a_snapshot_from_a_real_write_attempt(store, clock):
    m = make_manager(store, clock)
    m.enqueue(proposal_data(change_pct=-30.0), approval_id="APR-1")
    m.approve("APR-1")
    assert m.execute("APR-1")["state"] == FAILED

    result = m.rollback("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "no_snapshot"


def test_rollback_after_success_restores_snapshot(store, clock):
    rollback = FakeRollback()
    m = make_manager(store, clock, FakeWriter(), rollback)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")
    m.execute("APR-1")

    rolled = m.rollback("APR-1")

    assert rolled["ok"] is True
    assert rolled["state"] == ROLLED_BACK
    assert rollback.snapshots[0]["before"]["current_value"] == 1.35


# ---- ACI 防呆 --------------------------------------------------------------

def test_enqueue_invalid_proposal_returns_aci_envelope(store, clock):
    m = make_manager(store, clock)

    result = m.enqueue({**proposal_data(), "action_type": "delete_campaign"},
                       approval_id="APR-X")

    assert result["ok"] is False
    assert result["error"]
    assert result["fix_hint"]


def test_unknown_approval_is_rejected_by_every_transition(store, clock):
    m = make_manager(store, clock)

    for transition in (m.approve, m.execute, m.rollback):
        result = transition("APR-missing")
        assert result["ok"] is False
        assert result["reason"] == "unknown"
