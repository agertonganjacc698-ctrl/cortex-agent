"""在异常仍持有调用栈时检查锁和句柄，避免垃圾回收掩盖泄漏。"""
import sqlite3
from contextlib import closing

import pytest

from cortex_agent import (
    approvals, evidence_ledger, intraday, knowledge, lingxing_cache, memory, memory_decay,
    memory_vectors, retrieval_index, shadow, snapshots, traces,
)
from cortex_agent.core.store import Store


def test_failed_batch_releases_writer_and_rolls_back(cortex_home):
    good = {"lever": "否词", "target_name": "one"}
    bad = {**good, "target_name": "two", "metrics": {"clicks": "bad"}}
    try:
        shadow.record("s", [good, bad])
    except ValueError:
        with closing(sqlite3.connect(cortex_home / "shadow.db", timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
    else:
        pytest.fail("坏数据应中止整批写入")
    assert shadow.list_recs("s") == []
    assert shadow.record("s", [good]) == 1
    assert shadow.record("s", [good]) == 0


@pytest.fixture
def connection(cortex_home, monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: db)
        yield db


@pytest.mark.parametrize("operation, denied", [
    (op, sqlite3.SQLITE_CREATE_TABLE) for op in (
        Store, approvals.summary, evidence_ledger.rows, intraday.clear, knowledge.rebuild_index,
        memory.stats, memory_decay.usage, memory_vectors.stats, retrieval_index.rebuild,
        shadow.list_recs, snapshots.clear, traces.recent,
    )
] + [
    (op, sqlite3.SQLITE_SELECT) for op in (
        evidence_ledger.rows, memory.recent_runs, shadow.list_recs, traces.recent,
    )
] + [
    (knowledge.rebuild_index, sqlite3.SQLITE_DELETE),
    (retrieval_index.rebuild, sqlite3.SQLITE_DELETE),
], ids=lambda item: getattr(item, "__module__", None))
def test_database_error_releases_connection(connection, operation, denied):
    connection.set_authorizer(lambda op, *_: sqlite3.SQLITE_DENY if op == denied else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError):
        operation()
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("PRAGMA database_list")


def test_cache_write_error_keeps_fallback_and_releases_connection(connection):
    connection.set_authorizer(
        lambda op, *_: sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_DELETE else sqlite3.SQLITE_OK
    )
    assert lingxing_cache.clear() == 0
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("PRAGMA database_list")
