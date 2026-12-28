"""检查仓库根目录的默认收集，显式指定路径时允许单独复测。"""
from __future__ import annotations

import pytest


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
