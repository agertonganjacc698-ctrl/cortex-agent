"""工具按需加载：常用的一直挂着，其余只在用到时才挂。

59 个工具的定义约 8500 token，每一步都重发一遍。工作台里的一次对话通常只用到其中
七八个，其余既费钱又让模型在相近的工具之间选错。

* 只在嵌入 KLIEOP 时启用；命令行照旧全量（`defer_tools` 设置可改）。
* 载入过的**跟着会话走**，下一轮直接挂上 —— 工具表是缓存前缀的一部分，反复增减
  会让缓存一直失效。
* 没挂上的工具模型照样能按名字调用（派发不看挂没挂），所以这里不会"少了能力"。
"""
from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from . import config

#: 常驻。判据：工作台对话里高频，或者漏了会改变行为（记忆、提问、汇报）。
CORE = frozenset({
    "klieop_ops_list_tools", "klieop_ops_call_tool", "klieop_ops_read_result",
    "knowledge_search", "web_search", "web_fetch",
    "read_file", "list_dir", "grep", "write_file", "edit_file", "run_command", "run_script",
    "memory_search", "memory_write", "core_memory_edit",
    "skill_search", "skill_view", "dispatch_subagent", "ask_user_question",
    "todo_write", "progress_update", "tool_search", "mcp_list_tools", "mcp_call_tool",
})

_MAX_SESSIONS = 500
_lock = threading.Lock()
_loaded: "OrderedDict[str, list[str]]" = OrderedDict()

_restricted_lock = threading.Lock()
_restricted: "OrderedDict[str, _Restricted]" = OrderedDict()
_STALE = "当前工具范围受限，不能继续使用旧上下文。"

SCHEMA: dict[str, Any] = {"type": "function", "function": {
    "name": "tool_search",
    "description": "按需载入更多工具。当前没挂出来的还有：代码检索与补丁、测试、后台命令、图片识别、"
                   "Listing/评论/主图审计、账户诊断与巡检、情景记忆、长任务、技能编写，以及各 MCP 服务器的工具等。"
                   "用一两个词描述要做的事，命中的工具会立刻挂上，下一步就能直接调用。",
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string", "description": "要做的事或工具名，如「跑测试」「图片识字」"}},
        "required": ["query"]}}}


@dataclass(eq=False)
class _Restricted:
    session_id: str
    scope: str
    task_id: str
    workspace: str
    allowed: frozenset[str]
    cacheable: bool
    names: list[str]
    live: bool = True


def _identity(ctx: Any) -> tuple[str, str, str, str, bool]:
    raw_sid = getattr(ctx, "session_id", "")
    raw_scope = getattr(ctx, "authorized_scope", None)
    raw_task = getattr(ctx, "task_id", "")
    raw_ws = getattr(ctx, "workspace", "")
    ok = (isinstance(raw_sid, str) and isinstance(raw_task, str) and isinstance(raw_ws, str)
          and (raw_scope is None or isinstance(raw_scope, str)))
    sid = raw_sid if isinstance(raw_sid, str) else ""
    scope = raw_scope if isinstance(raw_scope, str) else ""
    sid = sid if sid.strip() else ""
    scope = scope if scope.strip() else ""
    return (sid, scope,
            raw_task if isinstance(raw_task, str) else "",
            raw_ws if isinstance(raw_ws, str) else "",
            ok)


def _as_allowed(raw: Any) -> frozenset[str]:
    return frozenset(n for n in raw if isinstance(n, str)) if isinstance(raw, (set, frozenset)) else frozenset()


def _intersect(catalog_raw: Any, allowed_raw: Any) -> frozenset[str]:
    if isinstance(catalog_raw, frozenset) and isinstance(allowed_raw, (set, frozenset)):
        return _as_allowed(allowed_raw) & _as_allowed(catalog_raw)
    return frozenset()


def _name(t: dict[str, Any]) -> str:
    return str((t.get("function") or {}).get("name") or "")


def enabled(embedded: bool) -> bool:
    val = config.get_setting("defer_tools", None)
    if val is None:
        return embedded
    return str(val).strip().lower() not in ("0", "false", "off", "no", "")


def remembered(session_id: str) -> list[str]:
    with _lock:
        return list(_loaded.get(session_id or "", []))


def _remember(session_id: str, names: list[str]) -> None:
    if not session_id:
        return
    with _lock:
        have = _loaded.setdefault(session_id, [])
        have.extend(n for n in names if n not in have)
        _loaded.move_to_end(session_id)
        while len(_loaded) > _MAX_SESSIONS:
            _loaded.popitem(last=False)


def initial(all_tools: list[dict[str, Any]], session_id: str, *, light: bool = False) -> list[dict[str, Any]]:
    """这一轮开头挂哪些。顺序固定（常驻按原顺序，其后按载入先后），前缀才稳定。

    light：能自己规划的模型不挂 progress_update。评测里一个跨板块任务它自己调了 8 次
    阶段汇报，每次都是一次完整往返，而进展它在正文里本来就在说。
    """
    if light:
        all_tools = [t for t in all_tools if _name(t) != "progress_update"]
    by_name = {_name(t): t for t in all_tools}
    out = [t for t in all_tools if _name(t) in CORE and _name(t) != "tool_search"]
    out += [by_name[n] for n in remembered(session_id) if n in by_name and n not in CORE]
    return out + [SCHEMA]


def _restricted_schema() -> dict[str, Any]:
    """受限目录的 tool_search：不暴露任何未授权工具的名字或类别。"""
    return {"type": "function", "function": {
        "name": "tool_search",
        "description": "按需载入本轮已获授权的工具。用一两个词描述要做的事，命中的已授权工具会立刻挂上，下一步就能直接调用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "要做的事或工具名"}},
            "required": ["query"]}}}


def restricted_scope(ctx: Any) -> tuple[frozenset[str] | None, str | None]:
    """当前有效授权集；None 表示未受限的独立 CLI 旧路径。"""
    catalog_raw = getattr(ctx, "trusted_tool_catalog", None)
    allowed_raw = getattr(ctx, "allowed_tools", None)
    state = getattr(ctx, "_sc16_restricted", None)
    if state is not None:
        if not isinstance(state, _Restricted) or not state.live:
            return frozenset(), _STALE
        sid, scope, task, workspace, ident_ok = _identity(ctx)
        if (not ident_ok or (sid, scope, task, workspace)
                != (state.session_id, state.scope, state.task_id, state.workspace)):
            return frozenset(), _STALE
        if state.session_id:
            with _restricted_lock:
                if _restricted.get(state.session_id) is not state:
                    return frozenset(), _STALE
        effective = _intersect(catalog_raw, allowed_raw) & state.allowed
        if effective != state.allowed and state.names:
            with _restricted_lock:
                if not state.session_id or _restricted.get(state.session_id) is state:
                    state.names.clear()
        return effective, None
    if catalog_raw is None:
        if allowed_raw is None:
            return None, None
        return _as_allowed(allowed_raw), None
    allowed = _intersect(catalog_raw, allowed_raw)
    if isinstance(catalog_raw, frozenset):
        sid, _scope, _task, _workspace, ident_ok = _identity(ctx)
        if ident_ok and sid.strip():
            with _restricted_lock:
                current = _restricted.get(sid)
            if current is not None:
                return frozenset(), _STALE
    return allowed, None


def invalidate_restricted(target: Any = None) -> None:
    """让受限目录状态失效；每个非发现轮都应调用。不触碰 CLI 的 remembered()。"""
    if target is None:
        with _restricted_lock:
            for state in _restricted.values():
                state.live = False
            _restricted.clear()
        return
    if isinstance(target, str):
        with _restricted_lock:
            state = _restricted.pop(target, None)
            if state is not None:
                state.live = False
        return
    target_state = getattr(target, "_sc16_restricted", None)
    if isinstance(target_state, _Restricted):
        target_state.live = False
    raw_sid = getattr(target, "session_id", "")
    sid = raw_sid if isinstance(raw_sid, str) else ""
    if isinstance(target_state, _Restricted) and target_state.session_id:
        sid = target_state.session_id
    if not sid:
        return
    with _restricted_lock:
        current = _restricted.get(sid)
        if current is not None and (target_state is None or current is target_state):
            _restricted.pop(sid, None)
            current.live = False


def _remember_restricted(ctx: Any, names: list[str], allowed: frozenset[str]) -> None:
    state = getattr(ctx, "_sc16_restricted", None)
    if (not isinstance(state, _Restricted) or not state.live
            or not state.cacheable or not state.session_id):
        return
    clean = [n for n in names
             if isinstance(n, str) and n in allowed and n != "tool_search" and n not in CORE]
    if not clean:
        return
    with _restricted_lock:
        if _restricted.get(state.session_id) is not state:
            return
        for n in clean:
            if n not in state.names:
                state.names.append(n)
        _restricted.move_to_end(state.session_id)


def _legacy_restricted(all_tools: list[dict[str, Any]], allowed: Any) -> list[dict[str, Any]]:
    names = (frozenset(n for n in allowed if isinstance(n, str) and not n.startswith("mcp__"))
             if isinstance(allowed, (set, frozenset)) else frozenset())
    out = [t for t in all_tools
           if _name(t) in CORE and _name(t) in names and _name(t) != "tool_search"]
    if "tool_search" in names:
        out.append(_restricted_schema())
    return out


def restricted_initial(all_tools: list[dict[str, Any]], allowed: frozenset[str],
                       ctx: Any = None) -> list[dict[str, Any]]:
    """显式可信受限目录的首轮：常驻交集 + 可还原的已发现工具 + 受限 tool_search。"""
    if ctx is None:
        return _legacy_restricted(all_tools, allowed)

    catalog_raw = getattr(ctx, "trusted_tool_catalog", None)
    sid, scope, task, workspace, ident_ok = _identity(ctx)
    if not isinstance(catalog_raw, frozenset):
        if sid.strip():
            invalidate_restricted(sid)
        ctx.allowed_tools = frozenset()
        return []

    effective = _intersect(catalog_raw, getattr(ctx, "allowed_tools", None))
    if isinstance(allowed, (set, frozenset)):
        effective &= _as_allowed(allowed)
    elif allowed is not None:
        effective = frozenset()
    cacheable = ident_ok and bool(sid.strip()) and bool(scope.strip())
    cached_names: list[str] = []
    if sid.strip():
        with _restricted_lock:
            current = _restricted.get(sid)
            same = (current is not None and cacheable and current.live and current.cacheable
                    and current.scope == scope and current.task_id == task
                    and current.workspace == workspace and current.allowed == effective)
            if same:
                state = current
                _restricted.move_to_end(sid)
                cached_names = list(state.names)
            else:
                if current is not None:
                    current.live = False
                state = _Restricted(sid, scope, task, workspace, effective, cacheable, [])
                _restricted[sid] = state
                _restricted.move_to_end(sid)
                while len(_restricted) > _MAX_SESSIONS:
                    _k, old = _restricted.popitem(last=False)
                    old.live = False
        ctx._sc16_restricted = state
    else:
        state = _Restricted("", scope, task, workspace, effective, False, [])
        ctx._sc16_restricted = state

    out = [t for t in all_tools
           if _name(t) in CORE and _name(t) in effective and _name(t) != "tool_search"]
    seen = {_name(t) for t in out}
    by_name = {_name(t): t for t in all_tools}
    servers: dict[str, Any] | None = None
    rows_cache: dict[str, Any] = {}
    for n in cached_names:
        if not isinstance(n, str) or not n or n in seen or n == "tool_search" or n not in effective:
            continue
        if n.startswith("mcp__"):
            if servers is None:
                servers = _configured_mcp_servers()
            resolved = _resolve_authorized_mcp_alias(n, effective, servers=servers, rows_cache=rows_cache)
            if resolved is None:
                continue
            server, _tool, row = resolved
            out.append(_schema_from_mcp_row(n, server, row))
            seen.add(n)
        else:
            t = by_name.get(n)
            if t is not None and n not in CORE:
                out.append(t)
                seen.add(n)
    if "tool_search" in effective and "tool_search" not in seen:
        out.append(_restricted_schema())
    return out


_CJK = re.compile(r"[一-鿿]+")


def _terms(q: str) -> list[str]:
    q = (q or "").lower()
    out = re.findall(r"[a-z0-9_]+", q)
    for run in _CJK.findall(q):
        out += [run] if len(run) < 2 else [run[i:i + 2] for i in range(len(run) - 1)]
    return list(dict.fromkeys(out))


_MCP_NAME = re.compile(r"[^A-Za-z0-9_-]")
_mcp_names: dict[str, tuple[str, str]] = {}


def _canonical_mcp_name(server: str, tool: str) -> str:
    n = f"mcp__{_MCP_NAME.sub('_', server)}__{_MCP_NAME.sub('_', tool)}"
    if len(n) > 64:
        n = n[:55] + "_" + hashlib.sha1(f"{server}|{tool}".encode()).hexdigest()[:8]
    return n


def mcp_name(server: str, tool: str) -> str:
    """MCP 工具的一等名字：``mcp__服务器__工具``（各家接口只认 64 位以内的字母数字下划线）。"""
    n = _canonical_mcp_name(server, tool)
    _mcp_names[n] = (server, tool)
    return n


def split_mcp(name: str) -> tuple[str, str]:
    """一等名字 → (服务器, 工具)。进程重启后表是空的，按配置里的服务器名反推。"""
    if name in _mcp_names:
        return _mcp_names[name]
    body = name[len("mcp__"):]
    for server in sorted(config.load_mcp().get("mcpServers", {}), key=len, reverse=True):
        prefix = _MCP_NAME.sub("_", server) + "__"
        if body.startswith(prefix):
            return server, body[len(prefix):]
    return body.split("__", 1)[0], body.split("__", 1)[-1]


def _configured_mcp_servers() -> dict[str, Any]:
    try:
        cfg = config.load_mcp()
        servers = cfg.get("mcpServers", {}) if isinstance(cfg, dict) else {}
    except Exception:
        servers = {}
    if not isinstance(servers, dict):
        return {}
    return {s: v for s, v in servers.items()
            if isinstance(s, str) and s and s == s.strip()}


def _mcp_server_candidates(alias: str, servers: dict[str, Any]) -> list[str]:
    if not isinstance(alias, str) or not alias.startswith("mcp__"):
        return []
    out = []
    for server in servers:
        full = f"mcp__{_MCP_NAME.sub('_', server)}__"
        if alias.startswith(full) or (
                len(alias) == 64 and alias[55:56] == "_" and full.startswith(alias[:55])):
            out.append(server)
    return list(dict.fromkeys(out))


def _resolve_authorized_mcp_alias(alias: str, allowed: frozenset[str], *,
                                  servers: dict[str, Any] | None = None,
                                  rows_cache: dict[str, Any] | None = None) -> tuple[str, str, dict[str, Any]] | None:
    if not isinstance(alias, str) or not alias.startswith("mcp__") or alias != alias.strip():
        return None
    if "mcp_call_tool" not in allowed or alias not in allowed:
        return None
    servers = _configured_mcp_servers() if servers is None else servers
    cands = _mcp_server_candidates(alias, servers)
    if len(cands) != 1:
        return None
    server = cands[0]
    if rows_cache is not None and server in rows_cache:
        rows = rows_cache[server]
    else:
        from . import tools_general
        try:
            rows, err = tools_general._mcp_tools(server)
        except Exception:
            rows, err = None, "error"
        rows = list(rows) if not err and isinstance(rows, (list, tuple)) else None
        if rows_cache is not None:
            rows_cache[server] = rows
    if rows is None:
        return None
    matches: dict[str, dict[str, Any]] = {}
    for row in rows:
        tname = row.get("name") if isinstance(row, dict) else None
        if (isinstance(tname, str) and tname and tname == tname.strip()
                and _canonical_mcp_name(server, tname) == alias):
            matches[tname] = row
    if len(matches) != 1:
        return None
    tname, row = next(iter(matches.items()))
    return server, tname, row


def _schema_from_mcp_row(alias: str, server: str, row: dict[str, Any]) -> dict[str, Any]:
    params = row.get("inputSchema") or {}
    if not isinstance(params, dict) or params.get("type") != "object":
        params = {"type": "object", "properties": {}}
    return {"type": "function", "function": {
        "name": alias,
        "description": f"[{server}] {' '.join(str(row.get('description') or '').split())[:500]}",
        "parameters": {k: v for k, v in params.items()
                       if isinstance(k, str) and not k.startswith("$")}}}


def prepare_restricted_mcp_call(name: Any, args: Any,
                                allowed: Any) -> tuple[str, str, dict[str, Any], bool] | None:
    """受限上下文规范化并预检 MCP 动作；generic 暂不加载服务器，待规则放行后再核目录。"""
    if not isinstance(allowed, (set, frozenset)) or "mcp_call_tool" not in allowed:
        return None
    if not isinstance(name, str):
        return None
    if name.startswith("mcp__"):
        if name not in allowed or (args is not None and not isinstance(args, dict)):
            return None
        resolved = _resolve_authorized_mcp_alias(name, allowed)
        if resolved is None:
            return None
        server, tool, _row = resolved
        return server, tool, {"server": server, "tool": tool, "arguments": args or {}}, False
    if name == "mcp_call_tool":
        if not isinstance(args, dict):
            return None
        server, tool = args.get("server"), args.get("tool")
        if not isinstance(server, str) or not isinstance(tool, str):
            return None
        if not server or not tool or server != server.strip() or tool != tool.strip():
            return None
        servers = _configured_mcp_servers()
        if server not in servers:
            return None
        alias = _canonical_mcp_name(server, tool)
        if alias not in allowed:
            return None
        cands = _mcp_server_candidates(alias, servers)
        if len(cands) != 1 or cands[0] != server:
            return None
        return server, tool, {"server": server, "tool": tool,
                              "arguments": args.get("arguments", {})}, True
    return None


def verify_restricted_mcp_call(server: str, tool: str, allowed: Any) -> bool:
    """规则放行后核实配置与真实目录中的最终动作。"""
    if not isinstance(allowed, (set, frozenset)) or "mcp_call_tool" not in allowed:
        return False
    alias = _canonical_mcp_name(server, tool)
    if alias not in allowed:
        return False
    servers = _configured_mcp_servers()
    if server not in servers:
        return False
    resolved = _resolve_authorized_mcp_alias(alias, allowed, servers=servers)
    return resolved is not None and resolved[0] == server and resolved[1] == tool


def restricted_mcp_list_tools(args: Any, ctx: Any) -> str:
    """受限 mcp_list_tools：只列成对授权且可确认的 MCP 工具，保留 server/query 过滤。"""
    allowed, err = restricted_scope(ctx)
    if err or allowed is None:
        raise ValueError("当前工具范围受限，不能列出 MCP 目录。")
    if "mcp_call_tool" not in allowed:
        return "当前授权范围内没有可用的 MCP 工具。"
    payload = args if isinstance(args, dict) else {}
    req_server = payload.get("server")
    if req_server is not None and not isinstance(req_server, str):
        raise ValueError("server 参数无效。")
    query = str(payload.get("query") or "").strip().lower()
    aliases = sorted(n for n in allowed if isinstance(n, str) and n.startswith("mcp__"))
    if not aliases:
        return "当前授权范围内没有可用的 MCP 工具。"
    servers = _configured_mcp_servers()
    picks: list[tuple[str, str]] = []
    for alias in aliases:
        cands = _mcp_server_candidates(alias, servers)
        if len(cands) != 1:
            raise ValueError("当前 MCP 授权无法确定，已拒绝列出。")
        if req_server is None or cands[0] == req_server:
            picks.append((alias, cands[0]))
    if not picks:
        return "当前授权范围内没有可用的 MCP 工具。"
    rows_cache: dict[str, Any] = {}
    lines: list[str] = []
    for alias, _server in picks:
        resolved = _resolve_authorized_mcp_alias(alias, allowed, servers=servers, rows_cache=rows_cache)
        if resolved is None:
            raise ValueError("当前 MCP 授权无法确定，已拒绝列出。")
        server, tool, row = resolved
        desc = " ".join(str(row.get("description") or "").split())
        if query and not (query in tool.lower() or query in alias.lower() or query in desc.lower()):
            continue
        lines.append(f"- {alias}（{server}.{tool}）" + (f"：{desc[:160]}" if desc else ""))
    if not lines:
        return "当前授权范围内没有可用的 MCP 工具。"
    return "已授权的 MCP 工具：\n" + "\n".join(lines)


def _mcp_score(terms: list[str], name: str, desc: str, server: str) -> int:
    server = server.lower()
    return sum(4 if w in name or w == server else (1 if w in desc else 0) for w in terms)


def _mcp_matches(terms: list[str]) -> list[tuple[int, dict[str, Any]]]:
    """匹配 MCP 工具。只看**已经列过的**服务器（目录有缓存）；没列过的现列一次，连不上就跳过。"""
    from . import tools_general
    out = []
    for server in config.load_mcp().get("mcpServers", {}):
        rows, err = tools_general._mcp_tools(server)
        if err:
            continue
        for t in rows:
            n, d = str(t.get("name")).lower(), str(t.get("description") or "").lower()
            sc = _mcp_score(terms, n, d, server)
            if sc:
                out.append((sc, _schema_from_mcp_row(mcp_name(server, str(t["name"])), server, t)))
    return out


def search(args: dict[str, Any], ctx: Any) -> str:
    from .agent_tools import TOOL_SCHEMAS
    query = str((args or {}).get("query") or "").strip() if isinstance(args, dict) else ""
    terms = _terms(query)
    if not terms:
        return "query 为空：说说要做什么。"
    catalog_raw = getattr(ctx, "trusted_tool_catalog", None)
    allowed_raw = getattr(ctx, "allowed_tools", None)
    state = getattr(ctx, "_sc16_restricted", None)
    if state is None and catalog_raw is None and allowed_raw is None:
        restricted = False
        allowed: frozenset[str] = frozenset()
    else:
        if not isinstance(catalog_raw, frozenset):
            return "当前工具范围受限，不能使用 tool_search 扩展工具。"
        allowed, err = restricted_scope(ctx)
        if err or allowed is None or "tool_search" not in allowed:
            return "当前工具范围受限，不能使用 tool_search 扩展工具。"
        restricted = True
    live = getattr(ctx, "live_tools", None)
    if restricted:
        pool = [t for t in TOOL_SCHEMAS
                if _name(t) in allowed and not _name(t).startswith("mcp__")]
        have = ({_name(t) for t in live if isinstance(t, dict) and _name(t) in allowed}
                if isinstance(live, list) else set())
    else:
        pool = TOOL_SCHEMAS
        have = ({_name(t) for t in live if isinstance(t, dict)}
                if isinstance(live, list) else {_name(t) for t in TOOL_SCHEMAS})
    scored = []
    for t in pool:
        n = _name(t)
        if not n or n in have or n == "tool_search":
            continue
        desc = str(t["function"].get("description") or "").lower()
        sc = sum(4 if w in n.lower() else (1 if w in desc else 0) for w in terms)
        if sc:
            scored.append((sc, n, t))
    if restricted:
        if "mcp_call_tool" in allowed:
            servers = _configured_mcp_servers()
            rows_cache: dict[str, Any] = {}
            for alias in sorted(n for n in allowed if isinstance(n, str) and n.startswith("mcp__")):
                if alias in have:
                    continue
                resolved = _resolve_authorized_mcp_alias(alias, allowed, servers=servers, rows_cache=rows_cache)
                if resolved is None:
                    continue
                server, tname, row = resolved
                desc = str(row.get("description") or "").lower()
                sc = _mcp_score(terms, f"{tname.lower()} {alias.lower()}", desc, server)
                if sc:
                    scored.append((sc, alias, _schema_from_mcp_row(alias, server, row)))
    else:
        for sc, t in _mcp_matches(terms):
            n = _name(t)
            if n not in have:
                scored.append((sc, n, t))
    scored.sort(key=lambda x: (-x[0], x[1]))
    top = [x for x in scored[:5] if x[0] * 2 >= scored[0][0]] if scored else []
    if not top:
        already = [n for n in have if any(w in n.lower() for w in terms)]
        if restricted:
            return ("没有匹配的已授权工具。"
                    + (f"已经挂着的相关工具：{'、'.join(sorted(already))}。" if already else ""))
        return ("没有匹配的工具。" + (f"已经挂着的相关工具：{'、'.join(sorted(already))}。" if already else "")
                + "工作台功能用 klieop_ops_list_tools 搜，外部 MCP 用 mcp_list_tools 搜。")
    if isinstance(live, list):
        existing = {_name(t) for t in live if isinstance(t, dict)}
        for _, n, t in top:
            if n not in existing:
                live.append(t)
                existing.add(n)
    names = [n for _, n, _ in top]
    if restricted:
        _remember_restricted(ctx, names, allowed)
    else:
        _remember(getattr(ctx, "session_id", "") or "",
                  [n for n in names if not n.startswith("mcp__")])
    return "已载入，下一步可直接调用：\n" + "\n".join(
        f"- {n}：{str(t['function'].get('description') or '')[:160]}" for _, n, t in top)
