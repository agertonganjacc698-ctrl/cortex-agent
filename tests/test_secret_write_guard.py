"""凭据文件的写侧护栏：写路径与读一样被 policy 拒绝，diff 预览绝不读原文。

背景：`check_path(secret, "read")` 早就拒绝，但同一路径 `"write"` 曾返回 True；
`t_write_file` 为画 diff 会 `read_text` 旧内容，密钥原文就跟着预览进了对话。
"""
from __future__ import annotations

import pytest


def test_check_path_rejects_secret_on_write(cortex_home, tmp_path):
    from cortex_agent import policy

    # 临时 CORTEX_HOME 下的凭据：写和读一样拒绝
    assert policy.check_path(cortex_home / ".env", "write")[0] is False
    assert policy.check_path(cortex_home / ".env", "read")[0] is False
    assert policy.check_path("~/.cortex/.env", "write")[0] is False

    # 普通路径在默认配置（写根为空）下行为不变
    normal = tmp_path / "notes.txt"
    assert policy.check_path(normal, "write") == (True, "")
    assert policy.check_path(normal, "read") == (True, "")


def test_write_file_preview_never_reads_secret(cortex_home, tmp_path):
    from cortex_agent import tools_general as tg
    from cortex_agent.agent_tools import ToolContext

    secret = cortex_home / ".env"
    original = "AMAZON_CLIENT_SECRET=sk-fake-do-not-leak\n"
    secret.write_text(original, encoding="utf-8")

    ctx = ToolContext(workspace=str(tmp_path))
    ctx.perm.accept_edits = True
    out = tg.t_write_file({"path": str(secret), "content": "ROTATED=1\n"}, ctx)

    assert "policy 拒绝" in out
    assert "sk-fake-do-not-leak" not in out       # 预览里不得出现密钥原文
    assert secret.read_text(encoding="utf-8") == original   # 也没被改写

    # 同一上下文里普通文件照常可写
    normal = tmp_path / "out.txt"
    assert "已写入" in tg.t_write_file({"path": str(normal), "content": "data"}, ctx)
    assert normal.read_text(encoding="utf-8") == "data"


def test_edit_file_rejects_secret_before_reading(cortex_home, tmp_path):
    from cortex_agent import tools_general as tg
    from cortex_agent.agent_tools import ToolContext

    secret = cortex_home / "auth.json"
    original = '{"token": "tok-fake-123456"}\n'
    secret.write_text(original, encoding="utf-8")

    ctx = ToolContext(workspace=str(tmp_path))
    ctx.perm.accept_edits = True
    out = tg.t_edit_file({"path": str(secret), "old": "tok-fake-123456", "new": "x"}, ctx)

    assert "policy 拒绝" in out
    assert "tok-fake-123456" not in out
    assert secret.read_text(encoding="utf-8") == original


def test_symlink_pointing_to_secret_is_rejected(cortex_home, tmp_path):
    """工作区里的符号链接指向凭据文件：解析后的真实路径同样被拒，不读不写。"""
    from cortex_agent import policy
    from cortex_agent.agent_tools import ToolContext
    from cortex_agent import tools_general as tg

    secret = cortex_home / ".env"
    original = "AMAZON_CLIENT_SECRET=sk-fake-symlink\n"
    secret.write_text(original, encoding="utf-8")
    link = tmp_path / "innocent.txt"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建符号链接")

    assert policy.check_path(link, "read")[0] is False
    assert policy.check_path(link, "write")[0] is False

    ctx = ToolContext(workspace=str(tmp_path))
    ctx.perm.accept_edits = True
    out = tg.t_write_file({"path": str(link), "content": "ROTATED=1\n"}, ctx)
    assert "policy 拒绝" in out
    assert "sk-fake-symlink" not in out
    assert secret.read_text(encoding="utf-8") == original
