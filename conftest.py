"""两套回归共享的会话隔离与默认收集检查。"""
from __future__ import annotations

import os
import tempfile

import pytest


def _test_home(register_cleanup):
    home = tempfile.TemporaryDirectory(prefix="cortex-")

    def cleanup():
        try:
            home.cleanup()
        except PermissionError:
            # Python 3.9 没有 ignore_cleanup_errors，Windows 上 SQLite 句柄可能尚未关闭。
            if os.name != "nt":
                raise

    register_cleanup(cleanup)
    return home.name


def pytest_configure(config: pytest.Config) -> None:
    # 导入测试模块前隔离。仅收集、筛空和失败退出都不会启动会话 fixture。
    home = _test_home(config.add_cleanup)
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setenv("CORTEX_HOME", home)


@pytest.fixture
def _case_home(request):
    return _test_home(request.addfinalizer)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # 在 -k / -m 筛选前检查真实收集结果，避免单套回归缺失时 CI 仍然通过。
    if config.args_source == pytest.Config.ArgsSource.ARGS or config.invocation_params.dir != config.rootpath:
        return
    # 这些选项会在收集阶段直接跳过文件，和 -k / -m 的事后筛选不同。
    if any(config.getoption(name, default=False) for name in ("lf", "ignore", "ignore_glob")):
        return
    for directory in ("tests", "cortex_agent/evals"):
        suite = config.rootpath / directory
        if not any(suite in item.path.parents for item in items):
            raise pytest.UsageError(
                f"默认收集缺少 {directory}/ 用例。请检查 pyproject.toml 的 testpaths 和该目录下的测试文件。"
            )
