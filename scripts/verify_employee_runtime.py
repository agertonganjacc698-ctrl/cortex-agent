#!/usr/bin/env python3
"""Read-only candidate verifier; sha256 records sorted package-relative POSIX paths as
uint64be(name length)+UTF-8 name+uint64be(content length)+32-byte content SHA-256; no package import."""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

COMMIT_RE = re.compile(r"[0-9a-fA-F]{40}")
OID_RE = re.compile(rb"[0-9a-f]{40}")
PREFIX = "cortex_agent/"
ASSET_DIRS = {"config", "data", "knowledge_base", "skills_builtin"}
ASSET_SUFFIXES = (".md", ".json", ".onnx", ".txt")
NATIVE_SUFFIXES = (".pyd", ".so", ".dll", ".dylib", ".exe", ".pyc", ".pyo")


class Fail(Exception):
    pass


def need(ok, msg):
    if not ok:
        raise Fail(msg)


def git_env():
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_DISCOVERY_ACROSS_FILESYSTEM="0",
        LC_ALL="C",
    )
    return env


GIT_ENV = git_env()


def run_git(git_exe, repo, args):
    try:
        return subprocess.check_output(
            [git_exe, "--no-replace-objects", "-C", str(repo), *args],
            cwd=str(repo),
            env=GIT_ENV,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        raise Fail("Git lookup failed; use a complete trusted repository at the script root and a full commit SHA")


def where(rel):
    text = "".join(c if c.isprintable() and 32 <= ord(c) < 127 else "?" for c in rel)
    return PREFIX + text


def is_link(st):
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def classify(rel):
    parts = rel.split("/")
    if len(parts) > 1 and parts[0] in ("evals", "tests"):
        return None
    if parts[-1].endswith(".py"):
        return "python"
    if len(parts) > 1 and parts[0] in ASSET_DIRS and parts[-1].endswith(ASSET_SUFFIXES):
        return "asset"
    return None


def lstat(path, msg):
    try:
        return os.lstat(path)
    except OSError:
        raise Fail(msg)


def validate_root(pkg):
    st = lstat(pkg, "package directory missing or unreadable; pass a readable cortex_agent directory")
    need(
        not is_link(st) and stat.S_ISDIR(st.st_mode),
        "package path must be a real directory; pass the regular cortex_agent directory",
    )
    st = lstat(pkg / "__init__.py", "cortex_agent/__init__.py missing or unreadable; pass a regular package")
    need(
        not is_link(st) and stat.S_ISREG(st.st_mode),
        "cortex_agent/__init__.py must be a regular non-link file; restore it from the commit",
    )


def interpreter_package():
    try:
        spec = importlib.util.find_spec("cortex_agent")
    except Exception:
        spec = None
    locs = list(getattr(spec, "submodule_search_locations", None) or [])
    origin = getattr(spec, "origin", None)
    need(
        len(locs) == 1 and isinstance(locs[0], str) and isinstance(origin, str),
        "cortex_agent must be a regular __init__.py package; install or expose one",
    )
    pkg = Path(os.path.abspath(locs[0]))
    op = Path(os.path.abspath(origin))
    need(
        op.name == "__init__.py" and os.path.normcase(str(op.parent)) == os.path.normcase(str(pkg)),
        "cortex_agent must be a regular __init__.py package; install or expose one",
    )
    return pkg


def load_manifest(git_exe, repo, commit):
    raw = run_git(git_exe, repo, ["ls-tree", "-r", "-z", commit, "--", "cortex_agent"])
    need(not raw or raw.endswith(b"\0"), "Git tree data malformed; use a clean trusted commit")
    files = {}
    for record in raw.split(b"\0")[:-1] if raw else []:
        meta, tab, raw_path = record.partition(b"\t")
        fields = meta.split(b" ")
        need(bool(tab and raw_path) and len(fields) == 3, "Git tree data malformed; use a clean trusted commit")
        mode, obj_type, oid_b = fields
        full = raw_path.decode("utf-8")
        rel = full[len(PREFIX) :] if full.startswith(PREFIX) else ""
        need(
            bool(rel) and all(p not in ("", ".", "..") and "\\" not in p for p in rel.split("/")),
            "Git tree has an unsafe path under cortex_agent; use a clean commit",
        )
        kind = classify(rel)
        if kind is None:
            continue
        regular = obj_type == b"blob" and mode in (b"100644", b"100755") and OID_RE.fullmatch(oid_b)
        need(rel not in files and regular, where(rel) + " is not a regular Git blob; use regular files only")
        files[rel] = (kind, oid_b.decode("ascii"))
    need(bool(files), "commit has an empty scoped manifest for cortex_agent; choose a commit with scoped files")
    return files


def scan(pkg):
    found = {}
    stack = [(pkg, "", True)]
    while stack:
        directory, rel_dir, at_root = stack.pop()
        try:
            with os.scandir(directory) as entries:
                items = [(entry.name, entry.path) for entry in entries]
        except OSError:
            raise Fail(where(rel_dir) + " is unreadable; make the package directory readable")
        for name, path in items:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            loc = where(rel)
            st = lstat(path, loc + " cannot be inspected; restore a readable regular entry")
            need(not is_link(st), loc + " is a symbolic link; replace it with regular content from the commit")
            if stat.S_ISDIR(st.st_mode):
                if at_root and name in ("evals", "tests"):
                    continue
                stack.append((path, rel, False))
            elif stat.S_ISREG(st.st_mode):
                if Path(rel).parent.name == "__pycache__" and name.endswith(".pyc"):
                    continue
                need(
                    not name.lower().endswith(NATIVE_SUFFIXES) and ".so." not in name.lower(),
                    loc + " is an extra executable module; remove it and rebuild from the commit",
                )
                if classify(rel) is not None:
                    found[rel] = path
            else:
                raise Fail(loc + " is not a regular file or directory; restore the regular entry")
    return found


def verify_files(files, found, commit):
    missing = sorted(set(files) - set(found))
    extra = sorted(set(found) - set(files))
    if missing:
        raise Fail(where(missing[0]) + " is missing; restore it from commit " + commit)
    if extra:
        raise Fail(where(extra[0]) + " is not in commit " + commit + "; remove it and rebuild")
    counts = {"python": 0, "asset": 0}
    summary = hashlib.sha256()
    for rel in sorted(files, key=lambda p: p.encode("utf-8")):
        kind, expected_oid = files[rel]
        try:
            data = Path(found[rel]).read_bytes()
        except OSError:
            raise Fail(where(rel) + " cannot be read; restore a readable regular file from the commit")
        blob = ("blob %d\0" % len(data)).encode("ascii") + data
        need(
            hashlib.sha1(blob).hexdigest() == expected_oid,
            where(rel) + " differs from commit " + commit + "; rebuild from that commit",
        )
        path_bytes = rel.encode("utf-8")
        digest = hashlib.sha256(data).digest()
        summary.update(len(path_bytes).to_bytes(8, "big") + path_bytes)
        summary.update(len(data).to_bytes(8, "big") + digest)
        counts[kind] += 1
    return counts["python"], counts["asset"], summary.hexdigest()


def main():
    parser = argparse.ArgumentParser(prog="verify_employee_runtime.py", add_help=False, allow_abbrev=False)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--package")
    args = parser.parse_args()
    need(bool(COMMIT_RE.fullmatch(args.commit)), "--commit must be a full 40-character hexadecimal Git commit SHA")
    commit = args.commit.lower()
    repo = Path(os.path.abspath(__file__)).parent.parent
    git_exe = shutil.which("git", path=GIT_ENV.get("PATH"))
    need(git_exe is not None, "git executable not found; install Git and put it on PATH")
    top = os.fsdecode(run_git(git_exe, repo, ["rev-parse", "--show-toplevel"]).rstrip(b"\r\n"))
    try:
        same_root = os.path.samefile(top, repo)
    except OSError:
        same_root = False
    need(same_root, "trusted Git repository root must be the script parent's parent; place script at <repo>/scripts/")
    need(
        run_git(git_exe, repo, ["cat-file", "-t", commit]).strip() == b"commit",
        "--commit must name a Git commit object, not a tag, tree, or blob",
    )
    files = load_manifest(git_exe, repo, commit)
    if args.package is None:
        pkg, mode = interpreter_package(), "interpreter"
    else:
        need(args.package != "", "--package must point to the cortex_agent directory")
        pkg, mode = Path(os.path.abspath(args.package)), "explicit"
    validate_root(pkg)
    found = scan(pkg)
    python_files, assets, digest = verify_files(files, found, commit)
    payload = {"commit": commit, "python_files": python_files, "assets": assets, "mode": mode, "sha256": digest}
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, Fail)
            else "verification failed; use a regular package from the pinned Git commit"
        )
        sys.stderr.write("error: " + message + "\n")
        sys.exit(1)
