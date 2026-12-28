"""用两个最小测试目录复演 CI 的真实 pytest 入口。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def project(tmp_path):
    root = Path(__file__).resolve().parents[1]
    for name in ("pyproject.toml", "conftest.py"):
        shutil.copyfile(root / name, tmp_path / name)
    for folder, name in (("tests", "legacy"), ("cortex_agent/evals", "layered")):
        suite = tmp_path / folder
        suite.mkdir(parents=True)
        marker = "import pytest\n@pytest.mark.slow\n" if name == "legacy" else ""
        (suite / f"test_{name}.py").write_text(f"{marker}def test_{name}(): assert True\n", encoding="utf-8")
    return tmp_path


def run_pytest(cwd, *args):
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONUTF8="1")
    env.pop("PYTEST_ADDOPTS", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *args], cwd=cwd, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", timeout=60,
    )


@pytest.mark.parametrize("folder", ["tests", "cortex_agent/evals"])
def test_default_requires_both_suites(project, folder):
    # 重放只收 tests 的旧配置，再交换两套目录。
    result = run_pytest(project, "-o", f"testpaths={folder}")
    missing = "tests/" if folder == "cortex_agent/evals" else "cortex_agent/evals/"
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert "pyproject.toml" in result.stdout and missing in result.stdout


def test_empty_suite_is_not_success(project):
    (project / "cortex_agent/evals/test_layered.py").write_text("", encoding="utf-8")
    result = run_pytest(project)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert "cortex_agent/evals/" in result.stdout


@pytest.mark.parametrize(("cwd", "args", "expected"), [
    (".", [], 2),
    (".", ["tests"], 1),
    (".", ["cortex_agent/evals/test_layered.py"], 1),
    ("tests", [], 1),
    (".", ["-k", "layered"], 1),
    (".", ["-m", "slow"], 1),
    (".", ["--ignore=tests/test_legacy.py"], 1),
    (".", ["--ignore-glob", "cortex_agent/evals/test_*.py"], 1),
])
def test_default_and_focused_runs(project, cwd, args, expected):
    result = run_pytest(project / cwd, *args)
    assert result.returncode == 0 and f"{expected} passed" in result.stdout, result.stdout


def test_rerun_last_failure_in_one_suite(project):
    test = project / "tests/test_legacy.py"
    test.write_text("def test_legacy(): assert False\n", encoding="utf-8")
    first = run_pytest(project)
    assert first.returncode == pytest.ExitCode.TESTS_FAILED, first.stdout
    test.write_text("def test_legacy(): assert True\n", encoding="utf-8")
    retry = run_pytest(project, "--lf")
    assert retry.returncode == 0 and "1 passed" in retry.stdout, retry.stdout
