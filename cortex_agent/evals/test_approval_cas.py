"""Card 05 复核补强：CAS 落库失败、账本分叉与 ACI 边界。

- 读取函数返回 None：fail-closed，不写、不落账本；
- expires_at 为 NULL：按过期处理；
- rollback_fn 返回 ok=False：rollback_failed，状态原样保留；
- execute 返回 {"timeout": True}：PENDING_VERIFY，严禁重试；
- CAS rowcount 为 0（并发抢占）：绝不回报未真正提交的状态；
- operate_on 非数字入参：结构化 ACI 信封，不抛 ValueError；
- 快照携带 currency，保证回滚信息完整。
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
    ApprovalManager,
)
from cortex_agent.core.store import Store
from cortex_agent.evals.approval_fakes import (
    POLICY,
    PROTECTED,
    T0,
    FakeReader,
    FakeRollback,
    FakeWriter,
    make_manager,
    proposal_data,
    ready_manager,
)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "cortex.db")
    yield s
    s.close()


@pytest.fixture
def racing_store(tmp_path):
    s = RacingStore(tmp_path / "racing.db")
    yield s
    s.close()


@pytest.fixture
def clock():
    return {"now": T0}


class RacingStore(Store):
    """可编程 CAS 抢占：让下一次指定状态更新返回 0，模拟并发对手先提交。"""

    def __init__(self, path):
        super().__init__(path)
        self.lose_approval_to = None
        self.lose_ledger = False

    def cas_update_approval(self, approval_id, expected_status, new_status, **fields):
        if self.lose_approval_to == new_status:
            self.lose_approval_to = None
            return 0
        return super().cas_update_approval(approval_id, expected_status, new_status, **fields)

    def cas_update_ledger(self, ledger_id, expected_status, new_status, **fields):
        if self.lose_ledger:
            self.lose_ledger = False
            return 0
        return super().cas_update_ledger(ledger_id, expected_status, new_status, **fields)


# ---- 读取/过期/回滚/字典超时：fail-closed 分支 ------------------------------

def test_reader_returning_none_fails_closed(store, clock):
    writer = FakeWriter()
    m = make_manager(store, clock, writer, reader=lambda proposal: None)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "snapshot_failed"
    assert "为空" in result["error"]
    assert result["state"] == APPROVED
    assert writer.calls == []
    assert store.get_approval("APR-1")["snapshot"] is None
    assert store.get_ledger("APR-1") is None


def test_null_expires_at_is_treated_as_expired(store, clock):
    m = make_manager(store, clock)
    m.enqueue(proposal_data(), approval_id="APR-1")
    store.conn.execute("UPDATE approvals SET expires_at = NULL WHERE id = 'APR-1'")
    store.conn.commit()

    result = m.approve("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "expired"
    assert result["state"] == FAILED
    assert store.get_approval("APR-1")["status"] == FAILED


def test_rollback_fn_failure_keeps_state(store, clock):
    rollback = FakeRollback(ok=False)
    m = ready_manager(store, clock, FakeWriter(), rollback_fn=rollback)
    assert m.execute("APR-1")["state"] == EXECUTED

    result = m.rollback("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "rollback_failed"
    assert result["state"] == EXECUTED
    assert result["fix_hint"]
    assert len(rollback.snapshots) == 1
    assert store.get_approval("APR-1")["status"] == EXECUTED


def test_dict_timeout_result_marks_pending_verify_without_retry(store, clock):
    calls = []

    def writer(proposal):
        calls.append(proposal)
        return {"timeout": True}

    m = ready_manager(store, clock, writer)

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "timeout"
    assert result["state"] == PENDING_VERIFY
    assert len(calls) == 1
    assert store.get_approval("APR-1")["status"] == PENDING_VERIFY
    assert store.get_ledger("APR-1")["status"] == PENDING_VERIFY
    assert m.execute("APR-1")["ok"] is False
    assert len(calls) == 1  # 严禁自动重试


# ---- CAS rowcount 为 0：绝不回报未真正提交的状态 ---------------------------

def test_expire_cas_loss_reports_conflict_not_expired(racing_store, clock):
    m = make_manager(racing_store, clock)
    m.enqueue(proposal_data(), approval_id="APR-1")
    clock["now"] = T0 + 86400
    racing_store.lose_approval_to = FAILED

    result = m.approve("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "cas_lost"
    assert result["state"] == PENDING
    assert racing_store.get_approval("APR-1")["status"] == PENDING


def test_execute_success_cas_loss_is_not_reported_as_executed(racing_store, clock):
    writer = FakeWriter()
    m = make_manager(racing_store, clock, writer)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")
    racing_store.lose_approval_to = EXECUTED

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "cas_lost"
    assert result["state"] == APPROVED
    assert len(writer.calls) == 1
    assert racing_store.get_approval("APR-1")["status"] == APPROVED


def test_settle_ledger_cas_loss_is_exposed(racing_store, clock):
    m = ready_manager(racing_store, clock, FakeWriter("500"))
    racing_store.lose_ledger = True

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "write_failed"
    assert result["ledger_updated"] is False
    assert result["approval_updated"] is True
    assert racing_store.get_approval("APR-1")["status"] == FAILED
    assert racing_store.get_ledger("APR-1")["status"] == "PENDING_CHECK"


def test_rollback_ledger_cas_loss_is_exposed(racing_store, clock):
    m = ready_manager(racing_store, clock, FakeWriter(), FakeRollback())
    assert m.execute("APR-1")["state"] == EXECUTED
    racing_store.lose_ledger = True

    result = m.rollback("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "ledger_cas_lost"
    assert result["state"] == ROLLED_BACK
    assert racing_store.get_approval("APR-1")["status"] == ROLLED_BACK
    assert racing_store.get_ledger("APR-1")["status"] == "PENDING_CHECK"


# ---- FAILED 流转的 CAS rowcount：失败必须真的落库才算失败 -------------------

def test_guardrail_failed_cas_loss_is_reported_as_conflict(racing_store, clock):
    m = make_manager(racing_store, clock)  # 写开关保持关闭，硬闸仍须先判
    m.enqueue(proposal_data(change_pct=-30.0), approval_id="APR-1")
    m.approve("APR-1")
    racing_store.lose_approval_to = FAILED

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "cas_lost"
    assert result["state"] == APPROVED
    assert racing_store.get_approval("APR-1")["status"] == APPROVED


def test_no_executor_failed_cas_loss_is_reported_as_conflict(racing_store, clock):
    m = ApprovalManager(racing_store, policy=POLICY, protected_terms=PROTECTED,
                        read_current_fn=FakeReader(), clock=lambda: clock["now"])
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")
    racing_store.lose_approval_to = FAILED

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "cas_lost"
    assert result["state"] == APPROVED
    assert racing_store.get_approval("APR-1")["status"] == APPROVED


def test_invalid_proposal_failed_cas_loss_is_reported_as_conflict(racing_store, clock):
    m = make_manager(racing_store, clock)
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")
    racing_store.conn.execute("UPDATE approvals SET proposal = 'not json' WHERE id = 'APR-1'")
    racing_store.conn.commit()
    racing_store.lose_approval_to = FAILED

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "cas_lost"
    assert result["state"] == APPROVED
    assert racing_store.get_approval("APR-1")["status"] == APPROVED

# ---- ACI 防呆与快照完整性 --------------------------------------------------

def test_operate_on_non_numeric_minutes_returns_aci_envelope(store, clock):
    m = make_manager(store, clock)

    result = m.operate_on(minutes="abc")

    assert result["ok"] is False
    assert result["reason"] == "invalid_minutes"
    assert result["error"]
    assert result["fix_hint"]
    assert m.operate_active() is False


def test_snapshot_carries_currency_for_rollback(store, clock):
    rollback = FakeRollback()
    m = ready_manager(store, clock, FakeWriter(), rollback_fn=rollback)

    done = m.execute("APR-1")

    assert done["snapshot"]["currency"] == "USD"
    stored = json.loads(store.get_approval("APR-1")["snapshot"])
    assert stored["currency"] == "USD"
    assert m.rollback("APR-1")["ok"] is True
    assert rollback.snapshots[0]["currency"] == "USD"
