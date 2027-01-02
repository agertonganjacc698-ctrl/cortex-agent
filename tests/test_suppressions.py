"""用本地合成 Git 仓验证历史豁免、增量和时效，完全离线。"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_suppressions.py"
# 来自 88d5605、eaeaee8 的真实行。
OLD = '        client.chat([], tier="turbo")  # type: ignore[arg-type]\n'
OTHER = '        ToolSpec("x", "danger")  # type: ignore[arg-type]\n'


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def commit(root):
    git(root, "add", ".")
    git(root, "-c", "user.email=local@example.invalid", "-c", "user.name=fixture", "commit", "-m", "fixture")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "example.py").write_text("def test():\n" + OLD, encoding="utf-8")
    commit(tmp_path)
    return tmp_path


def check(repo, *args, expected=0, ci_base=None):
    env = dict(os.environ, PYTHONUTF8="1")
    env.pop("CORTEX_SUPPRESSION_BASE", None)
    if ci_base is not None:
        env["CORTEX_SUPPRESSION_BASE"] = ci_base
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=repo, env=env, capture_output=True,
        text=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == expected, proc.stdout + proc.stderr
    return proc.stdout + proc.stderr


def test_legacy_can_only_shrink(repo):
    source = repo / "example.py"
    source.write_text("def test():\n\n" + OLD, encoding="utf-8")
    check(repo)
    source.write_text("def test():\n" + OLD * 2, encoding="utf-8")
    assert "example.py:3" in check(repo, expected=1)
    source.write_text("def test():\n" + OLD.replace("[arg-type]", ""), encoding="utf-8")
    check(repo, expected=1)
    source.write_text("def test():\n    return 0\n", encoding="utf-8")
    check(repo)
    commit(repo)
    source.write_text("def test():\n" + OLD, encoding="utf-8")
    check(repo, expected=1)
    check(repo, "--base", "HEAD^")


@pytest.mark.parametrize("line", [
    OLD, OTHER, "import x  # noqa: F401", "import x  # NOQA", "# ruff: noqa", "# flake8: noqa",
    "if True: pass  # pragma: no cover",
])
def test_new_or_copied_suppression(repo, line):
    (repo / "new file.py").write_text(line.lstrip(), encoding="utf-8")
    error = check(repo, expected=1)
    assert "new file.py:1" in error and "approved-by" in error


def test_ignore_strings_and_git_ignored_files(repo):
    (repo / "good.py").write_text(f"s = {OLD!r}\n", encoding="utf-8")
    (repo / "ignored.py").write_text(OTHER, encoding="utf-8")
    if os.name != "nt":
        (repo / "link.py").symlink_to("ignored.py")
    check(repo)
    check(repo, "--base", "does-not-exist", expected=2)


def test_waiver_requires_reason_date_and_person_on_the_same_line(repo):
    source = repo / "new.pyi"
    future = (date.today() + timedelta(days=60)).isoformat()
    approved = f"import dep  # noqa: F401  # reason=兼容旧扩展 | expires={future} | approved-by=李明\n"
    source.write_text(approved, encoding="utf-8")
    check(repo)
    for bad in (
        approved.replace("兼容旧扩展", ""), approved.replace("李明", "bot"),
        approved.replace(future, "2030-02-30"), approved.replace("  # reason", "\n# reason"),
        approved.replace("import dep  # noqa: F401", "# ruff: noqa"),
    ):
        source.write_text(bad, encoding="utf-8")
        check(repo, expected=1)
    source.write_text(approved.replace(future, "2000-01-01"), encoding="utf-8")
    commit(repo)
    assert "过期" in check(repo, expected=1)


def test_comment_documentation_is_not_an_exemption(repo):
    p = repo / "usage.py"
    p.write_text("# 说明中列举 # type: ignore[arg-type]\n# noqa is explained below\n", encoding="utf-8")
    check(repo)
    p.write_text("import foo  # legacy  # noqa: F401\n", encoding="utf-8")
    check(repo, expected=1)


def test_ci_after_squash_uses_the_supplied_commit(repo):
    (repo / "scripts").mkdir()
    (repo / "scripts/check_suppressions.py").write_bytes(SCRIPT.read_bytes())
    commit(repo)
    check(repo, ci_base="HEAD")
    (repo / "new.py").write_text(OTHER.lstrip(), encoding="utf-8")
    check(repo, ci_base="HEAD", expected=1)
    check(repo, ci_base="unknown", expected=2)
    check(repo, ci_base="HEAD^", expected=2)


@pytest.mark.parametrize("directive", [
    "# explanation # ruff: noqa: F401", "# explanation # flake8: noqa",
    "# ruff: disable[F401]", "# ruff: file-ignore[F401]", "# ruff: ignore[F401]",
    "import sys  # ruff: disable[F401]", "import sys  # ruff: file-ignore[F401]",
])
def test_nonlocal_or_standalone_waiver_cannot_be_approved(repo, directive):
    future = (date.today() + timedelta(days=60)).isoformat()
    line = f"{directive}  # reason=兼容旧扩展 | expires={future} | approved-by=李明"
    (repo / "scope.py").write_text(line + "\nimport sys\n", encoding="utf-8")
    assert "scope.py:1" in check(repo, expected=1)


@pytest.mark.parametrize("line", [
    "import sys  # ruff: ignore[F401]",
    "import sys  # legacy # ruff: ignore [F401]",
    "while True: break  # pragma: no branch",
])
def test_inline_waiver_across_cr_lines(repo, line):
    source = repo / "inline.py"
    data = f"value = {line!r}\r{line}".encode()
    source.write_bytes(data + b"\r")
    assert "inline.py:2" in check(repo, expected=1)
    future = (date.today() + timedelta(days=60)).isoformat()
    source.write_bytes(data + f"  # reason=兼容旧扩展 | expires={future} | approved-by=李明\r".encode())
    check(repo)
