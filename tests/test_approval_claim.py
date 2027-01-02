"""T8：审批执行前的原子认领（CAS approved → executing）。

安全攸关：并发点击 / 重放 / CLI 重试只允许一次真实写入；
写成功但状态落库失败时绝不谎报 ok=True；认领后中断停在 executing，不自动重放。
"""
from __future__ import annotations

import threading

import pytest


def _finding(before: float = 100.0, after: float = 85.0, **over):
    from cortex_agent import store_health

    kw = dict(code="ads.campaign_out_of_budget", layer="L1", severity="warn",
              action_class=store_health.STANCH, sid=1, scope="campaign",
              target_id="C1", target_name="活动", message=f"预算 {before} → {after}",
              evidence={"x": 1},
              intent={"op_type": "campaign_budget", "sid": 1, "target_id": "C1",
                      "target_name": "活动", "change": {"daily_budget": after},
                      "before": {"daily_budget": before}})
    kw.update(over)
    return store_health.Finding(**kw)


@pytest.fixture()
def approved(cortex_home, monkeypatch):
    """一个已批准（approved）的审批项；卡片更新挡在门外。"""
    from cortex_agent import approval_flow, approvals

    monkeypatch.setattr(approval_flow, "_update_card", lambda a, c: True)
    a = approvals.create(_finding(), chat_id="oc_1", message_id="om_1")
    ok, _a, why = approvals.resolve(a.id, "approve", operator="ou_me")
    assert ok, why
    return a


def _allow_write(monkeypatch, writes: list) -> None:
    from cortex_agent import lingxing_write

    monkeypatch.setattr(lingxing_write, "operate_active", lambda: True)

    def _execute(intent, dry_run=True):
        writes.append(intent)
        return {"ok": True, "dry_run": False, "audit_id": "aud1", "detail": "已执行"}

    monkeypatch.setattr(lingxing_write, "execute", _execute)


# ── 并发：只有一次真实写入 ──────────────────────────────────────────────────
def test_concurrent_execute_writes_exactly_once(approved, monkeypatch):
    """两个线程同时 execute_approved 同一个 APPROVED 审批：
    lingxing_write.execute 恰好 1 次，另一个必须返回 busy。"""
    from cortex_agent import approval_flow, approvals

    writes: list = []
    _allow_write(monkeypatch, writes)

    real_claim = approvals.claim_execution
    barrier = threading.Barrier(2, timeout=10)

    def _claim_after_barrier(approval_id):
        barrier.wait()                 # 保证两个线程都走到认领这一步再抢
        return real_claim(approval_id)

    monkeypatch.setattr(approvals, "claim_execution", _claim_after_barrier)

    results: list = []

    def _run():
        results.append(approval_flow.execute_approved(approved.id))

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(writes) == 1, f"真实写入应恰好 1 次，实际 {len(writes)} 次：{results}"
    assert len([r for r in results if r.get("ok")]) == 1, results
    assert len([r for r in results if r.get("reason") == "busy"]) == 1, results
    assert approvals.get(approved.id).state == approvals.EXECUTED


# ── mark_executed 失败绝不报成功 ───────────────────────────────────────────
def test_mark_executed_failure_never_reports_success(approved, monkeypatch):
    from cortex_agent import approval_flow, approvals

    writes: list = []
    _allow_write(monkeypatch, writes)
    monkeypatch.setattr(approvals, "mark_executed", lambda *a, **k: False)

    r = approval_flow.execute_approved(approved.id)

    assert r["ok"] is False, "状态落库失败却报成功，会让人以为审批已闭环"
    assert r["reason"] == "unsettled"
    assert r["state"] == approvals.EXECUTING
    assert r["audit_id"] == "aud1"
    assert len(writes) == 1
    # 停在待查状态：再点一次也不会重放
    again = approval_flow.execute_approved(approved.id)
    assert again["ok"] is False and again["reason"] == "busy"
    assert len(writes) == 1


# ── 正常单次执行仍然成功 ────────────────────────────────────────────────────
def test_single_execution_succeeds(approved, monkeypatch):
    from cortex_agent import approval_flow, approvals

    writes: list = []
    _allow_write(monkeypatch, writes)

    r = approval_flow.execute_approved(approved.id)

    assert r["ok"] and r["state"] == approvals.EXECUTED
    assert r["audit_id"] == "aud1"
    assert approvals.get(approved.id).state == approvals.EXECUTED
    assert len(writes) == 1


# ── 认领后中断：不自动重放 ──────────────────────────────────────────────────
def test_interrupted_executing_is_not_replayed(approved, monkeypatch):
    """模拟认领后进程崩溃：停在 executing，后续调用绝不再次真实写入。"""
    from cortex_agent import approval_flow, approvals

    writes: list = []
    _allow_write(monkeypatch, writes)
    assert approvals.claim_execution(approved.id) is True

    r = approval_flow.execute_approved(approved.id)

    assert r["ok"] is False and r["reason"] == "busy"
    assert writes == []
    assert approvals.get(approved.id).state == approvals.EXECUTING


# ── 失败路径：认领后写入失败仍能落到 failed ────────────────────────────────
def test_write_failure_after_claim_marks_failed(approved, monkeypatch):
    from cortex_agent import approval_flow, approvals, lingxing_write

    monkeypatch.setattr(lingxing_write, "operate_active", lambda: True)
    monkeypatch.setattr(lingxing_write, "execute",
                        lambda *a, **k: {"ok": False, "detail": "写入失败已熔断"})

    r = approval_flow.execute_approved(approved.id)

    assert r["ok"] is False and r["reason"] == "write_failed"
    assert approvals.get(approved.id).state == approvals.FAILED


def test_claim_db_error_returns_envelope_and_never_writes(approved, monkeypatch):
    """认领 CAS 抛数据库异常：返回结构化错误，不写、不改状态。"""
    from cortex_agent import approval_flow, approvals

    writes: list = []
    _allow_write(monkeypatch, writes)

    def _boom(approval_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(approvals, "claim_execution", _boom)
    r = approval_flow.execute_approved(approved.id)

    assert r["ok"] is False and r["reason"] == "claim_failed"
    assert "database is locked" in r["detail"]
    assert writes == []
    assert approvals.get(approved.id).state == approvals.APPROVED


def test_mark_executed_db_error_returns_unsettled(approved, monkeypatch):
    """写入成功后状态落库抛异常：同样返回 unsettled，停在 executing，不谎报成功。"""
    from cortex_agent import approval_flow, approvals

    writes: list = []
    _allow_write(monkeypatch, writes)

    def _boom(*a, **k):
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(approvals, "mark_executed", _boom)
    r = approval_flow.execute_approved(approved.id)

    assert r["ok"] is False and r["reason"] == "unsettled"
    assert r["state"] == approvals.EXECUTING and r["audit_id"] == "aud1"
    assert "disk I/O error" in r["detail"]
    assert len(writes) == 1
    assert approvals.get(approved.id).state == approvals.EXECUTING


def test_write_unsettled_result_leaves_executing_not_failed(approved, monkeypatch):
    """领星写入已发出但审计失败（unsettled）：不得标 failed 诱导重试。"""
    from cortex_agent import approval_flow, approvals, lingxing_write

    monkeypatch.setattr(lingxing_write, "operate_active", lambda: True)
    monkeypatch.setattr(
        lingxing_write, "execute",
        lambda *a, **k: {"ok": False, "reason": "unsettled",
                         "detail": "写入已发出但审计落账失败"})
    r = approval_flow.execute_approved(approved.id)

    assert r["ok"] is False and r["reason"] == "unsettled"
    assert r["state"] == approvals.EXECUTING
    assert approvals.get(approved.id).state == approvals.EXECUTING
    # 再点一次不会重放
    again = approval_flow.execute_approved(approved.id)
    assert again["ok"] is False and again["reason"] == "busy"


# ── 数据兼容：老 approved 记录仍可执行一次 ─────────────────────────────────
def test_legacy_approved_record_still_executes_once(cortex_home, monkeypatch):
    """老版本留下的 approved 记录（从未经过认领态）必须仍可读并执行一次。"""
    from cortex_agent import approval_flow, approvals

    monkeypatch.setattr(approval_flow, "_update_card", lambda a, c: True)
    a = approvals.create(_finding())
    approvals._force_state(a.id, approvals.APPROVED)

    writes: list = []
    _allow_write(monkeypatch, writes)
    r = approval_flow.execute_approved(a.id)

    assert r["ok"] and approvals.get(a.id).state == approvals.EXECUTED
    assert len(writes) == 1
