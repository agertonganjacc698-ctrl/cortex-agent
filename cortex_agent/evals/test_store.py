"""Card 02：core/store.py 的 TDD 回归测试。

覆盖三件事：
- 建库：4 张表齐全，loop_ledger / rejection_guard 严格照搬 06 的 DDL；
- CAS：审批与账本的状态更新是原子的，重复更新返回 0（防飞书重复点击）；
- 冷却期：rejection_guard 命中未过期记录才拦截，过期或不同 campaign 一律放行。
"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from cortex_agent.core.store import Store

DAY = 86400


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "cortex.db")
    yield s
    s.close()


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    return {r["name"] for r in rows}


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]


def test_init_creates_four_tables_with_row_factory(store):
    assert store.conn.row_factory is sqlite3.Row
    assert _table_names(store.conn) == {"traces", "approvals", "loop_ledger", "rejection_guard"}


def test_loop_ledger_ddl_matches_doc_06_plus_idempotency_key(store):
    cols = _columns(store.conn, "loop_ledger")
    required = {
        "id", "action_id", "sid", "asin", "campaign_id", "mode", "action_type", "target",
        "currency", "before_snapshot", "expected_outcome", "executed_at", "check_due_at",
        "status", "actual_result", "net_saved_amount", "missed_orders", "eval_exported",
    }
    assert required <= set(cols)
    assert "idempotency_key" in cols
    # action_id 与 idempotency_key 都必须是 UNIQUE（幂等防重）
    uniques = [r["name"] for r in store.conn.execute("PRAGMA index_list(loop_ledger)") if r["unique"]]
    assert len(uniques) >= 2


def test_rejection_guard_ddl_matches_doc_06(store):
    assert _columns(store.conn, "rejection_guard") == [
        "id", "sid", "campaign_id", "target", "action_type", "source", "reason",
        "cooldown_until", "created_at",
    ]


def test_write_trace_persists_json_payload(store):
    trace_id = store.write_trace(
        "ses_1", "tool_call", {"tool": "rules_ads", "args": {"asin": "B0TEST"}},
        tool_name="rules_ads",
    )
    rows = store.list_traces("ses_1")
    assert len(rows) == 1
    row = rows[0]
    assert isinstance(row, sqlite3.Row)
    assert row["id"] == trace_id
    assert row["tool_name"] == "rules_ads"
    assert json.loads(row["payload"]) == {"tool": "rules_ads", "args": {"asin": "B0TEST"}}
    assert store.list_traces("ses_other") == []


def test_approval_cas_first_update_wins_and_duplicate_returns_zero(store):
    assert store.create_approval("APR-1", {"proposal_id": "P1"}, idempotency_key="key-1")
    # 同一 id / 同一幂等键再次入单必须被忽略，不能覆盖原记录
    assert not store.create_approval("APR-1", {"proposal_id": "P1-again"})
    assert not store.create_approval("APR-2", {"proposal_id": "P2"}, idempotency_key="key-1")

    assert store.cas_update_approval("APR-1", "PENDING", "APPROVED", detail="first click") == 1
    # 第二次点击：状态已不是 PENDING，CAS 返回 0，绝不能执行第二次
    assert store.cas_update_approval("APR-1", "PENDING", "APPROVED") == 0

    row = store.get_approval("APR-1")
    assert row["status"] == "APPROVED"
    assert row["detail"] == "first click"
    assert json.loads(row["proposal"]) == {"proposal_id": "P1"}


def test_ledger_insert_cas_and_idempotency_unique(store):
    now = int(time.time())
    common = {
        "sid": "shop_us_01",
        "asin": "B0TEST",
        "campaign_id": "CAMP-1",
        "mode": "shadow",
        "action_type": "negative_exact",
        "target": "portable air conditioner",
        "before_snapshot": {"bid": 1.2},
        "expected_outcome": {"target_acos": 0.3},
        "executed_at": now,
        "check_due_at": now + 7 * DAY,
        "idempotency_key": "hash-1",
    }
    ledger_id = store.add_ledger_entry(action_id="ACT-1", **common)
    assert ledger_id == 1
    with pytest.raises(sqlite3.IntegrityError):
        store.add_ledger_entry(action_id="ACT-2", **common)  # 同一个幂等键不能写两次

    assert store.cas_update_ledger(
        ledger_id, "PENDING_CHECK", "WIN", net_saved_amount=3.5,
        actual_result={"orders": 0, "spend": 3.5},
    ) == 1
    assert store.cas_update_ledger(ledger_id, "PENDING_CHECK", "LOSS") == 0

    row = store.get_ledger("ACT-1")
    assert row["status"] == "WIN"
    assert row["net_saved_amount"] == 3.5
    assert json.loads(row["actual_result"]) == {"orders": 0, "spend": 3.5}


def test_rejection_guard_cooldown_hit_and_expiry(store):
    now = int(time.time())
    store.add_rejection(
        "shop_us_01", "CAMP-1", "bad term", "negative_exact",
        "human_reject", "人工否决", cooldown_until=now + 30 * DAY, created_at=now,
    )
    assert store.is_rejected_in_cooldown("shop_us_01", "CAMP-1", "bad term", "negative_exact", now=now)
    # 30 天后冷却结束，必须放行
    assert not store.is_rejected_in_cooldown(
        "shop_us_01", "CAMP-1", "bad term", "negative_exact", now=now + 30 * DAY + 1
    )
    # 不同 campaign / 不同动作不得误伤
    assert not store.is_rejected_in_cooldown("shop_us_01", "CAMP-2", "bad term", "negative_exact", now=now)
    assert not store.is_rejected_in_cooldown("shop_us_01", "CAMP-1", "bad term", "reduce_bid", now=now)

    # 已过期的旧记录同样不拦
    store.add_rejection(
        "shop_us_01", "CAMP-1", "old term", "negative_exact",
        "outer_loop_loss", "外环翻车", cooldown_until=now - 1, created_at=now - 30 * DAY,
    )
    assert not store.is_rejected_in_cooldown("shop_us_01", "CAMP-1", "old term", "negative_exact", now=now)
