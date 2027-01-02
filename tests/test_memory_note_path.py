"""note_path 的 ASIN 强校验：账户记忆只能落在 <cortex_home>/account/<合法 ASIN>.md。

回归背景：旧实现 `account / f"{asin}.md"` 不校验 asin，`asin="../USER"` 会解析成
`~/.cortex/USER.md` —— 既能覆写全局画像，也能从 account/ 之外读文件。
"""
from __future__ import annotations

import pytest


def _mem():
    from cortex_agent import memory
    return memory


@pytest.mark.parametrize("bad", [
    "../USER",        # 目录穿越（点是路径字符）
    "..",
    "a/b",            # 子目录
    "a\\b",           # Windows 分隔符
    "B0X.md",         # 带扩展名，会变成 B0X.md.md
    "B0 X",           # 空格
    "A" * 33,         # 超长
])
def test_note_path_rejects_illegal_asin(cortex_home, bad):
    memory = _mem()
    with pytest.raises(ValueError):
        memory.note_path(bad)
    # 拒绝必须发生在建目录/写文件之前
    assert not (cortex_home / "account").exists()


def test_remember_rejects_traversal_and_writes_nothing(cortex_home):
    memory = _mem()
    msg = memory.remember("x", asin="../USER")
    assert "未记" in msg
    assert not (cortex_home / "USER.md").exists()
    acc = cortex_home / "account"
    assert not acc.exists() or not list(acc.iterdir())


def test_read_note_cannot_escape_account_dir(cortex_home):
    memory = _mem()
    (cortex_home / "USER.md").write_text("SECRET-PROFILE", encoding="utf-8")
    assert memory.read_note("../USER") == ""
    assert "SECRET-PROFILE" not in memory.read_note("../USER")


def test_valid_asin_roundtrip(cortex_home):
    memory = _mem()
    assert memory.remember("旺季前放量核心词", asin="B09X7K2M1P") == "已记到 B09X7K2M1P.md"
    assert (cortex_home / "account" / "B09X7K2M1P.md").exists()
    assert "旺季前放量核心词" in memory.read_note("B09X7K2M1P")


def test_empty_asin_still_uses_memory_md(cortex_home):
    memory = _mem()
    assert memory.note_path("") == cortex_home / "MEMORY.md"
    memory.remember("全局要点")
    assert (cortex_home / "MEMORY.md").exists()
    assert "全局要点" in memory.read_note("")


@pytest.mark.parametrize("bad", [0, [], False, 3.14], ids=["zero", "list", "false", "float"])
def test_note_path_rejects_non_string_asin(cortex_home, bad):
    """非字符串 falsy 值（0/[]/False）不能被当成「空 asin」写进全局记忆。"""
    memory = _mem()
    with pytest.raises(ValueError):
        memory.note_path(bad)
    assert not (cortex_home / "account").exists()


def test_none_asin_is_still_global_memory(cortex_home):
    memory = _mem()
    assert memory.note_path(None) == cortex_home / "MEMORY.md"
