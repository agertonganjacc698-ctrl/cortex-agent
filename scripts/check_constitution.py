#!/usr/bin/env python3
"""
scripts/check_constitution.py — Amazon Cortex v2 自动化宪法门禁脚本

用途：把 00_AGENTS_CONSTITUTION.md 的人工红线变成机器硬检查。
用法：python scripts/check_constitution.py [--skip-tests] [--new-only]
    --skip-tests 只查宪法红线；--new-only 过渡模式仅查新架构（Card 06–12 用，当前等价默认）。
    默认模式在 Card 13 清理前仍按 LEGACY_STAGE_A_EXCLUDE 排除旧仓路径，清理后转为全仓严查。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

# 仓库根目录（默认脚本位于 <repo>/scripts/check_constitution.py）
REPO_ROOT = Path(__file__).resolve().parent.parent

# 包名
PACKAGE_DIR = "cortex_agent"

# 宪法红线配置
MAX_FILE_LINES, MAX_LOOP_LINES = 300, 200
MAX_CORE_TOTAL_LINES, MAX_CORE_FILES, MAX_TOTAL_CODE_FILES = 900, 5, 20

# 允许的 core/ 文件白名单（完整相对路径，防嵌套同名绕过）
CORE_WHITELIST = {
    "cortex_agent/core/loop.py",
    "cortex_agent/core/policy.py",
    "cortex_agent/core/approval.py",
    "cortex_agent/core/store.py",
    "cortex_agent/core/llm.py",
}
FROZEN_CORE_WHITELIST = frozenset({
    "cortex_agent/core/loop.py",
    "cortex_agent/core/policy.py",
    "cortex_agent/core/approval.py",
    "cortex_agent/core/store.py",
    "cortex_agent/core/llm.py",
})

# 示范代码特例豁免（原 reference_code/rules_ads.py 共 368 行）
LINE_LIMIT_EXEMPTIONS = {"cortex_agent/amazon/rules_ads.py": 400}
FROZEN_LINE_LIMIT_EXEMPTIONS = {"cortex_agent/amazon/rules_ads.py": 400}

# 禁止出现的历史包袱文件名关键词（00_AGENTS_CONSTITUTION.md 第 2 条）
# 旧工程模块已合法化，不再按名称禁止；只保留词汇表、向量、MCP 与历史测试前缀。
FORBIDDEN_NAME_KEYWORDS = (
    "onnx_embedding", "wordpiece", "memory_vectors", "memory_decay", "mcp_pool", "mcp_server",
    "cortex_test_",
)

# 固定三层、扫描目录与分层表同源，活动表仅允许收窄，扩容独立报错。
FROZEN_DEPENDENCY_LAYERS = ("core", "amazon", "adapters")

# 业务代码目录（参与行数、偷懒检查与核心文件数统计）
CODE_DIRS = ("cortex_agent/core", "cortex_agent/amazon", "cortex_agent/adapters")
FROZEN_CODE_DIRS = tuple(f"{PACKAGE_DIR}/{layer}" for layer in FROZEN_DEPENDENCY_LAYERS)

# 目录白名单中的分层名（用于单向依赖检查）
DEPENDENCY_LAYERS = ("core", "amazon", "adapters")
BANNED_LAYER_IMPORTS = {
    "amazon": frozenset({"core", "adapters"}),
    "core": frozenset({"amazon"}),
}

# 根目录生成/运行时目录：仅当是根的首个相对路径组件且确实是目录时跳过。
SCAN_SKIP_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "tmp", ".astra", "build", "dist", ".pytest_cache",
}
FROZEN_SCAN_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "__pycache__", "tmp", ".astra", "build", "dist", ".pytest_cache",
})

# 禁名扫描豁免：仅根 tests/ 子树、精确构建脚本和六个精确顶层旧模块。
LEGACY_STAGE_A_EXCLUDE = (
    "tests/",
    "scripts/build_onnx_embedding.py",
    "cortex_agent/onnx_embedding.py",
    "cortex_agent/wordpiece.py",
    "cortex_agent/memory_vectors.py",
    "cortex_agent/memory_decay.py",
    "cortex_agent/mcp_pool.py",
    "cortex_agent/mcp_server.py",
)
FROZEN_LEGACY_STAGE_A_EXCLUDE = frozenset({
    "tests/",
    "scripts/build_onnx_embedding.py",
    "cortex_agent/onnx_embedding.py",
    "cortex_agent/wordpiece.py",
    "cortex_agent/memory_vectors.py",
    "cortex_agent/memory_decay.py",
    "cortex_agent/mcp_pool.py",
    "cortex_agent/mcp_server.py",
})

# 旧路径冻结上界：bc48f28 的 188 个非分层/非入口/非评测 .py，按相对父目录分组。
# 仅用于“布局集合差”审计，不赋予禁名豁免，也不要求临时根补齐全部旧文件。
LEGACY_LAYOUT_UPPER_BOUND = {
    "cortex_agent": (
        "__init__.py", "__main__.py", "account_diagnosis.py", "action_queue.py", "actions.py",
        "ads_evidence.py", "agent_loop.py", "agent_tools.py", "alert_state.py", "alerts.py", "amazon_ads.py",
        "amazon_auth.py", "amazon_spapi.py", "amazon_verify.py", "answer_evals.py", "approval_flow.py",
        "approvals.py", "ask.py", "audit.py", "bg_agents.py", "budget.py", "chat_input.py", "chat_tui.py",
        "chat_ui.py", "checkpoints.py", "cli.py", "cli_code.py", "code_agent.py", "code_review.py",
        "coder_agent.py", "commands.py", "competitor_audit.py", "config.py", "context.py", "critique.py",
        "doc_reader.py", "doctor.py", "engineering_context.py", "evidence_ledger.py", "executor.py",
        "feishu_card.py", "feishu_client.py", "feishu_setup.py", "git_workflow.py", "goal_mode.py",
        "goal_store.py", "guard_level.py", "guardrails.py", "hooks.py", "host_services.py", "image_audit.py",
        "intraday.py", "knowledge.py", "knowledge_evidence.py", "knowledge_governance.py",
        "knowledge_quality.py", "knowledge_sync.py", "learn_prompt.py", "lingxing_cache.py",
        "lingxing_datasets.py", "lingxing_openapi.py", "lingxing_optimizer.py", "lingxing_report.py",
        "lingxing_write.py", "listing_audit.py", "live_turn.py", "local_vision.py", "locking.py", "log.py",
        "loop_guard.py", "markdown.py", "mcp_client.py", "mcp_oauth.py", "mcp_pool.py", "mcp_server.py",
        "mcp_source.py", "mcp_status.py", "mcp_write.py", "memory.py", "memory_core.py", "memory_decay.py",
        "memory_eval.py", "memory_lock.py", "memory_reflect.py", "memory_store.py", "memory_vectors.py",
        "mentions.py", "metrics.py", "model_health.py", "models.py", "notify.py", "oauth_auth.py", "ocr.py",
        "offer_audit.py", "onnx_embedding.py", "ops_bridge.py", "panels.py", "patcher.py", "patrol.py",
        "patrol_push.py", "permission.py", "permission_rules.py", "plan_store.py", "policy.py", "pricing.py",
        "profiles.py", "progress_reporting.py", "reliability.py", "report.py", "result_cards.py",
        "retrieval.py", "retrieval_embeddings.py", "retrieval_index.py", "review.py", "review_audit.py",
        "routing.py", "rule_engine.py", "sandbox.py", "schedule.py", "scorecard.py", "script_tool.py",
        "security.py", "self_manage.py", "serve_workers.py", "service.py", "session_store.py", "sessions.py",
        "shadow.py", "skill_authoring.py", "skill_curator.py", "skill_reflect.py", "skill_usage.py",
        "skills.py", "snapshots.py", "stdio_control.py", "stdio_utf8.py", "store_health.py", "stores.py",
        "stream_json.py", "structured.py", "subagents.py", "subproc_env.py", "task_runner.py", "task_scope.py",
        "term_taxonomy.py", "terminal_theme.py", "textseg.py", "thinking.py", "tool_deferral.py",
        "tools_general.py", "traces.py", "transcript.py", "tui.py", "turn_inbox.py", "ui.py", "updater.py",
        "verify.py", "vision.py", "web_search_providers.py", "weekly_review.py", "wordpiece.py",
        "workspace.py",
    ),
    "cortex_agent/datasources": (
        "__init__.py", "amazon_source.py", "lingxing_mcp_source.py", "lingxing_source.py",
    ),
    "cortex_agent/feishu_relay": (
        "__init__.py", "__main__.py", "agent_client.py", "chat.py", "config.py", "gates.py", "handlers.py",
        "relay.py",
    ),
    "cortex_agent/providers": (
        "__init__.py", "anthropic_provider.py", "base.py", "bedrock_provider.py", "chain.py",
        "codex_provider.py", "copilot_provider.py", "deepseek.py", "gemini_code_assist_provider.py",
        "gemini_provider.py", "openai_compat.py",
    ),
    "cortex_agent/rule_engine_scripts": (
        "__init__.py", "analyze_search_term_decisions.py", "clean_search_term_report.py",
    ),
}
LEGACY_LAYOUT_SHA256 = "9e85c4b9e704ed067ce543c84f69fca37c027d4b6d520ea128c25a507404ab1f"
FROZEN_GUARD_SHA256 = "4fb1d6dd35721cc0d16089e47fb4ea6a23d825fcf423c159cb0804300ee22361"

# 弱模型典型偷懒注释特征
LAZY_COMMENT_PATTERNS = (
    re.compile(r"\bTODO\b", re.IGNORECASE),
    re.compile(r"\bFIXME\b", re.IGNORECASE),
    re.compile(r"其余(代码|逻辑)?省略"),
    re.compile(r"省略其余"),
    re.compile(r"rest of the code", re.IGNORECASE),
)


def legacy_layout_paths() -> list[str]:
    return sorted(
        f"{parent}/{name}"
        for parent, names in LEGACY_LAYOUT_UPPER_BOUND.items()
        for name in names
    )


# 活动旧布局名单：初始与冻结上界一致；仅允许安全收窄，增项或等量替换由完整性校验拦截。
LEGACY_LAYOUT_ACTIVE = set(legacy_layout_paths())


def legacy_layout_digest() -> str:
    payload = "".join(f"{path}\n" for path in legacy_layout_paths())
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _frozen_guard_digest() -> str:
    lines = [f"layout:{path}" for path in legacy_layout_paths()]
    lines.extend(f"skip:{name}" for name in sorted(FROZEN_SCAN_SKIP_DIRS))
    lines.extend(f"core:{path}" for path in sorted(FROZEN_CORE_WHITELIST))
    lines.extend(f"name_exempt:{path}" for path in sorted(FROZEN_LEGACY_STAGE_A_EXCLUDE))
    lines.extend(
        f"line_limit:{path}={FROZEN_LINE_LIMIT_EXEMPTIONS[path]}"
        for path in sorted(FROZEN_LINE_LIMIT_EXEMPTIONS)
    )
    payload = "\n".join(lines) + "\n"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_set_expansion(table: str, active_values, frozen_values) -> list[str]:
    active = set(active_values)
    frozen = set(frozen_values)
    added = sorted(active - frozen)
    removed = sorted(frozen - active)
    if not added:
        return []
    message = (
        f"[豁免扩张] `{table}` 新增 "
        + "、".join(f"`{item}`" for item in added)
        + f"；旧值 {len(frozen)} 项 → 新值 {len(active)} 项"
    )
    if removed:
        message += "；并列移出 " + "、".join(f"`{item}`" for item in removed)
    return [message]


def _check_line_exemptions() -> list[str]:
    errors: list[str] = []
    removed = sorted(set(FROZEN_LINE_LIMIT_EXEMPTIONS) - set(LINE_LIMIT_EXEMPTIONS))
    suffix = "；并列移出 " + "、".join(f"`{item}`" for item in removed) if removed else ""
    for key in sorted(LINE_LIMIT_EXEMPTIONS):
        value = LINE_LIMIT_EXEMPTIONS[key]
        if key not in FROZEN_LINE_LIMIT_EXEMPTIONS:
            errors.append(
                f"[豁免扩张] `LINE_LIMIT_EXEMPTIONS` 新增 `{key}`；旧值 无 → 新值 {value}{suffix}"
            )
        elif value > FROZEN_LINE_LIMIT_EXEMPTIONS[key]:
            errors.append(
                f"[豁免扩张] `LINE_LIMIT_EXEMPTIONS` 键 `{key}` 上限扩大；"
                f"旧值 {FROZEN_LINE_LIMIT_EXEMPTIONS[key]} → 新值 {value}{suffix}"
            )
    return errors


def check_guardrail_integrity() -> list[str]:
    errors: list[str] = []
    layout_digest = legacy_layout_digest()
    if layout_digest != LEGACY_LAYOUT_SHA256:
        errors.append(
            f"[守卫完整性] `LEGACY_LAYOUT_UPPER_BOUND` 路径摘要不符："
            f"期望 {LEGACY_LAYOUT_SHA256}，实际 {layout_digest}"
        )
    guard_digest = _frozen_guard_digest()
    if guard_digest != FROZEN_GUARD_SHA256:
        errors.append(
            f"[守卫完整性] 冻结上界摘要不符（`FROZEN_GUARD_SHA256`）："
            f"期望 {FROZEN_GUARD_SHA256}，实际 {guard_digest}"
        )
    fixed_layers = ("core", "amazon", "adapters")
    if tuple(FROZEN_DEPENDENCY_LAYERS) != fixed_layers:
        errors.append(
            f"[守卫完整性] `FROZEN_DEPENDENCY_LAYERS` 固定三层不符："
            f"期望 {fixed_layers}，实际 {tuple(FROZEN_DEPENDENCY_LAYERS)}"
        )
    fixed_code_dirs = tuple(f"{PACKAGE_DIR}/{layer}" for layer in fixed_layers)
    if tuple(FROZEN_CODE_DIRS) != fixed_code_dirs:
        errors.append(
            f"[守卫完整性] `FROZEN_CODE_DIRS` 固定扫描目录不符："
            f"期望 {fixed_code_dirs}，实际 {tuple(FROZEN_CODE_DIRS)}"
        )
    if layout_digest == LEGACY_LAYOUT_SHA256:
        errors.extend(
            _check_set_expansion("LEGACY_LAYOUT_ACTIVE", LEGACY_LAYOUT_ACTIVE, legacy_layout_paths())
        )
    errors.extend(
        _check_set_expansion("LEGACY_STAGE_A_EXCLUDE", LEGACY_STAGE_A_EXCLUDE, FROZEN_LEGACY_STAGE_A_EXCLUDE)
    )
    errors.extend(_check_set_expansion("SCAN_SKIP_DIRS", SCAN_SKIP_DIRS, FROZEN_SCAN_SKIP_DIRS))
    errors.extend(_check_set_expansion("CORE_WHITELIST", CORE_WHITELIST, FROZEN_CORE_WHITELIST))
    errors.extend(_check_set_expansion("DEPENDENCY_LAYERS", DEPENDENCY_LAYERS, FROZEN_DEPENDENCY_LAYERS))
    errors.extend(_check_set_expansion("CODE_DIRS", CODE_DIRS, FROZEN_CODE_DIRS))
    errors.extend(_check_line_exemptions())
    return errors


def iter_python_files(root: Path) -> list[Path]:
    """FROZEN_CODE_DIRS 下全部真实 .py 文件（含 __init__.py、嵌套 __pycache__）+ 唯一入口 main.py。"""
    files: list[Path] = []
    for sub in FROZEN_CODE_DIRS:
        base = root / sub
        if not base.is_dir():
            continue
        files.extend(sorted(path for path in base.rglob("*.py") if path.is_file()))
    main_py = root / PACKAGE_DIR / "main.py"
    if main_py.is_file():
        files.append(main_py)
    return files


def _is_root_generated_path(root: Path, rel_parts) -> bool:
    if not rel_parts:
        return False
    first = rel_parts[0]
    return first in SCAN_SKIP_DIRS and (root / first).is_dir()


def _is_legacy_excluded(rel: str, is_dir: bool = False) -> bool:
    for path in LEGACY_STAGE_A_EXCLUDE:
        if path.endswith("/"):
            prefix = path.rstrip("/")
            if rel == prefix or rel.startswith(prefix + "/"):
                return True
        elif not is_dir and rel == path:
            return True
    return False


def check_forbidden_items(root: Path) -> list[str]:
    errors: list[str] = []
    for item in root.rglob("*"):
        rel_path = item.relative_to(root)
        rel_parts = rel_path.parts
        if _is_root_generated_path(root, rel_parts):
            continue
        rel = rel_path.as_posix()
        is_dir = item.is_dir()
        if not is_dir and item.suffix in {".pyc", ".pyo"} and "__pycache__" in rel_parts:
            continue
        if _is_legacy_excluded(rel, is_dir=is_dir):
            continue
        name = item.name.lower()
        for kw in FORBIDDEN_NAME_KEYWORDS:
            if kw in name:
                errors.append(f"[禁区文件/目录] 发现禁止项 `{rel}`（命中关键词 `{kw}`）")
                break
    return errors


def check_legacy_layout(root: Path) -> list[str]:
    package = root / PACKAGE_DIR
    if not package.is_dir():
        return []
    allowed_prefixes = tuple(f"{PACKAGE_DIR}/{layer}/" for layer in FROZEN_DEPENDENCY_LAYERS) + (
        f"{PACKAGE_DIR}/evals/",
    )
    actual: set[str] = set()
    for path in package.rglob("*.py"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == f"{PACKAGE_DIR}/main.py":
            continue
        if any(rel.startswith(prefix) for prefix in allowed_prefixes):
            continue
        actual.add(rel)
    allowed_layout = set(LEGACY_LAYOUT_ACTIVE)
    added = sorted(actual - allowed_layout)
    if not added:
        return []
    removed = sorted(allowed_layout - actual)
    message = (
        "[旧文件布局] `LEGACY_LAYOUT_UPPER_BOUND` 之外新增路径 "
        + "、".join(f"`{path}`" for path in added)
        + f"（固定上界 {len(legacy_layout_paths())} 个，活动 {len(actual)} 个，"
        + f"活动布局名单 {len(allowed_layout)} 个）"
    )
    if removed:
        message += (
            f"；并列移出基点路径共 {len(removed)} 个"
            f"（仅提示 `{removed[-1]}`，不展开无关缺失路径）"
        )
    return [message]


def check_structure_and_lines(root: Path, code_files: list[Path]) -> list[str]:
    errors: list[str] = []
    # __init__.py 只参与依赖扫描，不占行数/文件数/白名单额度。
    modules = [p for p in code_files if p.name != "__init__.py"]

    if len(modules) > MAX_TOTAL_CODE_FILES:
        errors.append(
            f"[文件总数超标] 核心代码文件共 {len(modules)} 个，超过上限 {MAX_TOTAL_CODE_FILES} 个"
        )

    core_prefix = f"{PACKAGE_DIR}/core/"
    core_files = [p for p in modules if p.relative_to(root).as_posix().startswith(core_prefix)]
    if len(core_files) > MAX_CORE_FILES:
        errors.append(f"[core 数量超标] core/ 下有 {len(core_files)} 个 .py 文件，上限 {MAX_CORE_FILES} 个")

    core_total_lines = 0
    for p in modules:
        rel = p.relative_to(root).as_posix()
        line_count = len(p.read_text(encoding="utf-8", errors="replace").splitlines())

        if rel.startswith(core_prefix):
            core_total_lines += line_count
            if rel not in CORE_WHITELIST:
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
    """从绝对/裸模块目标中识别 core / amazon / adapters 层名。"""
    segments = [seg for seg in raw.split(".") if seg]
    if not segments:
        return None
    if segments[0] == PACKAGE_DIR:
        if len(segments) > 1 and segments[1] in FROZEN_DEPENDENCY_LAYERS:
            return segments[1]
        return None
    return segments[0] if segments[0] in FROZEN_DEPENDENCY_LAYERS else None


def _import_targets(node: ast.AST, package: str) -> list[str]:
    targets: list[str] = []
    if isinstance(node, ast.Import):
        targets.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level:
            raw = "." * node.level + module
            try:
                base = importlib.util.resolve_name(raw, package)
            except (ImportError, ValueError):
                return []
        else:
            base = module
        if not base:
            return []
        targets.append(base)
        if node.module is None or base == PACKAGE_DIR:
            for alias in node.names:
                if alias.name != "*":
                    targets.append(f"{base}.{alias.name}")
    return targets


def imported_layers(node: ast.AST, package: str = "") -> list[str]:
    """识别 import core / from core... / from .core... / from cortex_agent.core... 等写法。"""
    layers: list[str] = []
    for target in _import_targets(node, package):
        layer = _layer_from_module(target)
        if layer and layer not in layers:
            layers.append(layer)
    return layers


def _is_placeholder_function(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = node.body
    first = body[0] if body else None
    has_doc = isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str)
    effective = body[1:] if has_doc else body
    if len(effective) != 1:
        return False
    stmt = effective[0]
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        return stmt.value.value is Ellipsis
    return (
        isinstance(stmt, ast.Raise)
        and stmt.exc is not None
        and "NotImplementedError" in ast.unparse(stmt.exc)
    )


_BINDING_IMPORTLIB = "importlib"
_BINDING_IMPORT_MODULE = "import_module"
_BINDING_OTHER = "other"
_BINDING_UNKNOWN = "unknown"
_BINDING_UNBOUND = "unbound"
_BINDING_PACKAGE_PREFIX = "package:"


def _iter_target_names(target: ast.AST):
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _iter_target_names(element)
    elif isinstance(target, ast.Starred):
        yield from _iter_target_names(target.value)


def _bind_target(bindings: dict[str, str], target: ast.AST) -> None:
    for name in _iter_target_names(target):
        bindings[name] = _BINDING_OTHER


def _bind_import(bindings: dict[str, str], node: ast.AST) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            bound = alias.asname or alias.name.split(".")[0]
            if alias.name == "importlib" or (alias.asname is None and alias.name.startswith("importlib.")):
                bindings[bound] = _BINDING_IMPORTLIB
            else:
                bindings[bound] = _BINDING_OTHER
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                continue
            bound = alias.asname or alias.name
            if node.level == 0 and module == "importlib" and alias.name == "import_module":
                bindings[bound] = _BINDING_IMPORT_MODULE
            else:
                bindings[bound] = _BINDING_OTHER


def _bind_arguments(args: ast.arguments, bindings: dict[str, str]) -> None:
    for arg in list(args.posonlyargs) + list(args.args):
        bindings[arg.arg] = _BINDING_OTHER
    if args.vararg is not None:
        bindings[args.vararg.arg] = _BINDING_OTHER
    for arg in args.kwonlyargs:
        bindings[arg.arg] = _BINDING_OTHER
    if args.kwarg is not None:
        bindings[args.kwarg.arg] = _BINDING_OTHER


def _collect_named_expr_names(node: ast.AST | None, names: set[str]) -> None:
    if node is None or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return
    if isinstance(node, ast.NamedExpr):
        for name in _iter_target_names(node.target):
            names.add(name)
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.comprehension):
                _collect_named_expr_names(child.iter, names)
                for condition in child.ifs:
                    _collect_named_expr_names(condition, names)
            else:
                _collect_named_expr_names(child, names)
        return
    for child in ast.iter_child_nodes(node):
        _collect_named_expr_names(child, names)


def _collect_local_declarations(nodes) -> tuple[set[str], set[str], set[str]]:
    local_names: set[str] = set()
    global_names: set[str] = set()
    nonlocal_names: set[str] = set()

    def add_target(target: ast.AST) -> None:
        for name in _iter_target_names(target):
            local_names.add(name)

    def walk(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local_names.add(node.name)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_names.add(alias.asname or alias.name.split(".")[0])
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    local_names.add(alias.asname or alias.name)
            return
        if isinstance(node, ast.Global):
            global_names.update(node.names)
            return
        if isinstance(node, ast.Nonlocal):
            nonlocal_names.update(node.names)
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                add_target(target)
            _collect_named_expr_names(node.value, local_names)
            return
        if isinstance(node, ast.AnnAssign):
            add_target(node.target)
            if node.value is not None:
                _collect_named_expr_names(node.value, local_names)
            return
        if isinstance(node, ast.AugAssign):
            add_target(node.target)
            _collect_named_expr_names(node.value, local_names)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            add_target(node.target)
            _collect_named_expr_names(node.iter, local_names)
            for child in node.body:
                walk(child)
            for child in node.orelse:
                walk(child)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                _collect_named_expr_names(item.context_expr, local_names)
                if item.optional_vars is not None:
                    add_target(item.optional_vars)
            for child in node.body:
                walk(child)
            return
        if isinstance(node, ast.ExceptHandler):
            if node.name:
                local_names.add(node.name)
            for child in node.body:
                walk(child)
            return
        if isinstance(node, ast.If):
            _collect_named_expr_names(node.test, local_names)
            for child in node.body:
                walk(child)
            for child in node.orelse:
                walk(child)
            return
        if isinstance(node, ast.While):
            _collect_named_expr_names(node.test, local_names)
            for child in node.body:
                walk(child)
            for child in node.orelse:
                walk(child)
            return
        try_types = (ast.Try,) + ((getattr(ast, "TryStar"),) if hasattr(ast, "TryStar") else ())
        if isinstance(node, try_types):
            for child in node.body:
                walk(child)
            for handler in node.handlers:
                walk(handler)
            for child in node.orelse:
                walk(child)
            for child in node.finalbody:
                walk(child)
            return
        if isinstance(node, ast.Expr):
            _collect_named_expr_names(node.value, local_names)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                walk(child)
            elif isinstance(child, ast.AST):
                _collect_named_expr_names(child, local_names)

    for node in nodes:
        if isinstance(node, ast.stmt):
            walk(node)
    return local_names, global_names, nonlocal_names


def _call_argument(call: ast.Call, param: str, position: int) -> tuple[ast.AST | None, bool]:
    starred = False
    for index, arg in enumerate(call.args):
        if isinstance(arg, ast.Starred):
            if index <= position:
                starred = True
            continue
        if not starred and index == position:
            return arg, False
    keyword_value = None
    keyword_seen = False
    unpacked = False
    for keyword in call.keywords:
        if keyword.arg is None:
            unpacked = True
        elif keyword.arg == param:
            keyword_value = keyword.value
            keyword_seen = True
    if keyword_seen:
        return keyword_value, starred
    if starred or unpacked:
        return None, True
    return None, False


def _check_dynamic_imports(
    tree: ast.Module,
    rel: str,
    package: str,
    importer_layer: str | None,
    errors: list[str],
    pending: list[str],
) -> None:
    try_types = (ast.Try,) + ((getattr(ast, "TryStar"),) if hasattr(ast, "TryStar") else ())

    def lookup(chain: list[dict[str, str]], name: str) -> str | None:
        for scope in chain:
            if name in scope:
                return scope[name]
        return None

    def record_pending(call: ast.Call, reason: str) -> None:
        pending.append(f"[待核] `{rel}:{call.lineno}` {reason}，未自动拒绝")

    def current_package_binding(chain: list[dict[str, str]]) -> str | None:
        value = lookup(chain, "__package__")
        if value is None:
            return package or None
        if isinstance(value, str) and value.startswith(_BINDING_PACKAGE_PREFIX):
            return value[len(_BINDING_PACKAGE_PREFIX):]
        return None

    def known_package_expr(node: ast.AST | None, chain: list[dict[str, str]]) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and node.id == "__package__":
            return current_package_binding(chain)
        return None

    def package_from_import_globals(node: ast.AST | None, chain: list[dict[str, str]]) -> str | None:
        if node is None or (isinstance(node, ast.Constant) and node.value is None):
            return current_package_binding(chain)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "globals"
            and not node.args
            and not node.keywords
            and lookup(chain, "globals") is None
        ):
            return current_package_binding(chain)
        if isinstance(node, ast.Dict):
            found = False
            package_value = None
            for key, value in zip(node.keys, node.values):
                if key is None:
                    continue
                if isinstance(key, ast.Constant) and key.value == "__package__":
                    found = True
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        package_value = value.value
                    else:
                        return None
            return package_value if found else None
        return None

    def evaluate_call(call: ast.Call, chain: list[dict[str, str]], callee: str) -> None:
        if callee == "import_module":
            name_node, name_uncertain = _call_argument(call, "name", 0)
            if name_uncertain or name_node is None:
                record_pending(call, "动态导入目标参数不明")
                return
            if not (isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)):
                record_pending(call, "动态导入目标不是字符串字面量")
                return
            name = name_node.value
            if name.startswith("."):
                package_node, package_uncertain = _call_argument(call, "package", 1)
                if package_uncertain or package_node is None:
                    record_pending(call, f"动态导入相对目标缺少明确 package（`{name}`）")
                    return
                explicit_package = known_package_expr(package_node, chain)
                if not explicit_package:
                    record_pending(call, f"动态导入相对目标 package 不明（`{name}`）")
                    return
                try:
                    resolved = importlib.util.resolve_name(name, explicit_package)
                except (ImportError, ValueError, TypeError):
                    record_pending(call, f"动态导入相对目标无法解析（`{name}`）")
                    return
            else:
                resolved = name
        else:
            name_node, name_uncertain = _call_argument(call, "name", 0)
            if name_uncertain or name_node is None:
                record_pending(call, "动态导入目标参数不明")
                return
            if not (isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)):
                record_pending(call, "动态导入目标不是字符串字面量")
                return
            name = name_node.value
            level_node, level_uncertain = _call_argument(call, "level", 4)
            if level_node is None:
                level = None if level_uncertain else 0
            elif (
                isinstance(level_node, ast.Constant)
                and isinstance(level_node.value, int)
                and not isinstance(level_node.value, bool)
            ):
                level = level_node.value
            else:
                level = None
            if level is None:
                record_pending(call, f"动态导入 level 不明（`{name}`）")
                return
            if level < 0:
                record_pending(call, f"动态导入 level 非法（`{name}`）")
                return
            if level == 0:
                if name.startswith("."):
                    record_pending(call, f"动态导入相对目标缺少明确 level（`{name}`）")
                    return
                resolved = name
            else:
                globals_node, globals_uncertain = _call_argument(call, "globals", 1)
                if globals_uncertain:
                    record_pending(call, f"动态导入 globals 不明（`{name}`）")
                    return
                import_package = package_from_import_globals(globals_node, chain)
                if not import_package:
                    record_pending(call, f"动态导入相对目标缺少明确 package（`{name}`）")
                    return
                try:
                    resolved = importlib.util.resolve_name("." * level + name, import_package)
                except (ImportError, ValueError, TypeError):
                    record_pending(call, f"动态导入相对目标无法解析（`{name}`）")
                    return

        target_layer = _layer_from_module(resolved)
        if target_layer is None or importer_layer is None:
            return
        banned = BANNED_LAYER_IMPORTS.get(importer_layer)
        if banned and target_layer in banned:
            errors.append(
                f"[动态导入违规] `{rel}:{call.lineno}` 处于 {importer_layer}/，"
                f"严禁动态导入 `{target_layer}`（解析目标 `{resolved}`）"
            )

    def record_call(call: ast.Call, chain: list[dict[str, str]]) -> None:
        func = call.func
        callee = None
        if isinstance(func, ast.Attribute) and func.attr == "import_module" and isinstance(func.value, ast.Name):
            kind = lookup(chain, func.value.id)
            if kind == _BINDING_IMPORTLIB:
                callee = "import_module"
            elif kind in (None, _BINDING_UNKNOWN, _BINDING_UNBOUND):
                record_pending(call, f"动态导入绑定不明（`{func.value.id}.import_module`）")
                return
            else:
                return
        elif isinstance(func, ast.Name):
            if func.id == "__import__":
                kind = lookup(chain, "__import__")
                if kind is None:
                    callee = "__import__"
                elif kind in (_BINDING_UNKNOWN, _BINDING_UNBOUND):
                    record_pending(call, "动态导入绑定不明（`__import__`）")
                    return
                else:
                    return
            else:
                kind = lookup(chain, func.id)
                if kind == _BINDING_IMPORT_MODULE:
                    callee = "import_module"
                elif kind == _BINDING_UNKNOWN:
                    record_pending(call, f"动态导入绑定不明（`{func.id}`）")
                    return
                elif kind == _BINDING_UNBOUND:
                    outer_kind = lookup(chain[1:], func.id) if len(chain) > 1 else None
                    if (
                        outer_kind in (_BINDING_IMPORTLIB, _BINDING_IMPORT_MODULE, _BINDING_UNKNOWN)
                        or func.id in ("import_module", "__import__")
                    ):
                        record_pending(call, f"函数局部变量未绑定（`{func.id}`）")
                    return
                elif kind is None and func.id == "import_module":
                    record_pending(call, "动态导入绑定不明（`import_module`）")
                    return
                else:
                    return
        elif (
            isinstance(func, ast.Call)
            and isinstance(func.func, ast.Name)
            and func.func.id == "getattr"
            and lookup(chain, "getattr") is None
            and len(func.args) == 2
            and not func.keywords
            and isinstance(func.args[0], ast.Name)
            and isinstance(func.args[1], ast.Constant)
            and func.args[1].value == "import_module"
        ):
            kind = lookup(chain, func.args[0].id)
            if kind == _BINDING_IMPORTLIB:
                callee = "import_module"
            elif kind in (None, _BINDING_UNKNOWN, _BINDING_UNBOUND):
                record_pending(
                    call,
                    f"动态导入绑定不明（`getattr({func.args[0].id}, 'import_module')`）",
                )
                return
            else:
                return
        if callee is None:
            return
        evaluate_call(call, chain, callee)

    def bind_assignment(scope: dict[str, str], target: ast.AST, value_node: ast.AST | None) -> None:
        _bind_target(scope, target)
        if (
            isinstance(target, ast.Name)
            and target.id == "__package__"
            and isinstance(value_node, ast.Constant)
            and isinstance(value_node.value, str)
        ):
            scope[target.id] = _BINDING_PACKAGE_PREFIX + value_node.value

    def merge_scopes(
        base_scope: dict[str, str],
        branch_scopes: list[dict[str, str]],
        outer_chain: list[dict[str, str]],
    ) -> None:
        keys: set[str] = set(base_scope)
        for branch in branch_scopes:
            keys.update(branch)
        merged = dict(base_scope)
        for key in keys:
            values = []
            for branch in branch_scopes:
                if key in branch:
                    values.append(branch[key])
                else:
                    values.append(lookup(outer_chain, key))
            first = values[0]
            if all(value == first for value in values[1:]):
                if first is None:
                    merged.pop(key, None)
                else:
                    merged[key] = first
            else:
                import_related = {
                    _BINDING_IMPORTLIB, _BINDING_IMPORT_MODULE, _BINDING_UNKNOWN,
                }
                if (
                    key in ("__import__", "import_module")
                    or any(value in import_related for value in values)
                ):
                    merged[key] = _BINDING_UNKNOWN
                else:
                    merged[key] = _BINDING_OTHER
        base_scope.clear()
        base_scope.update(merged)

    def walk_comprehension(node: ast.AST, chain: list[dict[str, str]]) -> None:
        generators = node.generators
        if not generators:
            return
        first = generators[0]
        walk_expr(first.iter, chain)
        comp_scope: dict[str, str] = {}
        comp_chain = [comp_scope] + chain
        _bind_target(comp_scope, first.target)
        for condition in first.ifs:
            walk_expr(condition, comp_chain)
        for generator in generators[1:]:
            walk_expr(generator.iter, comp_chain)
            _bind_target(comp_scope, generator.target)
            for condition in generator.ifs:
                walk_expr(condition, comp_chain)
        if isinstance(node, ast.DictComp):
            walk_expr(node.key, comp_chain)
            walk_expr(node.value, comp_chain)
        else:
            walk_expr(node.elt, comp_chain)

    def walk_expr(node: ast.AST | None, chain: list[dict[str, str]]) -> None:
        if node is None:
            return
        if isinstance(node, ast.Call):
            record_call(node, chain)
            walk_expr(node.func, chain)
            for arg in node.args:
                walk_expr(arg, chain)
            for keyword in node.keywords:
                walk_expr(keyword.value, chain)
            return
        if isinstance(node, ast.Lambda):
            for default in node.args.defaults:
                walk_expr(default, chain)
            for default in node.args.kw_defaults:
                if default is not None:
                    walk_expr(default, chain)
            lambda_scope: dict[str, str] = {}
            _bind_arguments(node.args, lambda_scope)
            walk_expr(node.body, [lambda_scope] + chain)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            walk_comprehension(node, chain)
            return
        if isinstance(node, ast.NamedExpr):
            walk_expr(node.value, chain)
            bind_assignment(chain[0], node.target, node.value)
            return
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                walk_expr(value, chain)
            return
        if isinstance(node, ast.IfExp):
            walk_expr(node.test, chain)
            walk_expr(node.body, chain)
            walk_expr(node.orelse, chain)
            return
        if isinstance(node, (ast.Name, ast.Constant)):
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                walk_expr(child, chain)
            elif isinstance(child, ast.keyword):
                walk_expr(child.value, chain)
            elif isinstance(child, ast.AST):
                for sub in ast.iter_child_nodes(child):
                    if isinstance(sub, ast.expr):
                        walk_expr(sub, chain)

    def make_function_scope(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
        scope: dict[str, str] = {}
        _bind_arguments(node.args, scope)
        local_names, global_names, nonlocal_names = _collect_local_declarations(node.body)
        for name in local_names:
            if name not in scope and name not in global_names and name not in nonlocal_names:
                scope[name] = _BINDING_UNBOUND
        return scope

    def simple_safe_value(node: ast.AST | None) -> bool:
        if node is None:
            return True
        if isinstance(node, (ast.Name, ast.Constant)):
            return True
        if isinstance(node, (ast.Tuple, ast.List)):
            return all(simple_safe_value(element) for element in node.elts)
        return False

    def statement_may_raise(node: ast.AST) -> bool:
        if isinstance(node, (ast.Pass, ast.Global, ast.Nonlocal, ast.Break, ast.Continue)):
            return False
        if isinstance(node, ast.Assign):
            return not (
                all(isinstance(target, ast.Name) for target in node.targets)
                and simple_safe_value(node.value)
            )
        if isinstance(node, ast.AnnAssign):
            return not (
                isinstance(node.target, ast.Name)
                and simple_safe_value(node.annotation)
                and simple_safe_value(node.value)
            )
        if isinstance(node, ast.Expr):
            return not simple_safe_value(node.value)
        return True

    def exec_stmt(node: ast.AST, chain: list[dict[str, str]], class_outer=None) -> None:
        if isinstance(node, ast.Import):
            _bind_import(chain[0], node)
            return
        if isinstance(node, ast.ImportFrom):
            _bind_import(chain[0], node)
            return
        if isinstance(node, ast.Assign):
            walk_expr(node.value, chain)
            for target in node.targets:
                walk_expr(target, chain)
                bind_assignment(chain[0], target, node.value)
            return
        if isinstance(node, ast.AnnAssign):
            walk_expr(node.annotation, chain)
            walk_expr(node.target, chain)
            if node.value is not None:
                walk_expr(node.value, chain)
                bind_assignment(chain[0], node.target, node.value)
            return
        if isinstance(node, ast.AugAssign):
            walk_expr(node.target, chain)
            walk_expr(node.value, chain)
            bind_assignment(chain[0], node.target, None)
            return
        if isinstance(node, ast.Delete):
            for target in node.targets:
                for name in _iter_target_names(target):
                    chain[0][name] = _BINDING_UNBOUND
                walk_expr(target, chain)
            return
        if isinstance(node, ast.Expr):
            walk_expr(node.value, chain)
            return
        if isinstance(node, ast.Return):
            walk_expr(node.value, chain)
            return
        if isinstance(node, ast.Raise):
            walk_expr(node.exc, chain)
            walk_expr(node.cause, chain)
            return
        if isinstance(node, ast.Assert):
            walk_expr(node.test, chain)
            walk_expr(node.msg, chain)
            return
        if isinstance(node, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                walk_expr(decorator, chain)
            for default in node.args.defaults:
                walk_expr(default, chain)
            for default in node.args.kw_defaults:
                if default is not None:
                    walk_expr(default, chain)
            chain[0][node.name] = _BINDING_OTHER
            function_scope = make_function_scope(node)
            parent_chain = class_outer if class_outer is not None else chain
            exec_block(node.body, [function_scope] + parent_chain, class_outer=None)
            return
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                walk_expr(base, chain)
            for keyword in node.keywords:
                walk_expr(keyword.value, chain)
            for decorator in node.decorator_list:
                walk_expr(decorator, chain)
            class_scope: dict[str, str] = {}
            exec_block(node.body, [class_scope] + chain, class_outer=chain)
            chain[0][node.name] = _BINDING_OTHER
            return
        if isinstance(node, ast.If):
            walk_expr(node.test, chain)
            base_scope = chain[0]
            then_scope = dict(base_scope)
            else_scope = dict(base_scope)
            exec_block(node.body, [then_scope] + chain[1:], class_outer=class_outer)
            exec_block(node.orelse, [else_scope] + chain[1:], class_outer=class_outer)
            merge_scopes(base_scope, [then_scope, else_scope], chain[1:])
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            walk_expr(node.iter, chain)
            base_scope = chain[0]
            before_scope = dict(base_scope)
            loop_scope = dict(base_scope)
            _bind_target(loop_scope, node.target)
            loop_chain = [loop_scope] + chain[1:]
            exec_block(node.body, loop_chain, class_outer=class_outer)
            exec_block(node.orelse, loop_chain, class_outer=class_outer)
            merge_scopes(base_scope, [before_scope, loop_scope], chain[1:])
            return
        if isinstance(node, ast.While):
            walk_expr(node.test, chain)
            base_scope = chain[0]
            before_scope = dict(base_scope)
            loop_scope = dict(base_scope)
            loop_chain = [loop_scope] + chain[1:]
            exec_block(node.body, loop_chain, class_outer=class_outer)
            exec_block(node.orelse, loop_chain, class_outer=class_outer)
            merge_scopes(base_scope, [before_scope, loop_scope], chain[1:])
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                walk_expr(item.context_expr, chain)
                if item.optional_vars is not None:
                    bind_assignment(chain[0], item.optional_vars, None)
            exec_block(node.body, chain, class_outer=class_outer)
            return
        if isinstance(node, try_types):
            base_scope = chain[0]
            before_scope = dict(base_scope)
            try_scope = dict(base_scope)
            try_chain = [try_scope] + chain[1:]
            exception_entries: list[dict[str, str]] = []
            normal_reachable = True
            for statement in node.body:
                if not normal_reachable:
                    break
                if statement_may_raise(statement):
                    exception_entries.append(dict(try_scope))
                exec_stmt(statement, try_chain, class_outer=class_outer)
                if isinstance(statement, ast.Raise):
                    normal_reachable = False
            if exception_entries:
                handler_entry = dict(exception_entries[0])
                merge_scopes(handler_entry, exception_entries, chain[1:])
            else:
                handler_entry = dict(try_scope)
            branches = [try_scope] if normal_reachable else []
            for handler in node.handlers:
                handler_scope = dict(handler_entry)
                handler_chain = [handler_scope] + chain[1:]
                if handler.name:
                    handler_scope[handler.name] = _BINDING_OTHER
                exec_block(handler.body, handler_chain, class_outer=class_outer)
                branches.append(handler_scope)
            if node.orelse and normal_reachable:
                exec_block(node.orelse, try_chain, class_outer=class_outer)
            if not node.handlers:
                if normal_reachable:
                    branches.append(before_scope)
                else:
                    branches = [before_scope]
            elif not branches:
                branches.append(before_scope)
            merge_scopes(base_scope, branches, chain[1:])
            if node.finalbody:
                exec_block(node.finalbody, chain, class_outer=class_outer)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                exec_stmt(child, chain, class_outer=class_outer)
            elif isinstance(child, ast.expr):
                walk_expr(child, chain)

    def exec_block(statements, chain: list[dict[str, str]], class_outer=None) -> None:
        for statement in statements:
            exec_stmt(statement, chain, class_outer=class_outer)

    module_scope: dict[str, str] = {}
    exec_block(tree.body, [module_scope])


def check_imports_and_placeholders(root: Path, code_files: list[Path]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    pending: list[str] = []

    for p in code_files:
        rel = p.relative_to(root).as_posix()
        parts = p.relative_to(root).parts
        layer = parts[1] if len(parts) > 2 and parts[0] == PACKAGE_DIR else None
        package = ".".join(rel.split("/")[:-1])
        text = p.read_text(encoding="utf-8", errors="replace")
        # __init__.py 必须参与依赖检查，但豁免偷懒注释与假实现检查。
        is_init = p.name == "__init__.py"

        if not is_init:
            for lineno, line in enumerate(text.splitlines(), start=1):
                for pat in LAZY_COMMENT_PATTERNS:
                    if pat.search(line):
                        errors.append(f"[偷懒占位] `{rel}:{lineno}` 命中禁止标记 `{pat.pattern}`")

        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            errors.append(f"[语法错误] `{rel}:{exc.lineno}` {exc.msg}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                banned = BANNED_LAYER_IMPORTS.get(layer) if layer else None
                if banned:
                    seen: set[tuple[str, str]] = set()
                    for target in _import_targets(node, package):
                        target_layer = _layer_from_module(target)
                        if target_layer in banned and (target_layer, target) not in seen:
                            seen.add((target_layer, target))
                            errors.append(
                                f"[依赖违规] `{rel}:{node.lineno}` 处于 {layer}/，"
                                f"严禁导入 `{target_layer}`（解析目标 `{target}`）"
                            )
            if not is_init and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _is_placeholder_function(node):
                    errors.append(
                        f"[假实现] `{rel}:{node.lineno}` 函数 `{node.name}` 仅有占位符，未写完实现"
                    )

        _check_dynamic_imports(tree, rel, package, layer, errors, pending)
    return errors, pending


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
    parser.add_argument("--new-only", action="store_true", help="过渡模式：仅查新架构目录（当前等价默认）")
    parser.add_argument("--skip-tests", action="store_true", help="跳过 pytest，仅检查代码宪法")
    args = parser.parse_args()

    root = args.root.resolve()
    code_files = iter_python_files(root)

    errors: list[str] = []
    errors.extend(check_guardrail_integrity())
    errors.extend(check_forbidden_items(root))
    errors.extend(check_legacy_layout(root))
    errors.extend(check_structure_and_lines(root, code_files))
    import_errors, pending = check_imports_and_placeholders(root, code_files)
    errors.extend(import_errors)

    mode_label = "--new-only 过渡模式（仅查新架构）" if args.new_only else "默认模式（Stage A 过渡期）"
    print(f"=== Amazon Cortex v2 宪法门禁检查 [{mode_label}] ({root}) ===")
    print(f"已扫描核心代码文件：{len(code_files)} 个（含 __init__.py）")

    if pending:
        print(f"\n提示：以下动态导入项未自动拒绝，需人工复核（共 {len(pending)} 项）：")
        for note in pending:
            print(f"  {note}")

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
