"""写后自验。先核根和完整变更，再静审；仅由本轮宿主请求执行。"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import code_review, sandbox, tools_general, transcript

_MAX_FOCUSED = 5


def _git(root: Path, *args: str) -> bytes:
    # 不继承调用端仓库、配置或可执行路径，不允许刷新索引或执行仓库钩子。
    env = {"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0",
           "GIT_DIR": str(root / ".git"), "GIT_WORK_TREE": str(root),
           "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": ""}
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
         "-c", "core.untrackedCache=false", *args], cwd=root, env=env,
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=10)
    if result.stderr:
        raise ValueError("git warning")
    return result.stdout


def _records(data: bytes) -> list[str]:
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise ValueError("incomplete manifest")
    return data[:-1].decode().split("\0")


def _walk_error(error: OSError):
    raise error


def _version(root: Path) -> str:
    snapshot, error = tools_general._host_tree_snapshot(str(root))
    if error or not snapshot:
        raise ValueError("unsafe or incomplete tree")
    return snapshot["version"]


def _safe_name(path: str) -> bool:
    return all(part not in ("", ".", "..", ".git") and not part.startswith("-")
               and re.fullmatch(r"[\w.-]+", part) for part in path.split("/"))


def _manifest(root: Path, written_paths: set[str]) -> dict[str, str]:
    git = root / ".git"
    if any((git / rel).exists() for rel in (
            "commondir", "objects/info/alternates", "objects/info/http-alternates",
            "config.worktree", "info/sparse-checkout")):
        raise ValueError("unsupported git metadata")
    keys = _records(_git(root, "config", "--file", str(git / "config"),
                         "--no-includes", "-z", "--name-only", "--list"))
    for key in keys:
        if key.lower().startswith(("include", "filter.", "extensions.", "core.worktree",
                                   "core.excludesfile", "core.attributesfile", "core.sparsecheckout",
                                   "core.fsmonitor", "core.hookspath", "core.alternaterefscommand")):
            raise ValueError("unsafe git configuration")
    tracked = set()
    for entry in _records(_git(root, "ls-files", "-v", "-z", "--stage")):
        if not entry.startswith("H 100"):
            raise ValueError("unsupported index entry")
        tracked.add(entry.split("\t", 1)[1])
    changes = {}
    for row in _records(_git(root, "status", "--porcelain=v1", "-z", "--no-renames",
                             "--untracked-files=all", "--ignore-submodules=none")):
        path = row[3:]
        if (not re.fullmatch(r"(?:[ MAD][ MAD]|\?\?) ", row[:3])
                or not _safe_name(path) or path in changes):
            raise ValueError("unsafe manifest")
        changes[path] = row[:2]
    # status 会省略忽略规则命中的新文件，按本轮成功写入补齐；已跟踪且无变化可放行。
    for raw in written_paths:
        path = (root / raw).relative_to(root).as_posix()
        if not _safe_name(path) or not stat.S_ISREG((root / path).lstat().st_mode):
            raise ValueError("unverifiable write")
        if path not in tracked:
            changes.setdefault(path, "??")
    return changes


def _focused_tests(root: Path, files: list[str]) -> list[str]:
    tests = root / "tests"
    if not tests.exists():
        return []
    prefixes = tuple("test_" + Path(f).stem for f in files if not f.startswith("tests/"))
    selected = []
    for candidate in sorted(tests.iterdir()):
        if candidate.name.startswith(prefixes) and candidate.suffix == ".py":
            if not _safe_name(candidate.name) or not stat.S_ISREG(candidate.lstat().st_mode):
                raise ValueError("unsafe test")
            selected.append(candidate.relative_to(root).as_posix())
    if len(selected) > _MAX_FOCUSED:
        raise ValueError("too many tests")
    return selected


def _review(root: Path, changes: dict[str, str], tests: list[str]) -> tuple[str, list[str]]:
    # 内容相同的重复写入不能换取新审批。暂存版与工作区不同也须分别审查。
    digest = hashlib.sha256()
    findings = []
    for path in sorted(set(changes).union(tests)):
        state = changes.get(path, "  ")
        digest.update(f"{int(path in tests)}{path}\0".encode())
        versions = []
        if state[0] in "AM":
            versions.append(_git(root, "cat-file", "blob", ":" + path))
        if state[1] != "D" and state[0] != "D":
            with os.fdopen(os.open(root / path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                current = stream.read()
            versions.append(current)
            digest.update(b"F" + hashlib.sha256(current).digest())
        else:
            digest.update(b"D")
        for data in dict.fromkeys(versions):
            if path in changes:
                for i, line in enumerate(data.decode().splitlines(), 1):
                    findings.extend(code_review._line_findings(path, i, line))
    return digest.hexdigest(), [
        f"· [高危] {f['title']} {f['path']}:{f['line']}"
        for f in findings if f["severity"] == "high"]


def _blocked(reason: str) -> dict[str, Any]:
    return {"ok": False, "feedback": transcript.gate_text(
        transcript.VERIFY_GATE, "，未验证。请先处理，勿宣称完成。\n" + reason)}


def gate(root: str | Path = ".", *, run_tests: bool = True, timeout: int = 120,
         ctx=None, execute: Callable | None = None, turn=None) -> dict[str, Any]:
    """ok 仅代表无须自验。测试命令的退出码不能证明实跑。"""
    try:
        repo = Path(root)
        if (not repo.is_absolute() or repo.resolve(strict=True) != repo
                or not sandbox.workspace_ok(str(repo))):
            return _blocked("工作区根不可信")
        if ctx is not None and (Path(ctx.workspace_declared) != repo or Path(ctx.workspace) != repo
                                or (ctx.write_root and Path(ctx.write_root) != repo)
                                or getattr(ctx, "scope_ambiguous", False)):
            return _blocked("工作区未明确或根不一致")
        if turn is not None:
            info = repo.stat()
            identity = (repo, info.st_dev, info.st_ino)
            if turn.verify_identity is not None and identity != turn.verify_identity:
                return _blocked("本轮工作区根已替换，禁止重试")
            turn.verify_identity = identity
        try:
            meta = (repo / ".git").lstat()
        except FileNotFoundError:
            if turn is not None and turn.verify_results:
                return _blocked("本轮 Git 元数据已丢失")
            return {"ok": True, "feedback": ""}
        if not stat.S_ISDIR(meta.st_mode):
            return _blocked("拒绝外置 Git 元数据")
        for directory, _, names in os.walk(repo, onerror=_walk_error):
            for name in names:
                if (Path(directory) / name).lstat().st_nlink != 1:
                    return _blocked("拒绝多重链接")
        version = _version(repo)
        changes = _manifest(repo, turn.written_paths if turn is not None else set())
        tests = _focused_tests(repo, list(changes)) if changes else []
        key, highs = _review(repo, changes, tests)
        if _version(repo) != version:
            return _blocked("审查时工作区已变化")
        if not changes:
            return {"ok": True, "feedback": ""}
        if highs:
            return _blocked("\n".join(highs))
        if not run_tests:
            return _blocked("已禁用测试")
        if not tests:
            return _blocked("无匹配测试")
        if execute is None:
            return _blocked("缺少宿主授权")
        return _blocked(execute(repo, tests, timeout, key, version))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return _blocked("无法完整核验工作区或变更清单")
