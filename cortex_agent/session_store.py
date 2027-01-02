"""会话级 JSON 台账的共享落盘 helper（goal_store / plan_store 共用）。

两个台账各自决定目录、文件名与投影逻辑；这里只收敛真正逐字相同的部分：
session_id 文件名清洗、原子写 JSON、损坏文件降级、脱敏截断与删除。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from . import security


def now() -> float:
    return time.time()


def safe_key(session_id: str) -> str:
    """session_id → 文件名。会话 id 来自上游（serve/飞书/CLI），不能直接当路径用。"""
    key = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(session_id or ""))
    return key[:120]


def session_path(base_dir: Path, session_id: str) -> Path | None:
    key = safe_key(session_id)
    return (base_dir / f"{key}.json") if key else None


def load_json(path: Path | None) -> dict[str, Any] | None:
    """读台账。不存在/损坏一律当作没有 —— 绝不让一个坏文件把对话卡死。"""
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def atomic_save(path: Path, data: dict[str, Any], *, prefix: str) -> bool:
    """同目录临时文件 + rename 原子落盘；写失败只吞掉不抛，返回是否写成功。"""
    fd = -1
    tmp = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=prefix, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False
    return True


def delete_file(path: Path | None) -> bool:
    if path is None or not path.is_file():
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


def clip(text: Any, limit: int) -> str:
    clean = " ".join(security.redact_text(str(text or "")).split())
    return clean[:limit]
