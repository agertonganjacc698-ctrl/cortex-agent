"""员工版运行时校验脚本集成测试（真实 Git、真实子进程，无 mock）。"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/verify_employee_runtime.py"

def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(HOME=str(tmp_path / "home"), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, PYTHONIOENCODING="utf-8", **extra)
    return env

def _git(cwd, tmp_path, *args):
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@e.invalid", "-c", "core.autocrlf=false", *args]
    return subprocess.run(cmd, cwd=cwd, env=_env(tmp_path), check=True,
                          capture_output=True, text=True).stdout.strip()

def _commit(repo, tmp_path, message, parent=None):
    _git(repo, tmp_path, "add", "-A")
    tree = _git(repo, tmp_path, "write-tree")
    args = ("commit-tree", tree, "-m", message) + (("-p", parent) if parent else ())
    return _git(repo, tmp_path, *args)

ASSETS = ("config/a.json", "data/b.txt", "knowledge_base/c.md", "skills_builtin/d.onnx")
FILES = {
    "cortex_agent/__init__.py": '__version__ = "0.1"\nraise RuntimeError("x")\n',
    "cortex_agent/core.py": "VALUE = 1\n",
    **{f"cortex_agent/{d}/skip.py": "VALUE = 2\n" for d in ("evals", "tests")},
    **{f"cortex_agent/{p}": '{"ok":true}\n' for p in ASSETS},
}

@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, root / "scripts" / SCRIPT.name)
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(text.encode("utf-8"))
    _git(root, tmp_path, "init", "-q", "--object-format=sha1")
    return root, _commit(root, tmp_path, "base")

def _run(tmp_path, repo, sha, package=None, *, pythonpath=None):
    env = _env(tmp_path, PYTHONPATH=str(pythonpath or repo))
    cmd = [sys.executable, "-B", "scripts/verify_employee_runtime.py", "--commit", sha]
    if package is not None:
        cmd += ["--package", str(package)]
    return subprocess.run(cmd, cwd=repo, env=env, capture_output=True,
                          text=True, encoding="utf-8")

def _ok(result):
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert re.fullmatch(r"[0-9a-f]{64}", data["sha256"])
    return data

def test_both_modes_and_path_independent_digest(tmp_path, repo):
    root, commit = repo
    explicit = _ok(_run(tmp_path, root, commit, root / "cortex_agent"))
    interp = _ok(_run(tmp_path, root, commit))
    assert (explicit["mode"], interp["mode"]) == ("explicit", "interpreter")
    for data in (explicit, interp):
        assert data["commit"] == commit
        assert (data["python_files"], data["assets"]) == (2, 4)
    assert explicit["sha256"] == interp["sha256"]
    copied = shutil.copytree(root / "cortex_agent", tmp_path / "other" / "cortex_agent")
    assert _ok(_run(tmp_path, root, commit, copied))["sha256"] == explicit["sha256"]

def test_commit_binding_and_new_content(tmp_path, repo):
    root, base = repo
    digest = _ok(_run(tmp_path, root, base))["sha256"]
    (root / "cortex_agent" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert _run(tmp_path, root, base).returncode != 0
    newer = _commit(root, tmp_path, "change", parent=base)
    changed = _ok(_run(tmp_path, root, newer))
    assert changed["commit"] == newer and changed["sha256"] != digest

@pytest.mark.parametrize("rel,content", [
    ("data/b.txt", None), ("config/a.json", '{"ok":false}\n'),
    ("knowledge_base/new.md", "# new\n"), ("core.py", None),
    ("core.py", "VALUE = 9\n"), ("new.py", "VALUE = 4\n"),
])
def test_missing_tampered_extra_assets_and_modules(tmp_path, repo, rel, content):
    root, commit = repo
    pkg = tmp_path / "case" / "cortex_agent"
    shutil.copytree(root / "cortex_agent", pkg)
    target = pkg / rel
    if content is None:
        target.unlink()
    else:
        target.write_text(content, encoding="utf-8")
    assert _run(tmp_path, root, commit, pkg).returncode != 0, rel

def test_symlink_same_bytes_rejected(tmp_path, repo):
    root, commit = repo
    pkg = tmp_path / "symlink" / "cortex_agent"
    shutil.copytree(root / "cortex_agent", pkg)
    link = pkg / "config" / "a.json"
    link.unlink()
    try:
        link.symlink_to("../data/b.txt")
    except OSError as exc:
        if sys.platform != "win32" or getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip(f"Windows symlink privilege missing (winerror 1314): {exc}")
    assert link.read_bytes() == b'{"ok":true}\n'
    assert _run(tmp_path, root, commit, pkg).returncode != 0

def test_non_commit_and_short_sha_rejected(tmp_path, repo):
    root, commit = repo
    for spec in (f"{commit}^{{tree}}", f"{commit}:cortex_agent/core.py"):
        bad = _git(root, tmp_path, "rev-parse", spec)
        assert _run(tmp_path, root, bad).returncode != 0, bad
    assert _run(tmp_path, root, commit[:12]).returncode != 0

def test_interpreter_wrong_package_fails_and_explicit_passes(tmp_path, repo):
    root, commit = repo
    wrong = tmp_path / "wrong"
    shutil.copytree(root / "cortex_agent", wrong / "cortex_agent")
    (wrong / "cortex_agent" / "core.py").write_text("VALUE = 99\n", encoding="utf-8")
    assert _run(tmp_path, root, commit, pythonpath=wrong).returncode != 0
    explicit = root / "cortex_agent"
    data = _ok(_run(tmp_path, root, commit, explicit, pythonpath=wrong))
    assert (data["mode"], data["commit"]) == ("explicit", commit)