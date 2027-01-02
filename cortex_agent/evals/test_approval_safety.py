"""Card 05 审核补强：回滚执行器、真实快照、审批有效期、账本一致性与写开关上限。"""
from __future__ import annotations

import hashlib
import json
import time

import pytest

from cortex_agent.core.approval import (
    APPROVED,
    EXECUTED,
    FAILED,
    PENDING_VERIFY,
    ApprovalManager,
    idempotency_key,
)
from cortex_agent.core.store import Store
from cortex_agent.evals.approval_fakes import (
    POLICY,
    PROTECTED,
    T0,
    FakeReader,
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
def clock():
    return {"now": T0}


# ---- 1. 回滚必须有真正的执行器，绝不假成功 --------------------------------

@pytest.mark.parametrize("outcome,state", [("ok", EXECUTED), ("500", FAILED), ("timeout", PENDING_VERIFY)])
def test_rollback_without_fn_fails_closed_for_every_snapshotted_state(store, clock, outcome, state):
    m = ready_manager(store, clock, FakeWriter(outcome))
    assert m.execute("APR-1")["state"] == state
    ledger_before = store.get_ledger("APR-1")["status"]

    result = m.rollback("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "no_rollback_fn"
    assert result["state"] == state
    assert result["fix_hint"]
    # 状态与账本一律原样保留，绝不 CAS 到 ROLLED_BACK
    assert store.get_approval("APR-1")["status"] == state
    assert store.get_ledger("APR-1")["status"] == ledger_before


# ---- 2. 快照必须是写前实时读取并先落库，成功后补全可回滚信息 ----------------

class InspectingWriter:
    """在外部写接口被调用的瞬间回看数据库，证明快照与账本已经先落库。"""

    def __init__(self, store):
        self.store = store
        self.at_write = None
        self.ledger_at_write = None

    def __call__(self, proposal):
        row = self.store.get_approval("APR-1")
        self.at_write = json.loads(row["snapshot"])
        self.ledger_at_write = self.store.get_ledger("APR-1")
        return {"ok": True, "audit_id": "AUD-1", "target_ids": ["T-1", "T-2"], "detail": "added"}


def test_snapshot_is_real_and_persisted_before_external_write(store, clock):
    reader = FakeReader({"bid": 1.35})
    writer = InspectingWriter(store)
    m = make_manager(store, clock, writer, reader=reader)
    m.operate_on()
    m.enqueue(proposal_data(action_type="add_negative_exact", change_pct=-5.0),
              approval_id="APR-1")
    m.approve("APR-1")

    done = m.execute("APR-1")

    assert done["ok"] is True
    assert len(reader.calls) == 1
    # 外部写被调用时：真实读取值已在快照里、账本已建、target_ids 尚未知
    assert writer.at_write["before"] == {"bid": 1.35}
    assert "target_ids" not in writer.at_write
    assert writer.ledger_at_write is not None
    # 写成功后用执行结果补全 target_ids / audit_id 并持久化
    row = store.get_approval("APR-1")
    snapshot = json.loads(row["snapshot"])
    assert snapshot["target_ids"] == ["T-1", "T-2"]
    assert snapshot["audit_id"] == "AUD-1"
    assert row["audit_id"] == "AUD-1"
    assert done["snapshot"] == snapshot


def test_missing_reader_fails_closed_without_write_snapshot_or_ledger(store, clock):
    writer = FakeWriter()
    m = make_manager(store, clock, writer, reader=None)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "no_reader"
    assert result["state"] == APPROVED
    assert writer.calls == []
    row = store.get_approval("APR-1")
    assert row["status"] == APPROVED
    assert row["snapshot"] is None
    assert store.get_ledger("APR-1") is None


def test_reader_error_fails_closed_without_write(store, clock):
    writer = FakeWriter()
    reader = FakeReader(error=RuntimeError("lingxing read failed"))
    m = make_manager(store, clock, writer, reader=reader)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "snapshot_failed"
    assert "读取失败" in result["error"]
    assert result["state"] == APPROVED
    assert writer.calls == []
    assert store.get_approval("APR-1")["snapshot"] is None
    assert store.get_ledger("APR-1") is None


# ---- 3. 审批有效期（expires_at，对齐旧 24h TTL） ---------------------------

def test_enqueue_writes_24h_expiry(store, clock):
    m = make_manager(store, clock)

    queued = m.enqueue(proposal_data(), approval_id="APR-1")

    assert queued["expires_at"] == T0 + 86400
    assert store.get_approval("APR-1")["expires_at"] == T0 + 86400


def test_expired_pending_is_forced_failed_on_approve(store, clock):
    m = make_manager(store, clock)
    m.enqueue(proposal_data(), approval_id="APR-1")
    clock["now"] = T0 + 86400  # 恰好到期即失效

    result = m.approve("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "expired"
    assert result["state"] == FAILED
    row = store.get_approval("APR-1")
    assert row["status"] == FAILED
    assert row["detail"] == "expired"


def test_expired_approved_cannot_execute(store, clock):
    writer = FakeWriter()
    m = make_manager(store, clock, writer)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")
    clock["now"] = T0 + 86400 + 1

    result = m.execute("APR-1")

    assert result["ok"] is False
    assert result["reason"] == "expired"
    assert result["state"] == FAILED
    assert writer.calls == []
    assert store.get_approval("APR-1")["status"] == FAILED
    assert store.get_ledger("APR-1") is None


# ---- 4. 账本不得残留幽灵 PENDING_CHECK -------------------------------------

def test_missing_executor_leaves_no_ghost_ledger(store, clock):
    m = ApprovalManager(store, policy=POLICY, protected_terms=PROTECTED,
                        read_current_fn=FakeReader(), clock=lambda: clock["now"])
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")

    result = m.execute("APR-1")

    assert result["reason"] == "no_executor"
    assert result["state"] == FAILED
    assert store.get_approval("APR-1")["status"] == FAILED
    assert store.get_ledger("APR-1") is None


def test_write_failure_marks_ledger_failed(store, clock):
    m = ready_manager(store, clock, FakeWriter("500"))

    m.execute("APR-1")

    assert store.get_ledger("APR-1")["status"] == FAILED


def test_timeout_marks_ledger_pending_verify(store, clock):
    m = ready_manager(store, clock, FakeWriter("timeout"))

    m.execute("APR-1")

    assert store.get_ledger("APR-1")["status"] == PENDING_VERIFY
    assert store.get_approval("APR-1")["status"] == PENDING_VERIFY


# ---- 5. 写开关时长上限 480 分钟 --------------------------------------------

def test_operate_on_rejects_ttl_above_480_minutes(store, clock):
    m = make_manager(store, clock)
    assert m.operate_on(minutes=60)["ok"] is True

    rejected = m.operate_on(minutes=481)

    assert rejected["ok"] is False
    assert rejected["reason"] == "operate_ttl_exceeds_limit"
    assert rejected["fix_hint"]
    # 旧窗口未被覆盖
    clock["now"] = T0 + 60 * 60 - 1
    assert m.operate_active() is True
    clock["now"] = T0 + 60 * 60
    assert m.operate_active() is False


def test_operate_on_accepts_the_480_minute_cap(store, clock):
    m = make_manager(store, clock)
    assert m.operate_on(minutes=480)["ok"] is True

    clock["now"] = T0 + 480 * 60 - 1
    assert m.operate_active() is True
    clock["now"] = T0 + 480 * 60
    assert m.operate_active() is False


# ---- 6. 幂等键与重复入单 ---------------------------------------------------

def test_idempotency_key_is_deterministic_and_date_scoped():
    p = proposal_data()
    same_day_later = T0 + 3600
    assert idempotency_key(p, now=T0) == idempotency_key(p, now=same_day_later)
    assert idempotency_key(p, now=T0) != idempotency_key(p, now=T0 + 86400)
    assert idempotency_key(p, now=T0) != idempotency_key(proposal_data(target="other"), now=T0)

    day = time.strftime("%Y-%m-%d", time.gmtime(T0))
    raw = "|".join((p["sid"], p["campaign_id"], p["target"], p["action_type"], day))
    assert idempotency_key(p, now=T0) == hashlib.sha256(raw.encode("utf-8")).hexdigest()


def test_duplicate_enqueue_is_rejected_by_idempotency_key(store, clock):
    m = make_manager(store, clock)

    first = m.enqueue(proposal_data(), approval_id="APR-1")
    second = m.enqueue(proposal_data(), approval_id="APR-2")

    assert first["ok"] is True
    assert second["ok"] is False
    assert second["reason"] == "duplicate"
    assert store.get_approval("APR-2") is None
    assert store.get_approval("APR-1")["idempotency_key"] == first["idempotency_key"]
