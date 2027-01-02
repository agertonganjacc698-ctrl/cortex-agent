"""测试隔离：把 CORTEX_HOME 指向临时目录，绝不触碰真实 ~/.cortex。

写测试的约定（踩过的坑，勿再犯）：
- **跨平台路径**：断言路径时别硬编码正斜杠 `"a/b/c"`——Windows 上工具输出可能是反斜杠。
  工具的路径输出统一走 `Path.as_posix()`（正斜杠），断言也用同款或 `os.sep`-无关写法；
  CI 跑 ubuntu/macos/**windows** 三平台，本地只在一个平台过 ≠ 全绿。
  （历史：`t_grep` 曾用原生分隔符输出，Windows CI 上 `sub\\c.ts` 让断言 `sub/c.ts` 失败。）
- **隔离**：碰 ~/.cortex 的用例用下面的 `cortex_home` fixture；碰 git 的用例在临时目录里 init，
  绝不在真实仓库跑 git 写操作。
"""
from __future__ import annotations

import importlib
import os
import sys

import pytest

# 在模块级绑定了 config.CORTEX_DIR 的模块：换目录后必须重载，否则跨用例泄漏，
# 甚至写到真实 ~/.cortex（用 grep "= config.CORTEX_DIR /" 可复查）
_REBIND_MODULES = ("cortex_agent.memory", "cortex_agent.memory_core", "cortex_agent.memory_store",
                "cortex_agent.lingxing_openapi",
                "cortex_agent.lingxing_cache", "cortex_agent.pricing",
                "cortex_agent.sessions", "cortex_agent.audit", "cortex_agent.shadow",
                "cortex_agent.action_queue", "cortex_agent.doctor", "cortex_agent.profiles",
                "cortex_agent.snapshots", "cortex_agent.intraday", "cortex_agent.approvals",
                "cortex_agent.feishu_client", "cortex_agent.reliability",
                "cortex_agent.alert_state", "cortex_agent.amazon_auth",
                "cortex_agent.serve_workers", "cortex_agent.evidence_ledger",
                "cortex_agent.log", "cortex_agent.schedule", "cortex_agent.workspace",
                "cortex_agent.stores",
                "cortex_agent.self_manage", "cortex_agent.task_runner",
                "cortex_agent.code_agent", "cortex_agent.tools_general",
                "cortex_agent.traces", "cortex_agent.policy")


@pytest.fixture(autouse=True)
def _fixed_knowledge_clock(monkeypatch):
    """固定知识卡新鲜度时钟，避免内置卡随真实日期过期导致断言漂移。"""
    from datetime import datetime

    try:
        from cortex_agent import knowledge
    except ImportError:  # test_pytest_collection 会把本文件复制到不含产品包的合成项目
        return
    monkeypatch.setattr(knowledge, "_clock", lambda: datetime(2026, 9, 1).timestamp())


@pytest.fixture
def outside_git(tmp_path, monkeypatch):
    """空工作目录。上级 gitfile 指向不存在的仓库，阻止 Git 向上发现宿主仓库。"""
    for name in ("GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    # coder 会重建子进程环境，单设 GIT_CEILING_DIRECTORIES 不生效。
    (tmp_path / ".git").write_text("gitdir: missing.git\n", encoding="ascii")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert not (workspace / ".git").exists()
    return workspace


def _rebind_home(monkeypatch, path: str):
    """把 CORTEX_HOME 和所有按它定路径的模块指向 path，返回重载后的 config"""
    monkeypatch.setenv("CORTEX_HOME", path)
    from cortex_agent import config
    importlib.reload(config)
    for mod in _REBIND_MODULES:
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    return config


@pytest.fixture()
def cortex_home(monkeypatch, _case_home):
    """每个用例一个干净的临时 ~/.cortex。返回该目录 Path。"""
    session_home = os.environ["CORTEX_HOME"]
    try:
        config = _rebind_home(monkeypatch, _case_home)
        policy_file = config.CORTEX_DIR / "policy.json"
        if policy_file.exists():
            policy_file.unlink()
        yield config.CORTEX_DIR
    finally:
        # 先恢复模块快照，再由 _case_home 清理目录，避免后续用例重建已删目录。
        _rebind_home(monkeypatch, session_home)
