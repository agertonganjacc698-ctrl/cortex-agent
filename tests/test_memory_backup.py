"""_backup_db_once：备份必须是包含 WAL 已提交数据的页一致快照。

库已切 WAL。`shutil.copy2` 只拷 memory.db 主文件，会漏掉还躺在 -wal 里的最新提交，
备份库里甚至缺表。这里用一个保持打开的连接制造"数据只在 WAL 里"的真实状态，
证明备份走的是 SQLite 在线备份而不是文件复制。
"""
from __future__ import annotations

import shutil
import sqlite3
import time
from pathlib import Path

import pytest


def _memory():
    from cortex_agent import memory
    return memory


def test_backup_contains_uncheckpointed_wal_rows(cortex_home):
    """写入后不 checkpoint 直接备份：备份库里的行数/内容与源库一致。"""
    memory = _memory()
    # 保持连接打开：SQLite 只在最后一个连接关闭时才 checkpoint，此刻数据只在 -wal 里。
    conn = memory._conn()
    try:
        ts = time.time()
        memory._index(conn, "[对话:user] 只在 WAL 里的最新一行", "B0WALTEST", ts)
        conn.execute(
            "INSERT INTO decisions (asin, term, kind, decision, ts, note) VALUES (?,?,?,?,?,?)",
            ("B0WALTEST", "wal term", "negative", "reject", ts, "n"))
        conn.commit()

        wal = memory.DB_PATH.with_name(memory.DB_PATH.name + "-wal")
        if not (wal.exists() and wal.stat().st_size > 0):
            pytest.skip("当前 SQLite 环境没有产生未 checkpoint 的 WAL，前提不成立")

        # 反证：只拷主文件的老做法确实看不到最新一行（甚至在全新库上连表都没有）。
        naive = Path(cortex_home) / "naive_main_only.db"
        shutil.copy2(memory.DB_PATH, naive)
        nconn = sqlite3.connect(str(naive))
        try:
            try:
                naive_texts = [r[0] for r in nconn.execute("SELECT text FROM search_fts")]
            except sqlite3.OperationalError:
                naive_texts = []
        finally:
            nconn.close()
        assert not any("只在 WAL 里的最新一行" in t for t in naive_texts)

        bak = memory._backup_db_once()
        assert bak == str(memory.DB_PATH.with_name(memory.DB_PATH.name + ".bak"))
        assert Path(bak).exists()

        bconn = sqlite3.connect(bak)
        try:
            assert bconn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            texts = [r[0] for r in bconn.execute("SELECT text FROM search_fts")]
            assert any("只在 WAL 里的最新一行" in t for t in texts)
            assert bconn.execute(
                "SELECT decision FROM decisions WHERE term='wal term'").fetchone() == ("reject",)
            src_n = conn.execute("SELECT COUNT(*) FROM search_fts").fetchone()[0]
            assert bconn.execute("SELECT COUNT(*) FROM search_fts").fetchone()[0] == src_n
        finally:
            bconn.close()
    finally:
        conn.close()


def test_backup_is_made_only_once(cortex_home):
    """存在即跳过：第二次调用不覆盖第一份备份。"""
    memory = _memory()
    conn = memory._conn()
    try:
        memory._index(conn, "[会话摘要] 第一份内容", "", time.time())
        conn.commit()
    finally:
        conn.close()   # 最后一个连接关闭 → checkpoint，主文件是最新的

    first = memory._backup_db_once()
    assert first and Path(first).exists()
    before = Path(first).read_bytes()

    conn = memory._conn()
    try:
        memory._index(conn, "[会话摘要] 备份之后的新内容", "", time.time())
        conn.commit()
    finally:
        conn.close()

    second = memory._backup_db_once()
    assert second == first
    assert Path(second).read_bytes() == before


def test_backup_without_source_db_returns_empty(cortex_home):
    memory = _memory()
    assert not memory.DB_PATH.exists()
    assert memory._backup_db_once() == ""


def test_failed_publish_leaves_no_partial_bak(cortex_home, monkeypatch):
    """备份发布失败不能留下被当成成品的 .bak，也不能残留临时文件。"""
    memory = _memory()
    conn = memory._conn()
    try:
        memory._index(conn, "[会话摘要] 待备份", "", time.time())
        conn.commit()
    finally:
        conn.close()

    def _boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(memory.os, "replace", _boom)
    assert memory._backup_db_once() == ""
    assert not memory.DB_PATH.with_name(memory.DB_PATH.name + ".bak").exists()
    assert not memory.DB_PATH.with_name(memory.DB_PATH.name + ".bak.tmp").exists()


def test_prune_aborts_when_backup_fails(cortex_home, monkeypatch):
    """备份失败时绝不继续执行不可逆删除。"""
    memory = _memory()
    conn = memory._conn()
    try:
        memory._index(conn, "[对话:user] 陈年旧事", "", time.time() - 400 * 86400)
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(memory, "_backup_db_once", lambda: "")
    res = memory.prune_episodes(days=180)
    assert res["ok"] is False and res["deleted"] == 0
    conn = memory._conn()
    try:
        rows = [r["text"] for r in conn.execute("SELECT text FROM search_fts").fetchall()]
    finally:
        conn.close()
    assert any("陈年旧事" in t for t in rows)
