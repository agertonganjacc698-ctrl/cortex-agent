"""权限规则：~/.cortex/permissions.json，对标 Claude Code 的 allow / ask / deny。

    {"deny": ["run_command(git push*)", "ops:mail.*"],
     "ask":  ["run_command(npm publish*)", "mcp:sorftime.*"],
     "allow": ["run_command(npm test*)", "write_file(docs/*)"]}

写法：``工具名`` 或 ``工具名(参数通配)``；板块能力写 ``ops:能力名``，MCP 写
``mcp:服务器.工具``。名字和参数都支持 * 通配。

优先级 deny > ask > allow。没有文件时完全不介入，行为与以前一致。
``allow`` 只免去普通审批，**免不掉**板块能力的对外动作（那道闸在 ops 服务端）。

带路径的工具，``allow`` 要求**每个路径**（主 ``path`` 和每个 op 的 ``path``）都过：
规范化后的写法与解析后的真实位置都要命中规则，含 ``..`` 的路径一律不放行。
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from pathlib import Path
from typing import Any

from . import config

_RULE = re.compile(r"^([^()]+?)(?:\((.*)\))?$", re.S)
_cache: tuple[float, dict[str, list[tuple[str, str]]]] | None = None


def rules_file() -> Path:
    return config.CORTEX_DIR / "permissions.json"


def _load() -> dict[str, list[tuple[str, str]]]:
    global _cache
    p = rules_file()
    try:
        mtime = p.stat().st_mtime
    except OSError:
        _cache = None
        return {}
    if _cache and _cache[0] == mtime:
        return _cache[1]
    out: dict[str, list[tuple[str, str]]] = {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # 文件坏了：宁可全部要问，也不能当成"没有规则"—— 用户写的 deny 会悄悄失效
        out = {"ask": [("*", "")]}
        _cache = (mtime, out)
        return out
    for kind in ("deny", "ask", "allow"):
        for r in (raw.get(kind) if isinstance(raw, dict) else None) or []:
            m = _RULE.match(str(r).strip())
            if m:
                out.setdefault(kind, []).append((m.group(1).strip(), (m.group(2) or "").strip()))
    _cache = (mtime, out)
    return out


def identify(tool: str, args: dict[str, Any], workspace: str = "") -> tuple[str, list[str]]:
    """(规则里的名字, 参数候选)。复合命令拆成每一段，**任何一段命中都算**。"""
    a = args or {}
    if tool == "klieop_ops_call_tool":
        return f"ops:{a.get('name') or ''}", [""]
    if tool == "mcp_call_tool":
        return f"mcp:{a.get('server') or ''}.{a.get('tool') or ''}", [""]
    if tool == "run_command":
        cmd = re.sub(r"[ \t]+", " ", str(a.get("command") or "")).strip()
        parts = [p.strip() for p in re.split(r"&&|\|\||[;|&\n]", cmd) if p.strip()]
        return tool, [cmd, *[p for p in parts if p != cmd]]
    if tool == "web_fetch":
        return tool, [str(a.get("url") or "")]
    paths = _paths(a)
    cands = []
    for p in paths:
        full = p if Path(p).is_absolute() else str(Path(workspace or ".") / p)
        cands.append(p)
        try:
            cands.append(str(Path(full).expanduser().resolve()))
        except (OSError, RuntimeError, ValueError):
            pass
    return tool, cands or [""]


def _hit(rules: list[tuple[str, str]], name: str, cands: list[str], every: bool) -> bool:
    for pat, arg in rules:
        if not fnmatch.fnmatchcase(name, pat):
            continue
        if not arg:
            return True
        test = [fnmatch.fnmatchcase(c, arg) for c in cands]
        if (all(test) if every else any(test)):
            return True
    return False


def _paths(args: dict[str, Any]) -> list[str]:
    """一次调用里所有会落盘的路径：主 path + 每个 op 的 path。"""
    a = args or {}
    raw = [str(a.get("path") or "")] + [str(o.get("path") or "") for o in a.get("ops") or [] if isinstance(o, dict)]
    return [p for p in raw if p]


def _forms(s: str) -> list[str]:
    """原样与 posix 分隔符两种写法（Windows 上用户习惯写 /）。"""
    out = [s]
    posix = Path(s).as_posix()
    if posix not in out:
        out.append(posix)
    return out


def _match_allow(rules: list[tuple[str, str]], name: str, cand: str, workspace: str) -> bool:
    if any(_hit(rules, name, [f], every=True) for f in _forms(cand)):
        return True
    if not Path(cand).is_absolute():
        return False
    # 相对规则（如 docs/*）对绝对路径：换成相对工作区的写法再试一次
    try:
        rel = str(Path(cand).relative_to(Path(workspace or ".").expanduser().resolve()))
    except (OSError, ValueError):
        return False
    return any(_hit(rules, name, [f], every=True) for f in _forms(rel))


def _allow_path(rules: list[tuple[str, str]], name: str, p: str, workspace: str) -> bool:
    """单个路径：规范化后的写法与解析后的真实位置都必须命中 allow。

    含 ``..`` 的路径一律不放行（``allow`` 的 ``*`` 会匹配 ``/``，``docs/*`` 挡不住
    ``docs/../../etc/passwd``），先由调用方自己规范化。
    """
    if ".." in Path(p).parts:
        return False
    full = p if Path(p).is_absolute() else str(Path(workspace or ".") / p)
    try:
        resolved = str(Path(full).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        # ValueError：含 NUL 等非法路径；一律不 allow（回退人工审批），绝不抛异常穿透。
        return False
    return (_match_allow(rules, name, os.path.normpath(p), workspace)
            and _match_allow(rules, name, resolved, workspace))


def decide(tool: str, args: dict[str, Any], workspace: str = "") -> str:
    """deny / ask / allow / ''（没有规则管它）。"""
    rules = _load()
    if not rules:
        return ""
    name, cands = identify(tool, args, workspace)
    if _hit(rules.get("deny") or [], name, cands, every=False):
        return "deny"
    if _hit(rules.get("ask") or [], name, cands, every=False):
        return "ask"
    allow = rules.get("allow") or []
    if tool == "run_command":
        # 放行要求**每一段**都被允许：`npm test && rm -rf x` 不能因为前半段就放行
        parts = cands[1:] or cands
        if re.search(r"\$\(|`|[<>]", cands[0]) or not parts:
            return ""
        return "allow" if all(_hit(allow, name, [p], every=True) for p in parts) else ""
    paths = _paths(args or {})
    if paths:
        # 每个路径都要过：多 op 的 code_apply_patch 不能只看第一个路径
        return "allow" if all(_allow_path(allow, name, p, workspace) for p in paths) else ""
    if cands and all(_hit(allow, name, [c], every=True) for c in cands[:1]):
        return "allow"
    return ""
