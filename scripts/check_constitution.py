#!/usr/bin/env python3
"""
scripts/check_constitution.py — Amazon Cortex v2 自动化宪法门禁脚本

用途：把 00_AGENTS_CONSTITUTION.md 的人工红线变成机器硬检查。
用法：
    python scripts/check_constitution.py              # 检查宪法红线 + 自动跑 pytest cortex_agent/evals/
    python scripts/check_constitution.py --skip-tests # 仅检查宪法红线（不跑 pytest）
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

# 仓库根目录（默认脚本位于 <repo>/scripts/check_constitution.py）
REPO_ROOT = Path(__file__).resolve().parent.parent

# 包内四层目录前缀
PACKAGE_DIR = "cortex_agent"

# 宪法红线配置
MAX_FILE_LINES = 300
MAX_LOOP_LINES = 200
MAX_CORE_TOTAL_LINES = 900
MAX_CORE_FILES = 5
MAX_TOTAL_CODE_FILES = 20

# 允许的 core/ 文件白名单
CORE_WHITELIST = {"loop.py", "policy.py", "approval.py", "store.py", "llm.py"}

# 示范代码特例豁免（原 reference_code/rules_ads.py 共 368 行）
LINE_LIMIT_EXEMPTIONS = {
    "cortex_agent/amazon/rules_ads.py": 400,
}

# 禁止出现的历史包袱文件名关键词（00_AGENTS_CONSTITUTION.md 第 2 条）
FORBIDDEN_NAME_KEYWORDS = (
    "code_agent",
    "coder_agent",
    "code_review",
    "git_workflow",
    "patcher",
    "onnx_embedding",
    "wordpiece",
    "memory_vectors",
    "memory_decay",
    "mcp_pool",
    "mcp_server",
    "cortex_test_",
)

# 业务代码目录（参与行数、偷懒检查与核心文件数统计）
CODE_DIRS = (
    "cortex_agent/core",
    "cortex_agent/amazon",
    "cortex_agent/adapters",
)

# 目录白名单中的分层名（用于单向依赖检查）
DEPENDENCY_LAYERS = ("core", "amazon", "adapters")

# 禁止文件名扫描跳过的生成/运行时目录
SCAN_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "tmp",
    ".astra",
    "build",
    "dist",
    ".pytest_cache",
}

# Stage A 清理切片之前的旧路径豁免：旧模块与旧 tests/ 仍留在仓库中，
# 尚未到删除切片（见 docs/refactor/01_CUT_AND_KEEP_MATRIX.md）。
# 清理切片完成后必须删除本豁免表，让禁止文件名扫描覆盖全仓。
LEGACY_STAGE_A_EXCLUDE = (
    # 旧测试套件，仍指向旧模块
    "tests/",
    # 旧 ONNX 嵌入构建脚本
    "scripts/build_onnx_embedding.py",
    # 尚未迁移/裁掉的顶层旧模块
    "cortex_agent/code_agent.py",
    "cortex_agent/coder_agent.py",
    "cortex_agent/code_review.py",
    "cortex_agent/git_workflow.py",
    "cortex_agent/patcher.py",
    "cortex_agent/onnx_embedding.py",
    "cortex_agent/wordpiece.py",
    "cortex_agent/memory_vectors.py",
    "cortex_agent/memory_decay.py",
    "cortex_agent/mcp_pool.py",
    "cortex_agent/mcp_server.py",
)

# 弱模型典型偷懒注释特征
LAZY_COMMENT_PATTERNS = (
    re.compile(r"\bTODO\b", re.IGNORECASE),
    re.compile(r"\bFIXME\b", re.IGNORECASE),
    re.compile(r"其余(代码|逻辑)?省略"),
    re.compile(r"省略其余"),
    re.compile(r"rest of the code", re.IGNORECASE),
)


def iter_python_files(root: Path, subdirs: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for sub in subdirs:
        base = root / sub
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.py")):
            if p.name == "__init__.py" or "__pycache__" in p.parts:
                continue
            files.append(p)
    main_py = root / PACKAGE_DIR / "main.py"
    if main_py.exists():
        files.append(main_py)
    return files


def _is_legacy_excluded(rel: str) -> bool:
    return any(rel == path or rel.startswith(path) for path in LEGACY_STAGE_A_EXCLUDE)


def check_forbidden_items(root: Path) -> list[str]:
    errors: list[str] = []
    for item in root.rglob("*"):
        rel_parts = item.relative_to(root).parts
        if any(part in SCAN_SKIP_DIRS for part in rel_parts):
            continue
        rel = item.relative_to(root).as_posix()
        if _is_legacy_excluded(rel):
            continue
        name = item.name.lower()
        for kw in FORBIDDEN_NAME_KEYWORDS:
            if kw in name:
                errors.append(f"[禁区文件/目录] 发现禁止项 `{rel}`（命中关键词 `{kw}`）")
                break
    return errors


def check_structure_and_lines(root: Path, code_files: list[Path]) -> list[str]:
    errors: list[str] = []

    if len(code_files) > MAX_TOTAL_CODE_FILES:
        errors.append(
            f"[文件总数超标] 核心代码文件共 {len(code_files)} 个，超过上限 {MAX_TOTAL_CODE_FILES} 个"
        )

    core_prefix = f"{PACKAGE_DIR}/core/"
    core_files = [
        p for p in code_files if p.relative_to(root).as_posix().startswith(core_prefix)
    ]
    if len(core_files) > MAX_CORE_FILES:
        errors.append(f"[core 数量超标] core/ 下有 {len(core_files)} 个 .py 文件，上限 {MAX_CORE_FILES} 个")

    core_total_lines = 0
    for p in code_files:
        rel = p.relative_to(root).as_posix()
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        line_count = len(lines)

        if rel.startswith(core_prefix):
            core_total_lines += line_count
            if p.name not in CORE_WHITELIST:
                errors.append(f"[core 白名单违规] `{rel}` 不在允许清单 {sorted(CORE_WHITELIST)} 内")

        default_limit = MAX_LOOP_LINES if rel == f"{PACKAGE_DIR}/core/loop.py" else MAX_FILE_LINES
        limit = LINE_LIMIT_EXEMPTIONS.get(rel, default_limit)
        if line_count > limit:
            errors.append(f"[行数超标] `{rel}` 共 {line_count} 行，超过上限 {limit} 行")

    if core_total_lines > MAX_CORE_TOTAL_LINES:
        errors.append(
            f"[core 总行数超标] core/ 合计 {core_total_lines} 行，超过 A2 上限 {MAX_CORE_TOTAL_LINES} 行"
        )

    return errors


def _layer_from_module(raw: str) -> str | None:
    """从导入模块串中识别 core / amazon / adapters 层名。"""
    level = len(raw) - len(raw.lstrip("."))
    module = raw.lstrip(".")
    segments = [seg for seg in module.split(".") if seg]
    if not segments:
        return None
    if level:
        # 相对导入：from .core... / from ..core...
        return segments[0] if segments[0] in DEPENDENCY_LAYERS else None
    if segments[0] == PACKAGE_DIR:
        if len(segments) > 1 and segments[1] in DEPENDENCY_LAYERS:
            return segments[1]
        return None
    return segments[0] if segments[0] in DEPENDENCY_LAYERS else None


def imported_layers(node: ast.AST) -> list[str]:
    """识别 import core / from core... / from .core... / from cortex_agent.core... 等写法。"""
    modules: list[str] = []
    if isinstance(node, ast.Import):
        modules.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            modules.append("." * node.level + (node.module or ""))
            if not node.module:
                # from . import core
                modules.extend(alias.name for alias in node.names)
        elif node.module:
            modules.append(node.module)
            if node.module == PACKAGE_DIR:
                # from cortex_agent import core
                modules.extend(alias.name for alias in node.names)

    layers: list[str] = []
    for module in modules:
        layer = _layer_from_module(module)
        if layer and layer not in layers:
            layers.append(layer)
    return layers


def check_imports_and_placeholders(root: Path, code_files: list[Path]) -> list[str]:
    errors: list[str] = []

    for p in code_files:
        rel = p.relative_to(root).as_posix()
        parts = p.relative_to(root).parts
        layer = parts[1] if len(parts) > 2 and parts[0] == PACKAGE_DIR else None
        text = p.read_text(encoding="utf-8", errors="replace")

        # 1. 注释/文本级偷懒检测
        for lineno, line in enumerate(text.splitlines(), start=1):
            for pat in LAZY_COMMENT_PATTERNS:
                if pat.search(line):
                    errors.append(f"[偷懒占位] `{rel}:{lineno}` 命中禁止标记 `{pat.pattern}`")

        # 2. AST 解析：单向依赖 + 空函数实现检测
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            errors.append(f"[语法错误] `{rel}:{exc.lineno}` {exc.msg}")
            continue

        for node in ast.walk(tree):
            # 单向依赖检查
            for mod in imported_layers(node):
                if layer == "amazon" and mod in {"core", "adapters"}:
                    errors.append(
                        f"[依赖违规] `{rel}:{node.lineno}` 处于 amazon/，严禁导入 `{mod}`"
                    )
                if layer == "core" and mod == "amazon":
                    errors.append(
                        f"[依赖违规] `{rel}:{node.lineno}` 处于 core/，严禁导入 `amazon`"
                    )

            # 空函数体（仅 pass / ... / raise NotImplementedError）检测
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = node.body
                # 忽略 docstring 后的有效语句
                effective = body[1:] if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ) else body

                if len(effective) == 1:
                    stmt = effective[0]
                    is_pass = isinstance(stmt, ast.Pass)
                    is_ellipsis = (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and stmt.value.value is Ellipsis
                    )
                    is_not_impl = (
                        isinstance(stmt, ast.Raise)
                        and stmt.exc is not None
                        and "NotImplementedError" in ast.unparse(stmt.exc)
                    )
                    if is_pass or is_ellipsis or is_not_impl:
                        errors.append(
                            f"[假实现] `{rel}:{node.lineno}` 函数 `{node.name}` 仅有占位符，未写完实现"
                        )

    return errors


def run_pytest(root: Path) -> tuple[bool, str]:
    evals_dir = root / PACKAGE_DIR / "evals"
    if not evals_dir.exists():
        return True, "未发现 evals/ 目录，跳过 pytest（仅 A1 建壳阶段允许）"

    cmd = [sys.executable, "-m", "pytest", str(evals_dir), "-q"]
    proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    output = (proc.stdout + "\n" + proc.stderr).strip()
    return proc.returncode == 0, output


def main() -> int:
    parser = argparse.ArgumentParser(description="Amazon Cortex v2 宪法与测试自动门禁")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="待检查仓库根目录")
    parser.add_argument("--skip-tests", action="store_true", help="跳过 pytest，仅检查代码宪法")
    args = parser.parse_args()

    root = args.root.resolve()
    code_files = iter_python_files(root, CODE_DIRS)

    errors: list[str] = []
    errors.extend(check_forbidden_items(root))
    errors.extend(check_structure_and_lines(root, code_files))
    errors.extend(check_imports_and_placeholders(root, code_files))

    print(f"=== Amazon Cortex v2 宪法门禁检查 ({root}) ===")
    print(f"已扫描核心代码文件：{len(code_files)} 个")

    if errors:
        print(f"\n[FAIL] 宪法检查未通过（共 {len(errors)} 项违规）：")
        for idx, err in enumerate(errors, start=1):
            print(f"  {idx}. {err}")
        return 1

    print("[PASS] 宪法红线（目录白名单 / 行数上限 / 单向依赖 / 防偷懒占位）全部通过")

    if not args.skip_tests:
        ok, output = run_pytest(root)
        if not ok:
            print("\n[FAIL] pytest 验收未通过：")
            print(output)
            return 1
        print(f"[PASS] pytest 验收通过：\n{output}")

    print("\n=== ALL GREEN：允许 git commit 并进入下一张任务卡 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
