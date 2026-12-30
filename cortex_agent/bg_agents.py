"""后台子 agent：派出去就回来继续干别的，跑完自动把结论送回主线。

* ``background=true`` 立即返回编号；跑完在下一个步边界作为一条消息插进主线。
* 主线想收尾时如果还有没回来的，会等它们（受停止按钮和超时约束）—— 派出去的活
  不能因为主线先答完就丢了。
* ``continue_id`` 在同一个子 agent 的上下文里接着问，不用从头再查一遍。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit

MAX_RUNNING = 6
WAIT_MAX = 15 * 60
_KEEP = 60
RESULT_MAX = 1200

_lock = threading.Lock()


@dataclass(frozen=True)
class _AuthSnapshot:
    scope: str
    session_id: str
    task_id: str
    workspace: str
    workspace_declared: str
    bridge_present: bool
    bridge_digest: str
    bridge_valid: bool
    ops_context_digest: str
    parent_scope: Any
    step_mode: bool
    step_sku: Any
    step_marketplace: Any
    step_scope: Any
    step_auth_version: Any
    step_roles: Any


@dataclass
class Job:
    id: str
    session: str
    role: str
    task: str
    messages: list = field(default_factory=list)
    ctx: Any = None
    model: str = ""
    done: threading.Event = field(default_factory=threading.Event)
    result: str = ""
    error: str = ""
    background: bool = False
    origin: str = ""          # 可写子 agent：真仓库的工作目录
    clone: str = ""           # 可写子 agent：它的独立克隆
    delivered: bool = False
    stop: bool = False
    started: float = field(default_factory=time.time)
    auth: Any = None
    owner_ctx: Any = None
    cancelled: bool = False
    continued_by: str = ""
    tool_scope: Any = None


_jobs: "OrderedDict[str, Job]" = OrderedDict()
_seq = [0]


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def bridge_valid(bridge: Any) -> bool:
    if not isinstance(bridge, dict):
        return False
    token, base = bridge.get("token"), bridge.get("base_url")
    if not isinstance(token, str) or not token.strip():
        return False
    if not isinstance(base, str) or not base.strip() or any(ch.isspace() for ch in base):
        return False
    try:
        parts = urlsplit(base)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not host:
        return False
    if "version" in bridge:
        v = bridge["version"]
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            return False
    return True


def legacy_token_only_bridge(bridge: Any) -> bool:
    return (isinstance(bridge, dict) and set(bridge.keys()) == {"token"}
            and isinstance(bridge.get("token"), str) and bool(bridge["token"].strip()))


def _bridge_fields(ctx: Any) -> tuple[bool, str, bool] | None:
    bridge = getattr(ctx, "ops_bridge", None)
    if bridge is None:
        return False, "", True
    if not isinstance(bridge, dict):
        return None
    if not bridge:
        return False, "", True
    try:
        norm = dict(bridge)
        norm.setdefault("version", 1)
        digest = _digest(norm)
    except (TypeError, ValueError):
        return None
    return True, digest, bridge_valid(bridge)


def _str_field(ctx: Any, name: str) -> str | None:
    v = getattr(ctx, name, "")
    if v is None:
        return ""
    return v if isinstance(v, str) else None


def auth_snapshot(ctx: Any, *, parent_scope: Any = None, scope_error: Any = None) -> _AuthSnapshot | None:
    """取当前父 ctx 的不可变授权快照；无效/撤权返回 None。"""
    if ctx is None or getattr(ctx, "ops_readonly", False):
        return None
    if scope_error:
        return None
    if parent_scope is not None:
        try:
            if "dispatch_subagent" not in parent_scope:
                return None
        except TypeError:
            return None
    vals = {name: _str_field(ctx, name) for name in
            ("authorized_scope", "session_id", "task_id", "workspace", "workspace_declared")}
    if any(v is None for v in vals.values()):
        return None
    bridge = _bridge_fields(ctx)
    if bridge is None:
        return None
    ops_context = getattr(ctx, "ops_context", None)
    if ops_context is None:
        ops_context = {}
    if not isinstance(ops_context, dict):
        return None
    try:
        ops_digest = _digest(ops_context)
    except (TypeError, ValueError):
        return None
    step_mode = bool(getattr(ctx, "step_mode", False))
    step_vals: tuple[Any, Any, Any, Any, Any] = (None, None, None, None, None)
    if step_mode:
        try:
            from .agent_tools import _step_identity_ok
            if not _step_identity_ok(ctx):
                return None
            roles = getattr(ctx, "step_roles", ()) or ()
            step_vals = (getattr(ctx, "step_sku", None), getattr(ctx, "step_marketplace", None),
                         getattr(ctx, "step_scope", None), getattr(ctx, "step_auth_version", None),
                         frozenset(roles))
        except Exception:  # noqa: BLE001
            return None
    return _AuthSnapshot(
        scope=vals["authorized_scope"],
        session_id=vals["session_id"],
        task_id=vals["task_id"],
        workspace=vals["workspace"],
        workspace_declared=vals["workspace_declared"],
        bridge_present=bridge[0],
        bridge_digest=bridge[1],
        bridge_valid=bridge[2],
        ops_context_digest=ops_digest,
        parent_scope=parent_scope,
        step_mode=step_mode,
        step_sku=step_vals[0],
        step_marketplace=step_vals[1],
        step_scope=step_vals[2],
        step_auth_version=step_vals[3],
        step_roles=step_vals[4],
    )


def snapshot_now(ctx: Any) -> _AuthSnapshot | None:
    """按当前 ctx 重新取快照（每次调用都重新校验 restricted_scope）。"""
    try:
        from . import tool_deferral
        parent_scope, scope_error = tool_deferral.restricted_scope(ctx)
    except Exception:  # noqa: BLE001
        return None
    return auth_snapshot(ctx, parent_scope=parent_scope, scope_error=scope_error)


def auth_still_valid(ctx: Any, snapshot: Any) -> bool:
    if snapshot is None:
        return False
    now = snapshot_now(ctx)
    return now is not None and now == snapshot


def parent_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    for name in ("cancel_check", "turn_cancel_check"):
        fn = getattr(ctx, name, None)
        if not callable(fn):
            continue
        try:
            if fn():
                return True
        except KeyboardInterrupt:
            return True
        except Exception:  # noqa: BLE001
            return True
    return False


def is_turn_budget(b: Any) -> bool:
    from .budget import TurnBudget
    return isinstance(b, TurnBudget)


def budget_blocked(b: Any) -> bool:
    if b is None:
        return False
    if not is_turn_budget(b):
        return True
    if b.exhausted():
        return True
    if getattr(b, "batch_blocked", False):
        return True
    if b.steps_remaining <= 0:
        return True
    if b.max_cost_cny < 0:
        return True
    if b.max_cost_cny > 0 and b.cost_cny >= b.max_cost_cny:
        return True
    return False


def parent_budget_blocked(ctx: Any) -> bool:
    if ctx is None:
        return False
    b = getattr(ctx, "turn_budget", None)
    return b is not None and budget_blocked(b)


def make_budget(max_steps: int, *, ctx: Any, prev_budget: Any = None) -> tuple[Any, int, str]:
    """基于新上限、父剩余额度、上次子额度剩余，构造独立收紧后的 TurnBudget。"""
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps <= 0:
        return None, 0, "invalid_steps"
    from . import budget
    parent = getattr(ctx, "turn_budget", None) if ctx is not None else None
    if parent is not None and not is_turn_budget(parent):
        return None, 0, "parent_exhausted"
    if prev_budget is not None and not is_turn_budget(prev_budget):
        return None, 0, "prev_exhausted"
    steps = max_steps
    cost_caps: list[float] = []
    for b, why in ((parent, "parent_exhausted"), (prev_budget, "prev_exhausted")):
        if b is None:
            continue
        if budget_blocked(b):
            return None, 0, why
        steps = min(steps, b.steps_remaining)
        if b.max_cost_cny > 0:
            rem_cost = b.max_cost_cny - b.cost_cny
            if rem_cost <= 0:
                return None, 0, why
            cost_caps.append(rem_cost)
    if steps <= 0:
        return None, 0, "no_steps"
    nb = budget.from_settings(steps)
    if not is_turn_budget(nb) or nb.max_cost_cny < 0:
        return None, 0, "invalid_budget"
    if nb.max_cost_cny > 0:
        cost_caps.append(nb.max_cost_cny)
    if cost_caps:
        cap = min(cost_caps)
        if cap <= 0:
            return None, 0, "no_cost"
        nb.max_cost_cny = float(cap)
    return nb, steps, ""


def shorten_result(result: Any, max_len: int = RESULT_MAX) -> str:
    if not isinstance(result, str):
        result = str(result)
    if max_len <= 0:
        return ""
    if len(result) <= max_len:
        return result
    if max_len < 80:
        return result[:max_len]
    marker = "\n…（中间从略；尾部原文保留）…\n"
    tail_len = min(400, max_len // 3)
    head_len = max_len - tail_len - len(marker)
    if head_len < 40:
        tail_len = max_len // 2
        head_len = max_len - tail_len - len(marker)
    if head_len <= 0:
        return result[:max_len]
    tail_start = len(result) - tail_len
    mid = result[head_len:tail_start]
    kept: list[str] = []
    budget = min(240, max_len // 4)
    for line in mid.splitlines():
        s = line.strip()
        if not s or len(s) > 200:
            continue
        low = s.lower()
        if any(k in s for k in ("来源", "出处", "证据", "依据", "缺口")) or any(
                k in low for k in ("source", "evidence", "gap")):
            if sum(len(x) + 1 for x in kept) + len(s) > budget:
                break
            kept.append(s)
    extra = ("\n…（中间保留的来源/缺口原文）…\n" + "\n".join(kept)) if kept else ""
    room = max_len - len(marker) - len(extra) - tail_len
    if room < 40:
        extra = ""
        room = max_len - len(marker) - tail_len
    if room <= 0:
        return result[:max_len]
    head = result[:room]
    tail = result[-tail_len:]
    return head + marker + extra + tail


def _accessible_precomputed(job: Job | None, session: str, ctx: Any, snap_now: Any,
                            *, require_valid_bridge: bool = True) -> bool:
    if job is None:
        return False
    if ctx is None:
        return job.session == session
    if snap_now is None or job.session != session:
        return False
    snap = job.auth
    if not isinstance(snap, _AuthSnapshot):
        return False
    if require_valid_bridge and snap.bridge_present and not snap.bridge_valid:
        return False
    if snap != snap_now:
        return False
    if not session or not snap.scope:
        return job.owner_ctx is ctx
    return True


def _count_running_locked(session: str, ctx: Any, auth: Any) -> int:
    n = 0
    for j in _jobs.values():
        if j.session != session or not j.background or j.done.is_set():
            continue
        if ctx is None or j.auth is None:
            n += 1
        elif _accessible_precomputed(j, session, ctx, auth, require_valid_bridge=False):
            n += 1
    return n


def _make_job_locked(session: str, role: str, task: str, background: bool, *,
                     ctx: Any, auth: Any) -> Job:
    _seq[0] += 1
    job = Job(f"agent-{_seq[0]}", session, role, task, background=background)
    job.owner_ctx = ctx
    job.auth = auth
    _jobs[job.id] = job
    done = [k for k, j in _jobs.items() if j.done.is_set() and (j.delivered or not j.background)]
    for k in done[: max(0, len(_jobs) - _KEEP)]:
        _jobs.pop(k, None)
    return job


def create(session: str, role: str, task: str, background: bool, *,
           ctx: Any = None, auth: Any = None, max_running: int | None = None) -> Job | None:
    with _lock:
        if max_running is not None and _count_running_locked(session, ctx, auth) >= max_running:
            return None
        return _make_job_locked(session, role, task, background, ctx=ctx, auth=auth)


def create_continuation(prev: Job, session: str, role: str, task: str, background: bool, *,
                        ctx: Any = None, auth: Any = None,
                        max_running: int | None = None) -> tuple[Job | None, str]:
    with _lock:
        if prev is None or _jobs.get(prev.id) is not prev:
            return None, "missing"
        if prev.continued_by:
            return None, "superseded"
        if prev.cancelled:
            return None, "cancelled"
        if prev.error:
            return None, "error"
        if not prev.done.is_set():
            return None, "running"
        if max_running is not None and _count_running_locked(session, ctx, auth) >= max_running:
            return None, "limit"
        job = _make_job_locked(session, role, task, background, ctx=ctx, auth=auth)
        prev.continued_by = job.id
        return job, ""


def _lookup(job_id: str, session: str, ctx: Any) -> Job | None:
    jid = job_id.strip() if isinstance(job_id, str) else ""
    if not jid:
        return None
    snap = None
    if ctx is not None:
        snap = snapshot_now(ctx)
        if snap is None:
            return None
    with _lock:
        j = _jobs.get(jid)
        if j is None:
            return None
        if not _accessible_precomputed(j, session, ctx, snap, require_valid_bridge=True):
            return None
        return j


def get(job_id: str, session: str, *, ctx: Any = None) -> Job | None:
    return _lookup(job_id, session, ctx)


def running(session: str, *, ctx: Any = None) -> list[Job]:
    snap = None
    if ctx is not None:
        snap = snapshot_now(ctx)
        if snap is None:
            return []
    with _lock:
        return [j for j in _jobs.values()
                if j.session == session and j.background and not j.done.is_set()
                and _accessible_precomputed(j, session, ctx, snap, require_valid_bridge=True)]


def spawn(job: Job, fn: Callable[[], str]) -> None:
    def _run() -> None:
        result = None
        error = None
        interrupted = False
        completed = False
        try:
            result = fn()
            completed = True
        except KeyboardInterrupt:
            interrupted = True
        except Exception as e:  # noqa: BLE001 —— 子 agent 炸了要告诉主线，不能静默消失
            error = f"{type(e).__name__}: {e}"
        finally:
            with _lock:
                if interrupted or job.cancelled:
                    job.cancelled = True
                    job.stop = True
                    if not job.error:
                        job.error = "已停止"
                elif error is not None:
                    job.error = error
                    job.result = ""
                elif completed:
                    job.result = shorten_result(result) if result is not None else ""
                    job.error = ""
                else:
                    job.cancelled = True
                    job.stop = True
                    if not job.error:
                        job.error = "已停止"
                job.done.set()
    threading.Thread(target=_run, name=f"cortex-{job.id}", daemon=True).start()


def finish_result(job: Job, result: Any) -> bool:
    with _lock:
        if job.done.is_set():
            return False
        if job.cancelled:
            job.done.set()
            return False
        job.result = shorten_result(result) if result is not None else ""
        job.error = ""
        job.done.set()
        return True


def finish_error(job: Job, error: str) -> bool:
    with _lock:
        if job.done.is_set():
            return False
        if job.cancelled:
            job.done.set()
            return False
        job.error = error
        job.result = ""
        job.done.set()
        return True


def finish_cancelled(job: Job) -> None:
    with _lock:
        job.cancelled = True
        job.stop = True
        if not job.error:
            job.error = "已停止"
        job.done.set()


def cancel(job_id: str, session: str, *, ctx: Any = None) -> Job | None:
    j = _lookup(job_id, session, ctx)
    if j is None:
        return None
    with _lock:
        if j.cancelled:
            j.stop = True
        elif not j.done.is_set():
            j.cancelled = True
            j.stop = True
            if not j.error:
                j.error = "已停止"
    return j


def text(job: Job) -> str:
    with _lock:
        done = job.done.is_set()
        cancelled = job.cancelled
        error = job.error
        result = job.result
        started = job.started
    head = f"【子 agent {job.id} · {job.role}】任务：{job.task[:120]}\n"
    if cancelled:
        if done:
            return head + "执行出错：已停止（已取消）"
        return head + "正在停止（已取消）"
    if not done:
        return head + f"还在跑（{int(time.time() - started)} 秒）。"
    if error:
        return head + f"执行出错：{error}"
    return head + shorten_result(result if result else "（无结论）")


def collect(session: str, *, ctx: Any = None) -> list[str]:
    """取走这条会话里跑完、还没送回主线的结论。"""
    snap = None
    if ctx is not None:
        snap = snapshot_now(ctx)
        if snap is None:
            return []
        if parent_cancelled(ctx) or parent_budget_blocked(ctx):
            return []
    out = []
    with _lock:
        for j in _jobs.values():
            if j.session == session and j.background and j.done.is_set() and not j.delivered:
                if _accessible_precomputed(j, session, ctx, snap, require_valid_bridge=True):
                    j.delivered = True
                    out.append(j)
    return [text(j) for j in out]


def _has_undelivered(session: str, *, ctx: Any = None) -> bool:
    snap = None
    if ctx is not None:
        snap = snapshot_now(ctx)
        if snap is None:
            return False
    with _lock:
        return any(j.session == session and j.background and j.done.is_set() and not j.delivered
                   and _accessible_precomputed(j, session, ctx, snap, require_valid_bridge=True)
                   for j in _jobs.values())


def _cancel_requested(cancelled: Callable[[], bool], ctx: Any) -> bool:
    if cancelled is not None:
        try:
            if cancelled():
                return True
        except KeyboardInterrupt:
            return True
        except Exception:  # noqa: BLE001
            return True
    return ctx is not None and parent_cancelled(ctx)


def wait_any(session: str, cancelled: Callable[[], bool], limit: float = WAIT_MAX, *, ctx: Any = None) -> bool:
    """主线要收尾了：等到至少一个跑完。没有在跑的立刻返回 False。"""
    deadline = time.time() + limit
    while True:
        jobs = running(session, ctx=ctx)
        if not jobs:
            return _has_undelivered(session, ctx=ctx)
        if _cancel_requested(cancelled, ctx):
            stop_all(session, ctx=ctx)
            raise KeyboardInterrupt
        remaining = deadline - time.time()
        if remaining <= 0:
            stop_all(session, ctx=ctx)
            return False
        if jobs[0].done.wait(min(0.3, remaining)) or _has_undelivered(session, ctx=ctx):
            return True
        if time.time() >= deadline:
            stop_all(session, ctx=ctx)
            return False


def stop_all(session: str, *, ctx: Any = None) -> None:
    snap = None
    if ctx is not None:
        snap = snapshot_now(ctx)
        if snap is None:
            return
    with _lock:
        for j in _jobs.values():
            if j.session == session and j.background and not j.done.is_set():
                if _accessible_precomputed(j, session, ctx, snap, require_valid_bridge=True):
                    j.cancelled = True
                    j.stop = True
                    if not j.error:
                        j.error = "已停止"