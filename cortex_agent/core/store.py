"""SQLite 单库持久化：轨迹、审批、外环账本与负反馈冷却表。

DDL 依据 docs/refactor/06_DUAL_LOOPING_SYSTEM.md；只用标准库 sqlite3，
连接开启 row_factory = sqlite3.Row。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional, Union

PathLike = Union[str, Path]

DAY = 86400
DEFAULT_COOLDOWN_SECONDS = 30 * DAY
DEFAULT_CHECK_DELAY_SECONDS = 7 * DAY

_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL, kind TEXT NOT NULL, tool_name TEXT,
    payload TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traces_session ON traces(session_id, created_at);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'PENDING',
    idempotency_key TEXT UNIQUE, proposal TEXT NOT NULL, snapshot TEXT,
    audit_id TEXT, detail TEXT, expires_at INTEGER,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, expires_at);

-- 外环动作与延迟验收总账本：严格照搬 06 的 DDL，额外补 idempotency_key 幂等键
CREATE TABLE IF NOT EXISTS loop_ledger (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id           TEXT NOT NULL UNIQUE,       -- 关联审批单号/审计回滚 ID
    idempotency_key     TEXT UNIQUE,                 -- 幂等键：防重复写入
    sid                 TEXT NOT NULL,              -- 店铺 ID
    asin                TEXT NOT NULL,
    campaign_id         TEXT NOT NULL,              -- 严格隔离广告活动，杜绝串行
    mode                TEXT NOT NULL,              -- 'shadow' | 'live'
    action_type         TEXT NOT NULL,              -- 'negative_exact' | 'reduce_bid' | 'scale_up' | 'adjust_budget'
    target              TEXT NOT NULL,              -- 搜索词或投放对象
    currency            TEXT NOT NULL DEFAULT 'USD',
    before_snapshot     TEXT NOT NULL,              -- JSON: 动作前 7d/30d 指标与原竞价/预算
    expected_outcome    TEXT NOT NULL,              -- JSON: 预期目标（如 target_acos, max_order_drop_pct）
    executed_at         INTEGER NOT NULL,           -- Unix 时间戳
    check_due_at        INTEGER NOT NULL,           -- 到期验收时间戳（默认 executed_at + 7*86400）
    status              TEXT NOT NULL DEFAULT 'PENDING_CHECK',
                                                    -- 'PENDING_CHECK' | 'WIN' | 'LOSS' | 'NEUTRAL' | 'ROLLED_BACK'
    actual_result       TEXT,                       -- JSON: 到期拉回的真实 7d 指标
    net_saved_amount    REAL DEFAULT 0.0,           -- 影子/真实净省花费（按原币种）
    missed_orders       INTEGER DEFAULT 0,          -- 误否导致的错失出单数（强制记录，严禁隐藏）
    eval_exported       INTEGER DEFAULT 0           -- 0=未导出, 1=已自动回流进 evals/cases/
);
CREATE INDEX IF NOT EXISTS idx_ledger_due ON loop_ledger(status, check_due_at);
CREATE INDEX IF NOT EXISTS idx_ledger_key ON loop_ledger(sid, campaign_id, target, action_type);

-- 负反馈冷却拦截表（人工否决 + 外环 LOSS 自动写入）
CREATE TABLE IF NOT EXISTS rejection_guard (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    sid                 TEXT NOT NULL,
    campaign_id         TEXT NOT NULL,
    target              TEXT NOT NULL,
    action_type         TEXT NOT NULL,
    source              TEXT NOT NULL,              -- 'human_reject' | 'outer_loop_loss'
    reason              TEXT NOT NULL,
    cooldown_until      INTEGER NOT NULL,           -- 冷却截止时间戳（默认 30 天内禁止再提同类动作）
    created_at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reject_lookup ON rejection_guard(sid, campaign_id, target, action_type, cooldown_until);
"""

# CAS 更新允许的列白名单：列名会拼进 SQL，绝不能由调用方随意指定。
_APPROVAL_CAS_FIELDS = frozenset({"snapshot", "audit_id", "detail", "expires_at", "idempotency_key"})
_LEDGER_CAS_FIELDS = frozenset(
    {"actual_result", "net_saved_amount", "missed_orders", "eval_exported", "check_due_at"}
)
_JSON_FIELDS = frozenset({"snapshot", "actual_result"})


def _now() -> int:
    return int(time.time())


def _as_json(value: Any) -> Optional[str]:
    """dict/list 自动序列化；None 与已序列化的字符串原样返回。"""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


class Store:
    """单个 SQLite 文件的全部持久化入口。"""

    def __init__(self, db_path: PathLike = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            path = Path(self.db_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---- traces -----------------------------------------------------------
    def write_trace(self, session_id: str, kind: str, payload: Any,
                    tool_name: Optional[str] = None, created_at: Optional[int] = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO traces (session_id, kind, tool_name, payload, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (session_id, kind, tool_name, _as_json(payload),
             _now() if created_at is None else int(created_at)),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_traces(self, session_id: str) -> list:
        return self.conn.execute(
            "SELECT * FROM traces WHERE session_id = ? ORDER BY id", (session_id,)
        ).fetchall()

    # ---- rejection_guard --------------------------------------------------
    def add_rejection(self, sid: str, campaign_id: str, target: str, action_type: str,
                      source: str, reason: str, cooldown_until: Optional[int] = None,
                      created_at: Optional[int] = None) -> int:
        created = _now() if created_at is None else int(created_at)
        until = created + DEFAULT_COOLDOWN_SECONDS if cooldown_until is None else int(cooldown_until)
        cur = self.conn.execute(
            "INSERT INTO rejection_guard"
            " (sid, campaign_id, target, action_type, source, reason, cooldown_until, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, campaign_id, target, action_type, source, reason, until, created),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def is_rejected_in_cooldown(self, sid: str, campaign_id: str, target: str,
                                action_type: str, now: Optional[int] = None) -> bool:
        ts = _now() if now is None else int(now)
        row = self.conn.execute(
            "SELECT 1 FROM rejection_guard WHERE sid = ? AND campaign_id = ? AND target = ?"
            " AND action_type = ? AND cooldown_until > ? LIMIT 1",
            (sid, campaign_id, target, action_type, ts),
        ).fetchone()
        return row is not None

    # ---- approvals --------------------------------------------------------
    def create_approval(self, approval_id: str, proposal: Any, *, status: str = "PENDING",
                        idempotency_key: Optional[str] = None, snapshot: Any = None,
                        expires_at: Optional[int] = None,
                        created_at: Optional[int] = None) -> bool:
        """入单；id 或幂等键重复时返回 False（INSERT OR IGNORE，绝不覆盖原单）。"""
        ts = _now() if created_at is None else int(created_at)
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO approvals"
            " (id, status, idempotency_key, proposal, snapshot, expires_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (approval_id, status, idempotency_key, _as_json(proposal),
             _as_json(snapshot), expires_at, ts, ts),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def get_approval(self, approval_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()

    def cas_update_approval(self, approval_id: str, expected_status: str,
                            new_status: str, **fields: Any) -> int:
        """原子状态流转；返回受影响行数（0 = 状态已变，重复点击必须放弃）。"""
        return self._cas("approvals", approval_id, expected_status, new_status,
                         fields, _APPROVAL_CAS_FIELDS, touch_updated_at=True)

    # ---- loop_ledger ------------------------------------------------------
    def add_ledger_entry(self, *, action_id: str, sid: str, asin: str, campaign_id: str,
                         mode: str, action_type: str, target: str, before_snapshot: Any,
                         expected_outcome: Any, executed_at: Optional[int] = None,
                         check_due_at: Optional[int] = None, status: str = "PENDING_CHECK",
                         currency: str = "USD", idempotency_key: Optional[str] = None) -> int:
        executed = _now() if executed_at is None else int(executed_at)
        due = executed + DEFAULT_CHECK_DELAY_SECONDS if check_due_at is None else int(check_due_at)
        cur = self.conn.execute(
            "INSERT INTO loop_ledger"
            " (action_id, idempotency_key, sid, asin, campaign_id, mode, action_type, target,"
            " currency, before_snapshot, expected_outcome, executed_at, check_due_at, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (action_id, idempotency_key, sid, asin, campaign_id, mode, action_type, target,
             currency, _as_json(before_snapshot), _as_json(expected_outcome), executed, due, status),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_ledger(self, action_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM loop_ledger WHERE action_id = ?", (action_id,)
        ).fetchone()

    def cas_update_ledger(self, ledger_id: int, expected_status: str,
                          new_status: str, **fields: Any) -> int:
        """到期验收的原子状态更新；返回受影响行数。"""
        return self._cas("loop_ledger", ledger_id, expected_status, new_status,
                         fields, _LEDGER_CAS_FIELDS)

    # ---- shared CAS -------------------------------------------------------
    def _cas(self, table: str, row_id: Any, expected_status: str, new_status: str,
             fields: dict, allowed: frozenset, touch_updated_at: bool = False) -> int:
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许更新的字段: {sorted(unknown)}")
        sets = ["status = ?"]
        values: list = [new_status]
        if touch_updated_at:
            sets.append("updated_at = ?")
            values.append(_now())
        for column, value in fields.items():
            sets.append(f"{column} = ?")
            values.append(_as_json(value) if column in _JSON_FIELDS else value)
        values.extend([row_id, expected_status])
        cur = self.conn.execute(
            f"UPDATE {table} SET {', '.join(sets)} WHERE id = ? AND status = ?", values
        )
        self.conn.commit()
        return cur.rowcount
