"""在仓库根目录检查 Python 行内豁免。默认与 HEAD 比，可用 --base 指定历史版本。"""
from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tokenize
from collections import Counter
from datetime import date
from pathlib import Path

ROLLOUT = "49322c6e45cfa7c86a9cad6e6ae1be75c23cc0c0"
NONLOCAL = re.compile(
    r"#\s*(?:(?:ruff|flake8)\s*:\s*noqa\b|ruff\s*:\s*(?:file-ignore|disable)\s*\[)", re.I,
)
DIRECTIVE = re.compile(
    r"#\s*(?:noqa\b|type\s*:\s*ignore\b|pragma\s*:?\s*no\s*(?:cover|branch)\b|ruff\s*:\s*ignore\s*\[)", re.I,
)
DETAILS = re.compile(r"#\s*reason=([^|#]+)\|\s*expires=(\d{4}-\d{2}-\d{2})\s*\|\s*approved-by=([^|#]+)$")
HINT = "请修正违规或移除豁免。确需保留时，在违规行末补 # reason=具体原因 | expires=YYYY-MM-DD | approved-by=人类批准人"


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE).stdout


def baseline(explicit: str | None) -> str:
    ref = explicit if explicit is not None else os.environ.get("CORTEX_SUPPRESSION_BASE", "HEAD")
    if not ref:
        raise ValueError("缺少比较基线")
    base = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    if explicit is None and "CORTEX_SUPPRESSION_BASE" in os.environ:
        # 接入后只依赖事件基线，兼容 squash 后不再含原提交的历史。
        if git("ls-tree", base, "--", "scripts/check_suppressions.py").startswith(b"100"):
            return base
        # 只在首次接入 CI 且事件基点早于启用版本时，保留已存在的历史存量。
        if git("merge-base", base, ROLLOUT).decode().strip() == base:
            if git("merge-base", "HEAD", ROLLOUT).decode().strip() != ROLLOUT:
                raise ValueError("待检提交不包含启用版本")
            return ROLLOUT
    return base


def suppressions(data: bytes):
    # 与 Python 源文件读取相同，先统一物理换行，让 CR 行也独立分词。
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    for token in tokenize.tokenize(io.BytesIO(data).readline):
        if token.type != tokenize.COMMENT:
            continue
        # 文件和区间指令可能藏在说明之后。普通独立说明仍可引用行内指令。
        standalone = not token.line[:token.start[1]].strip()
        if not NONLOCAL.search(token.string):
            if standalone:
                if not DIRECTIVE.match(token.string) or re.match(r"#\s*noqa\s+[^:#\s]", token.string, re.I):
                    continue
            elif not DIRECTIVE.search(token.string):
                continue
        yield token.start[0], token.line.rstrip("\r\n"), token.string


def invalid(line: str, comment: str) -> str:
    if line.lstrip().startswith("#") or NONLOCAL.search(comment):
        return "禁止整文件、区间或独立注释豁免"
    fields = DETAILS.search(comment)
    if not fields:
        return "缺少同行审批信息"
    reason, expiry, person = (part.strip() for part in fields.groups())
    if not any(ch.isalpha() for ch in reason) or reason.lower() in {"todo", "tbd", "具体原因"}:
        return "缺少具体原因"
    if not any(ch.isalpha() for ch in person) or person.lower() in {"bot", "agent", "codex", "tbd", "人类批准人"}:
        return "缺少人类批准人"
    try:
        return "豁免已过期" if date.fromisoformat(expiry) < date.today() else ""
    except ValueError:
        return "无效日期"


def check(base: str) -> int:
    blobs = {}
    for entry in git("ls-tree", "-rz", base).split(b"\0"):
        if entry.startswith(b"100"):
            meta, path = entry.split(b"\t", 1)
            blobs[path] = meta.split()[2].decode()
    files = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.py", "*.pyi")
    errors = total = 0
    for path in sorted(set(files.split(b"\0")) - {b""}):
        file = Path(os.fsdecode(path))
        if any(p.is_symlink() for p in (*reversed(file.parents), file)) or not file.is_file():
            continue
        current = list(suppressions(file.read_bytes()))
        if not current:
            continue
        # 路径和整行均须相同。消耗一次匹配，禁止用一处存量放过多份副本。
        old = git("cat-file", "blob", blobs[path]) if path in blobs else b""
        remaining = Counter(line for _, line, _ in suppressions(old))
        for number, line, comment in current:
            total += 1
            if remaining[line] and "expires=" not in comment:
                remaining[line] -= 1
                continue
            problem = invalid(line, comment)
            if problem:
                print(f"{file.as_posix()}:{number}: {problem}。{HINT}", file=sys.stderr)
                errors += 1
    print(f"基线 {base[:12]}，Python 豁免 {total} 行，违规 {errors} 行")
    return int(bool(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="用于历史回放的 Git 提交")
    args = parser.parse_args()
    try:
        if git("rev-parse", "--show-prefix").strip():
            raise ValueError("请从仓库根目录运行")
        return check(baseline(args.base))
    except (OSError, ValueError, SyntaxError, tokenize.TokenError, subprocess.CalledProcessError) as exc:
        print(f"豁免检查未完成，请核对 Git 基线、历史和 Python 文件编码。{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
