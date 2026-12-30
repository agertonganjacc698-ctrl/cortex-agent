"""KLIEOP 工具桥的客户端。

权限由 ops 服务端按桥令牌里的档位强制；这里只负责把"要不要审批"转成一张确认卡，
再带着 ops 签发的凭据去调用。**agent 这一侧说"用户批准了"不作数。**

协议版本
--------
``ops_bridge.version >= 2``：prepare → （审批）→ call → 长任务轮询 task → 归还令牌。
没有 version（老 ops）：没有服务端拦截，agent 自己按目录里的 ``destructive`` 拦，
且**拿不到目录就不调** —— 以前这里是放行的，目录接口一坏审批就形同虚设。
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import config, permission, security

#: 一次 /call 最多占着连接等多久，没跑完就改成按任务号来取。
_CALL_WAIT = 20.0
#: 一个板块任务最多陪跑多久。超过就把任务号交给模型，由它决定是等还是先干别的。
_DEFAULT_TASK_TIMEOUT = 30 * 60
#: 一次工具结果给模型的上限。ops 侧已保证结果 ≤ 16000 字符且结构完整，这里只兜底。
_RESULT_MAX = 30000

RISK_LABEL = {"R0": "只读", "R1": "耗额度", "R2": "改工作台数据", "R3": "对外动作"}


class R1Quota:
    """主线显式授予当前父 ctx 的子任务 R1 额度。只在进程内随 ctx 生灭。"""

    def __init__(self, *, snapshot_id: str, units: int, auth: Any, owner_id: int):
        self.snapshot_id = snapshot_id
        self.remaining = units
        self.auth = auth
        self.owner_id = owner_id
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str], dict[str, Any]] = {}


class _QuotaRevoked(Exception):
    pass


_R1_ALLOC_LOCK = threading.Lock()


def allocate_subagent_quota(ctx, *, snapshot_id: str, units: int):
    """受信主线 Python 调用：为当前父 ctx 设置一份子任务 R1 额度对象。"""
    if ctx is None:
        return None
    if getattr(ctx, "_ops_r1_binding", None) is not None:
        return None
    if getattr(ctx, "ops_r1_quota", None) is not None:
        return None
    if getattr(ctx, "ops_readonly", False) or getattr(ctx, "step_mode", False):
        return None
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        return None
    if isinstance(units, bool) or not isinstance(units, int) or units <= 0:
        return None
    from . import bg_agents
    snap = bg_agents.snapshot_now(ctx)
    if snap is None or getattr(snap, "step_mode", False):
        return None
    for value in (snap.scope, snap.session_id, snap.task_id, snap.workspace):
        if not isinstance(value, str) or not value.strip():
            return None
    if snap.bridge_present is not True or snap.bridge_valid is not True:
        return None
    if version(ctx) < 2:
        return None
    scope = snap.parent_scope
    if not isinstance(scope, (set, frozenset)):
        return None
    if "dispatch_subagent" not in scope or "klieop_ops_call_tool" not in scope:
        return None
    if bg_agents.parent_cancelled(ctx) or bg_agents.parent_budget_blocked(ctx):
        return None
    with _R1_ALLOC_LOCK:
        if getattr(ctx, "_ops_r1_binding", None) is not None:
            return None
        if getattr(ctx, "ops_r1_quota", None) is not None:
            return None
        quota = R1Quota(snapshot_id=snapshot_id, units=units, auth=snap, owner_id=id(ctx))
        ctx._ops_r1_binding = (quota, snap, id(ctx))
        ctx.ops_r1_quota = quota
        return quota


def _bridge(ctx) -> dict[str, Any]:
    b = getattr(ctx, "ops_bridge", None)
    return b if isinstance(b, dict) else {}


def version(ctx) -> int:
    try:
        return int(_bridge(ctx).get("version") or 1)
    except (TypeError, ValueError):
        return 1


def request(ctx, path: str, payload: dict[str, Any], timeout: float = 80.0) -> dict[str, Any]:
    bridge = _bridge(ctx)
    base_url = str(bridge.get("base_url") or "").strip().rstrip("/")
    token = str(bridge.get("token") or "").strip()
    if not base_url or not token:
        return {
            "ok": False, "error": "ops_bridge_unavailable",
            "detail": "当前对话没有连接 KLIEOP 工具桥。请在 KLIEOP 右下角 cortex 对话中使用。",
        }
    if "://" not in base_url:
        return {"ok": False, "error": "invalid_ops_bridge", "detail": "KLIEOP 工具桥地址无效"}
    body = dict(payload or {})
    context = getattr(ctx, "ops_context", None)
    if context and "context" not in body:
        body["context"] = context
    req = urllib.request.Request(
        urllib.parse.urljoin(base_url + "/", path.lstrip("/")),
        data=json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"), method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "Authorization": f"Bearer {token}", "User-Agent": "cortex-OpsBridge/2"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            return data if isinstance(data, dict) else {
                "ok": False, "error": "invalid_response", "detail": "Ops 返回非对象 JSON"}
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
        except OSError:
            detail = str(exc.reason)
        return {"ok": False, "error": f"HTTP {exc.code}", "detail": detail}
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": "ops_bridge_error", "detail": str(exc)}


def to_text(data: dict[str, Any], limit: int = _RESULT_MAX) -> str:
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…（结果过长，已截断；这不是全部内容，请缩小查询范围）"


_QUOTA_REVOKED_TEXT = to_text({
    "ok": False,
    "error": "quota_revoked",
    "fix_hint": "已拦截：R1 额度或授权已失效，不能继续或回查结果。把要做的事带回主线。",
})


# ── 目录 ────────────────────────────────────────────────────────────────────

def _type_of(sch: dict[str, Any]) -> str:
    if sch.get("enum"):
        return "|".join(map(str, sch["enum"][:12]))
    t = sch.get("type")
    if t == "array":
        return f"{_type_of(sch.get('items') or {})}[]"
    if isinstance(t, list):
        return "|".join(map(str, t))
    return str(t or "any")


def render_params(schema: dict[str, Any] | None, desc_max: int = 60) -> str:
    """参数结构压成一行：``mid*:string, text*:string(回复正文), days:integer=30``。"""
    schema = schema or {}
    required = set(schema.get("required") or [])
    parts = []
    for name, sch in (schema.get("properties") or {}).items():
        sch = sch if isinstance(sch, dict) else {}
        item = f"{name}{'*' if name in required else ''}:{_type_of(sch)}"
        if sch.get("default") not in (None, ""):
            item += f"={sch['default']}"
        d = str(sch.get("description") or "").strip()
        if d:
            item += f"({d[:desc_max]})"
        parts.append(item)
    return ", ".join(parts)


def render_tools(data: dict[str, Any]) -> str:
    if not data.get("ok", True) or "tools" not in data:
        return to_text(data)
    rows = data.get("tools") or []
    total = int(data.get("total") or len(rows))
    if not rows:
        return "没有匹配的板块能力。换个说法再搜，或不带 query 看有哪些板块。"
    lines = []
    if rows and "parameters" not in rows[0]:          # 总览：只列名字
        by_board: dict[str, list[str]] = {}
        for r in rows:
            by_board.setdefault(str(r.get("board") or r.get("module") or ""), []).append(
                f"{r.get('name')}={r.get('title')}")
        for board, items in by_board.items():
            lines.append(f"【{board}】" + "；".join(items))
        lines.append("（这是总览，没有参数。用 query 搜到具体能力再调用。）")
        return "\n".join(lines)
    for r in rows:
        risk = str(r.get("risk") or "")
        tag = RISK_LABEL.get(risk, "")
        lines.append(f"- {r.get('name')} [{r.get('board') or r.get('module')}·{tag or risk or '未分级'}"
                     f"{'·长任务' if r.get('long_running') else ''}] {r.get('title')}：{r.get('description')}"
                     f"\n  参数：{render_params(r.get('parameters')) or '无'}")
    if total > len(rows):
        lines.append(f"（共 {total} 个匹配，只列了最相关的 {len(rows)} 个；不对就换个说法再搜）")
    return "\n".join(lines)


def list_tools(ctx, module: str = "", query: str = "") -> str:
    if version(ctx) < 2:
        return to_text(request(ctx, "/tools", {"module": module, "query": query}, timeout=20.0), 12000)
    if not module and not query:
        return render_tools(request(ctx, "/tools", {"brief": True, "limit": 400}, timeout=30.0))
    return render_tools(request(ctx, "/tools", {"module": module, "query": query,
                                                "limit": 12 if query else 40}, timeout=30.0))


def catalog(ctx) -> dict[str, dict[str, Any]] | None:
    """老 ops 用：name → 元数据，按 ctx 缓存。**拿不到返回 None**，与"空目录"区分开。"""
    cached = getattr(ctx, "_ops_tool_catalog", None)
    if cached is not None:
        return cached
    data = request(ctx, "/tools", {}, timeout=20.0)
    rows = data.get("tools")
    if not isinstance(rows, list):
        return None
    out = {str(r["name"]): r for r in rows if isinstance(r, dict) and r.get("name")}
    try:
        ctx._ops_tool_catalog = out          # noqa: SLF001 — 就近缓存，随 ctx 生灭
    except Exception:  # noqa: BLE001
        pass
    return out


# ── 调用 ────────────────────────────────────────────────────────────────────

def _preview(title: str, name: str, arguments: dict[str, Any]) -> str:
    lines = [f"调用板块能力：{title}（{name}）"]
    lines += [f"- {k}: {security.redact_text(str(v))[:120]}" for k, v in list(arguments.items())[:8]]
    return "\n".join(lines)


def _gate_v1(ctx, name: str, arguments: dict[str, Any]) -> str:
    """老 ops 没有服务端拦截，只能自己拦。返回拒绝文案，空串 = 放行。"""
    cat = catalog(ctx)
    if cat is None:
        return "已拦截：读不到板块能力目录，无法判断这个操作会不会改数据，所以不执行。请稍后再试。"
    meta = cat.get(name)
    if meta is None:
        return f"没有这个板块能力：{name}。先用 klieop_ops_list_tools 搜索。"
    if not meta.get("destructive"):
        return ""
    title = str(meta.get("title") or name)
    if getattr(ctx, "plan_mode", False):
        ctx.readonly_blocks = int(getattr(ctx, "readonly_blocks", 0) or 0) + 1
        return (f"计划模式（只读）：不执行「{title}」。这是档位限制，不是出错；"
                f"要真做就让用户把档位切到「审批放行」或「完全放行」。")
    if ctx.perm.prompt_fn is None and not ctx.perm.accept_edits:
        return f"已拦截：「{title}」会改数据，而当前没有可以弹审批的界面。"
    decision = permission.request_intent(
        {"op_type": f"ops_tool_call:{name}", "tool": name}, _preview(title, name, arguments), ctx.perm)
    return "" if decision == permission.APPROVE else f"已取消：用户未批准调用板块能力「{title}」。"


def _ask(ctx, prep: dict[str, Any], name: str) -> str:
    """弹卡。返回拒绝文案，空串 = 用户批准了（真正的记账在 ops 那边）。"""
    title = str(prep.get("title") or name)
    ask = ctx.perm.prompt_fn
    if ask is None:
        return (f"已拦截：「{title}」需要用户在审批卡上确认，而当前没有可以弹审批的界面。"
                "把要做的事和参数列清楚，请用户到对应页面操作。")
    if ctx.perm.aborted:
        return "用户已终止本轮的写操作。"
    options = [("approve", "批准本次")]
    if prep.get("allow_session"):
        options.append(("session", "本轮这一项都批准"))
    options += [("deny", "拒绝"), ("abort", "全部停止")]
    choice = ask(f"需要确认：{title}", str(prep.get("preview") or _preview(title, name, {})), options,
                 {"op_type": "ops_tool_call", "destructive": True, "request_id": prep.get("grant_id"),
                  "risk": prep.get("risk")})
    if choice in ("approve", "session"):
        return ""
    if choice == "abort":
        ctx.perm.aborted = True
        return "用户终止了本轮的全部写操作。"
    return f"已取消：用户未批准「{title}」。不要换个办法绕过去，先问清楚用户想怎么做。"


def _task_timeout() -> float:
    try:
        v = float(config.get_setting("ops_task_timeout", _DEFAULT_TASK_TIMEOUT) or 0)
    except (TypeError, ValueError):
        v = 0.0
    return v if v > 0 else float(_DEFAULT_TASK_TIMEOUT)


def _follow(ctx, data: dict[str, Any], *, readonly: bool = False,
            quota: R1Quota | None = None) -> dict[str, Any]:
    """长任务：陪着等。默认主线行为不变；readonly 时核对任务号与授权。"""
    if not readonly:
        deadline = time.time() + _task_timeout()
        cancelled = getattr(ctx, "cancel_check", None) or (lambda: False)
        fails = 0
        while data.get("pending"):
            if cancelled():
                raise KeyboardInterrupt
            tid = data.get("task_id")
            if time.time() >= deadline:
                return {"ok": True, "pending": True, "task_id": tid,
                        "note": "任务还在后台跑。稍后用 klieop_ops_read_result 传 task_id 取结果，**不要重新发起**。"}
            nxt = request(ctx, "/task", {"task_id": tid, "wait": 3.0}, timeout=30.0)
            if nxt.get("error") == "ops_bridge_error" and fails < 5:
                fails += 1                        # 回环抖一下不该把跑了十分钟的报告丢掉
                time.sleep(min(2.0 * fails, 8.0))
                continue
            fails = 0
            data = nxt
        return data
    orig = _valid_task_id(data.get("task_id"))
    if not orig:
        return _recheck_data("")
    deadline = time.time() + _task_timeout()
    while data.get("pending"):
        _ensure_readonly(ctx, quota)
        if time.time() >= deadline:
            return _recheck_data(orig)
        nxt = request(ctx, "/task", {"task_id": orig, "wait": 3.0}, timeout=30.0)
        _ensure_readonly(ctx, quota)
        if not _subtask_envelope_ok(nxt):
            return _recheck_data(orig)
        has_tid = "task_id" in nxt
        resp_tid = _valid_task_id(nxt.get("task_id"))
        if has_tid and resp_tid != orig:
            return _recheck_data(orig)
        if nxt.get("pending"):
            if not has_tid:
                return _recheck_data(orig)
            data = nxt
            continue
        out = dict(nxt)
        out["task_id"] = orig
        return out
    return _recheck_data(orig)


def _valid_task_id(value: Any) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _recheck_data(task_id: str = "") -> dict[str, Any]:
    out = {
        "ok": False,
        "error": "recheck_required",
        "detail": "状态待回查：请保留原任务号等待授权回查，不要重新发起或重发。",
    }
    if task_id:
        out["task_id"] = task_id
    return out


def _subtask_envelope_ok(data: Any) -> bool:
    if not isinstance(data, dict) or data.get("ok") is not True or "error" in data:
        return False
    return "pending" not in data or isinstance(data.get("pending"), bool)


def _readonly_success(data: Any) -> bool:
    return (isinstance(data, dict) and data.get("ok") is True
            and "error" not in data and not data.get("pending"))


def _binding_matches(parent, auth, quota) -> bool:
    binding = getattr(parent, "_ops_r1_binding", None)
    if not isinstance(quota, R1Quota) or not isinstance(binding, tuple) or len(binding) != 3:
        return False
    bound_quota, bound_auth, owner_id = binding
    return (bound_quota is quota and bound_auth == auth and owner_id == id(parent)
            and quota.owner_id == id(parent) and quota.auth == auth)


def _valid_guard(parent, auth, quota) -> bool:
    return (_binding_matches(parent, auth, quota)
            and getattr(parent, "ops_r1_quota", None) is quota)


def quota_guard_for_child(parent, auth):
    quota = getattr(parent, "ops_r1_quota", None)
    if not _valid_guard(parent, auth, quota):
        return None
    return (parent, auth, quota)


def quota_history_for_child(parent, auth):
    """仅供检测同一父 ctx/授权快照下的既有 R1 记录，不授予额度或权限。"""
    if parent is None:
        return None
    binding = getattr(parent, "_ops_r1_binding", None)
    if not isinstance(binding, tuple) or len(binding) != 3:
        return None
    quota = binding[0]
    if not _binding_matches(parent, auth, quota):
        return None
    return (parent, auth, quota)


def _r1_history_binding(ctx):
    for attr in ("_ops_r1_history", "_ops_r1_guard"):
        item = getattr(ctx, attr, None)
        if not isinstance(item, tuple) or len(item) != 3:
            continue
        parent, auth, quota = item
        if _binding_matches(parent, auth, quota):
            return (parent, auth, quota)
    return None


def _active_quota(ctx) -> R1Quota | None:
    guard = getattr(ctx, "_ops_r1_guard", None)
    if not isinstance(guard, tuple) or len(guard) != 3:
        return None
    parent, auth, quota = guard
    if not _valid_guard(parent, auth, quota):
        return None
    from . import bg_agents
    if bg_agents.parent_cancelled(parent) or not bg_agents.auth_still_valid(parent, auth):
        return None
    return quota


def _raise_if_cancelled(ctx) -> None:
    fn = getattr(ctx, "cancel_check", None)
    if not callable(fn):
        return
    try:
        cancelled = bool(fn())
    except (KeyboardInterrupt, Exception):
        cancelled = True
    if cancelled:
        raise KeyboardInterrupt


def _ensure_r1_live(ctx, quota: R1Quota) -> None:
    _raise_if_cancelled(ctx)
    if _active_quota(ctx) is not quota:
        raise _QuotaRevoked()


def _ensure_readonly(ctx, quota: R1Quota | None) -> None:
    if quota is None:
        _raise_if_cancelled(ctx)
    else:
        _ensure_r1_live(ctx, quota)


def _gate_v1_readonly(ctx, name: str) -> str:
    data = request(ctx, "/tools", {}, timeout=20.0)
    rows = data.get("tools")
    if data.get("ok") is not True or "error" in data or not isinstance(rows, list):
        return "已拦截：读不到板块能力目录，无法确认只读与风险，不执行。请稍后再试。"
    if any(not isinstance(row, dict) for row in rows):
        return "已拦截：板块能力目录异常，无法确认只读与风险，不执行。"
    matches = [row for row in rows if row.get("name") == name]
    if not matches:
        return f"没有这个板块能力：{name}。先用 klieop_ops_list_tools 搜索。"
    if len(matches) != 1:
        return "已拦截：板块能力目录里同名条目不唯一，无法确认风险，不执行。"
    meta = matches[0]
    if meta.get("risk") != "R0" or meta.get("destructive") is not False:
        title = str(meta.get("title") or name)
        return f"已拦截：只读子任务只能调用明确为 R0 且不改数据的板块能力，不执行「{title}」。"
    return ""


def _readonly_exchange(ctx, name: str, arguments: dict[str, Any],
                       quota: R1Quota | None = None) -> str:
    task_id = ""
    try:
        _ensure_readonly(ctx, quota)
        data = request(ctx, "/call", {"name": name, "arguments": arguments,
                                      "grant": "", "wait": _CALL_WAIT},
                       timeout=_CALL_WAIT + 40)
        data = data if isinstance(data, dict) else {}
        has_tid = "task_id" in data
        task_id = _valid_task_id(data.get("task_id"))
        out: dict[str, Any] | None = None
        if _subtask_envelope_ok(data) and not (has_tid and not task_id):
            if data.get("pending"):
                if task_id:
                    data = _follow(ctx, data, readonly=True, quota=quota)
                    if _readonly_success(data):
                        out = dict(data)
            elif _readonly_success(data):
                out = dict(data)
        if out is None:
            text = to_text(_recheck_data(task_id))
        else:
            out.pop("card", None)
            text = to_text(out)
        _ensure_readonly(ctx, quota)
        return text
    except (KeyboardInterrupt, Exception) as exc:
        exc.r1_task_id = task_id
        raise


def _wait_r1_entry(ctx, quota: R1Quota, entry: dict[str, Any]) -> str:
    while True:
        try:
            _ensure_r1_live(ctx, quota)
        except _QuotaRevoked:
            return _QUOTA_REVOKED_TEXT
        if entry["event"].is_set():
            return entry["text"] or to_text(_recheck_data(""))
        entry["event"].wait(0.2)


def _run_r1_entry(ctx, quota: R1Quota, entry: dict[str, Any],
                  name: str, arguments: dict[str, Any]) -> str:
    text = _QUOTA_REVOKED_TEXT
    entry_text = text
    try:
        text = _readonly_exchange(ctx, name, arguments, quota)
        entry_text = text
        return text
    except _QuotaRevoked as exc:
        task_id = _valid_task_id(getattr(exc, "r1_task_id", ""))
        if task_id:
            entry_text = to_text(_recheck_data(task_id))
        return text
    except (KeyboardInterrupt, Exception) as exc:
        task_id = _valid_task_id(getattr(exc, "r1_task_id", ""))
        text = entry_text = to_text(_recheck_data(task_id))
        if isinstance(exc, KeyboardInterrupt):
            raise
        return text
    finally:
        entry["text"] = entry_text
        entry["event"].set()


def _canonical_arguments(arguments: dict[str, Any]) -> str:
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


_R0_R1_HISTORY_TEXT = to_text({
    "ok": False,
    "error": "duplicate_request",
    "fix_hint": "已拦截：同一授权快照下该操作已有调用记录，不能按只读操作重复发送。把要做的事带回主线处理。",
})


def _r0_history_blocked(ctx, name: str, arguments: dict[str, Any]) -> bool:
    history = _r1_history_binding(ctx)
    if history is None or not isinstance(arguments, dict):
        return False
    parent, auth, quota = history
    from . import bg_agents
    if not bg_agents.auth_still_valid(parent, auth):
        return False
    try:
        canonical = _canonical_arguments(arguments)
    except (TypeError, ValueError):
        return False
    key = (quota.snapshot_id, name, canonical)
    with quota._lock:
        return key in quota._entries


def _call_readonly_v2_r1(ctx, name: str, arguments: dict[str, Any], prep: dict[str, Any]) -> str:
    _raise_if_cancelled(ctx)
    quota = _active_quota(ctx)
    if quota is None:
        return ("已拦截：子任务没有获准的 R1 额度，不能执行耗额度操作。"
                "把要做的事带回主线，由主线明确分配额度后再试。")
    if not isinstance(arguments, dict):
        return "已拦截：R1 调用参数必须是对象，不能执行耗额度操作。"
    try:
        canonical = _canonical_arguments(arguments)
    except (TypeError, ValueError):
        return "已拦截：参数包含无法规范化的内容或非有限数字，不能执行耗额度操作。"
    key = (quota.snapshot_id, name, canonical)
    with quota._lock:
        entry = quota._entries.get(key)
        if entry is None:
            if quota.remaining <= 0:
                title = str(prep.get("title") or name)
                return (f"已拦截：子任务 R1 额度已耗尽，不能执行新的耗额度操作「{title}」。"
                        "同一快照已完成的请求可以复核，不同参数需主线重新分配额度。")
            quota.remaining -= 1
            entry = {"event": threading.Event(), "text": ""}
            quota._entries[key] = entry
            owner = True
        else:
            owner = False
    if owner:
        return _run_r1_entry(ctx, quota, entry, name, arguments)
    return _wait_r1_entry(ctx, quota, entry)


def _call_readonly_v2(ctx, name: str, arguments: dict[str, Any]) -> str:
    _raise_if_cancelled(ctx)
    prep = request(ctx, "/prepare", {"name": name, "arguments": arguments}, timeout=30.0)
    if not isinstance(prep, dict) or prep.get("ok") is not True or "error" in prep:
        if isinstance(prep, dict) and prep.get("error") == "not_allowed":
            ctx.readonly_blocks = int(getattr(ctx, "readonly_blocks", 0) or 0) + 1
        return "已拦截：子任务准备未通过，不能执行该板块能力。把要做的事带回主线处理。"
    _raise_if_cancelled(ctx)
    decision = prep.get("decision")
    if decision != "allow":
        title = str(prep.get("title") or name)
        if decision == "ask":
            return f"已拦截：子任务调用「{title}」需要用户审批，不能弹卡；把要做的事带回主线处理。"
        return f"已拦截：子任务调用「{title}」未获直接放行，不能执行。"
    risk = prep.get("risk")
    if risk not in ("R0", "R1"):
        title = str(prep.get("title") or name)
        return f"已拦截：这里只能执行明确为 R0/R1 的能力，不能执行「{title}」。把要做的事带回主线。"
    if risk == "R1":
        return _call_readonly_v2_r1(ctx, name, arguments, prep)
    if _r0_history_blocked(ctx, name, arguments):
        return _R0_R1_HISTORY_TEXT
    try:
        return _readonly_exchange(ctx, name, arguments)
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        if isinstance(exc, _QuotaRevoked):
            return _QUOTA_REVOKED_TEXT
        task_id = _valid_task_id(getattr(exc, "r1_task_id", ""))
        return to_text(_recheck_data(task_id))


def _call_readonly(ctx, name: str, arguments: dict[str, Any]) -> str:
    if version(ctx) < 2:
        refused = _gate_v1_readonly(ctx, name)
        if refused:
            return refused
        _raise_if_cancelled(ctx)
        data = request(ctx, "/call", {"name": name, "arguments": arguments}, timeout=300.0)
        _raise_if_cancelled(ctx)
        if isinstance(data, dict):
            data.pop("card", None)
        return to_text(data)
    return _call_readonly_v2(ctx, name, arguments)


def call(ctx, name: str, arguments: dict[str, Any]) -> str:
    if getattr(ctx, "ops_readonly", False):
        return _call_readonly(ctx, name, arguments)
    if version(ctx) < 2:
        refused = _gate_v1(ctx, name, arguments)
        if refused:
            return refused
        return to_text(request(ctx, "/call", {"name": name, "arguments": arguments}, timeout=300.0))
    prep = request(ctx, "/prepare", {"name": name, "arguments": arguments}, timeout=30.0)
    if not prep.get("ok"):
        if prep.get("error") == "not_allowed":
            ctx.readonly_blocks = int(getattr(ctx, "readonly_blocks", 0) or 0) + 1
        return to_text(prep)
    grant = ""
    if prep.get("decision") == "ask":
        # 用户刚拒绝过的同一件事，不许一字不改再弹一次卡
        key = name + json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
        denied = getattr(ctx, "ops_denied", None)
        if isinstance(denied, set) and key in denied:
            return f"用户刚刚拒绝过「{prep.get('title') or name}」（参数完全一样），不再重复询问。先问清楚他想怎么做。"
        refused = _ask(ctx, prep, name)
        if refused:
            if isinstance(denied, set):
                denied.add(key)
            return refused
        grant = str(prep.get("grant_id") or "")
    data = request(ctx, "/call", {"name": name, "arguments": arguments, "grant": grant,
                                  "wait": _CALL_WAIT}, timeout=_CALL_WAIT + 40)
    data = _follow(ctx, data)
    card = data.pop("card", None)
    if card is not None:
        from . import result_cards
        ok = result_cards.accept(card)
        if ok is not None and len(ctx.result_cards) < result_cards.MAX_PER_TURN:
            ctx.result_cards.append(ok)
            # 让模型知道用户已经看到表了，别再抄一遍
            data["shown_to_user"] = "这份数据已以表格/图的形式展示给用户，回答里直接说结论，不用再抄一遍表。"
    return to_text(data)


def read_result(ctx, args: dict[str, Any]) -> str:
    if version(ctx) < 2:
        return "当前 KLIEOP 版本不支持分页读取，请先更新 KLIEOP。"
    tid = str(args.get("task_id") or "").strip()
    if tid:
        return to_text(_follow(ctx, {"pending": True, "task_id": tid}))
    body = {"result_id": str(args.get("result_id") or ""), "path": str(args.get("path") or ""),
            "query": str(args.get("query") or "")}
    for k in ("offset", "limit"):
        try:
            body[k] = max(0, int(args.get(k) or 0))
        except (TypeError, ValueError):
            body[k] = 0
    return to_text(request(ctx, "/result", body, timeout=30.0))


class _Holder:
    """release 用的最小 ctx。"""

    def __init__(self, bridge: dict[str, Any]):
        self.ops_bridge, self.ops_context = bridge, {}


def release(bridge: Any) -> None:
    """轮次结束，归还令牌。放后台线程：ops 慢或没起来都不该拖住这一轮的收尾。"""
    if not isinstance(bridge, dict) or not bridge.get("token"):
        return
    holder = _Holder(dict(bridge))
    if version(holder) < 2:
        return
    threading.Thread(target=lambda: request(holder, "/release", {}, timeout=10.0),
                     name="ops-bridge-release", daemon=True).start()
