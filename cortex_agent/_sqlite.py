"""SQLite 连接在初始化成功后才交给调用方关闭。"""
from __future__ import annotations

import sqlite3
from typing import Any, Callable


def connect_initialized(database: str, init: Callable[[sqlite3.Connection], None],
                        **options: Any) -> sqlite3.Connection:
    conn = sqlite3.connect(database, **options)
    try:
        init(conn)
    except BaseException:
        conn.close()
        raise
    return conn
