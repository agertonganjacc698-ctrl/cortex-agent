"""执行层 —— 把已确认动作经 MCP 写工具落地（默认 dry-run），并审计、可回滚。

approach c：写操作也由 mcp.json 的 writeActions 映射驱动，不绑死厂商工具名：
  "writeActions": {
    "negative":          {"tool":"add_negative_keyword",    "args":{"keyword":"{search_term}","match_type":"{negate_match}"}},
    "negative_rollback": {"tool":"remove_negative_keyword", "args":{"keyword":"{search_term}"}},
    "bid":               {"tool":"update_bid",              "args":{"keyword":"{search_term}","bid":"{new_bid}"}},
    "bid_rollback":      {"tool":"update_bid",              "args":{"keyword":"{search_term}","bid":"{current_bid}"}}
  }
{search_term}/{new_bid}/{current_bid}/{negate_match} 等用动作字段替换。

一次真实写操作固定五步：复核 → 幂等 → intent 落账 → 写入 → 结果落账。
任何一步失败都按事实返回：写成功了但审计失败，绝不报成“没写”。
"""
from __future__ import annotations

import hashlib
import json
import time
import math
from contextlib import contextmanager, suppress
from typing import Any

import httpx

from . import audit, config, locking, mcp_client, memory_lock, security
from .actions import Action
from .guardrails import MAX_BID_CHANGE
from .mcp_client import MCPError

#: 执行层不信任上游标记，自己再复核一遍；常量与 guardrails 共用同一来源。
_EPS = 1e-9


def _fill(args: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in (args or {}).items():
        if isinstance(v, str) and "{" in v:
            try:
                out[k] = v.format(**fields)
            except Exception:
                out[k] = v
        else:
            out[k] = v
    return out


def _action_fields(a: Action) -> dict[str, Any]:
    return {
        "search_term": a.search_term, "match_type": a.match_type,
        "negate_match": a.negate_match, "new_bid": a.new_bid,
        "current_bid": a.current_bid, "change_pct": a.change_pct,
    }


def _write_spec(server_name: str, key: str) -> tuple[dict, dict]:
    servers = config.load_mcp().get("mcpServers", {})
    spec = servers.get(server_name)
    if not spec:
        raise MCPError(f"未找到 MCP 服务器 '{server_name}'")
    wa = (spec.get("writeActions") or {}).get(key)
    if not wa or not wa.get("tool"):
        raise MCPError(f"服务器 '{server_name}' 未配置 writeActions.{key}（cortex mcp edit 补写映射）")
    return spec, wa


class MCPClient(mcp_client.MCPClient):
    """写回执必须属于本次请求；401 不允许进入通用客户端的自动重发分支。"""

    def _stream_call(self, body: dict[str, Any]):
        # 通用客户端会先把 SSE 转成字典，写请求必须在解析任何事件前核对状态码。
        deadline = time.monotonic() + max(self.timeout, mcp_client.CALL_MAX)
        with httpx.stream("POST", self.url, params=self.query or None, headers=self._headers(),
                          json=body, timeout=self.timeout, follow_redirects=False) as response:
            if not 200 <= response.status_code < 300:
                raise MCPError(f"HTTP {response.status_code}")
            if "text/event-stream" not in response.headers.get("content-type", "").lower():
                response.read()
                return response
            for line in response.iter_lines():
                if time.monotonic() > deadline:
                    raise MCPError("等待写回执超时")
                if not line.startswith("data:"):
                    continue
                message = json.loads(line[5:])
                if not isinstance(message, dict) or "method" in message:
                    continue
                if message.get("id") == body["id"]:
                    return message  # _send 统一核对 ID 类型和回执结构
        raise MCPError("连接断开，未收到匹配的写回执")

    def _send(self, body: dict[str, Any]):
        response = super()._send(body)
        if body["method"] != "tools/call":
            return response
        if isinstance(response, dict):  # 已解析的 SSE 消息
            data = response
        else:
            if not 200 <= response.status_code < 300:
                raise MCPError(f"HTTP {response.status_code}")
            data = self._parse_response(response)
        if (not isinstance(data, dict) or data.get("jsonrpc") != "2.0"
                or type(data.get("id")) is not type(body["id"]) or data["id"] != body["id"]
                or "method" in data or "error" in data or "result" not in data):
            raise MCPError("无效或不匹配的 MCP 写回执")
        return data


def _idem_key(*parts: Any) -> str:
    """沿用原有审计键的编码和字段顺序。"""
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@contextmanager
def _audit_lock():
    path = audit.AUDIT_FILE.with_name(audit.AUDIT_FILE.name + ".lock")
    with locking.exclusive_file_lock(path):
        if locking.fcntl is not None:
            yield
            return
        # 非 Unix 平台上外层仅锁线程，复用已有的跨进程文件锁，超时禁止写入。
        with memory_lock._flock(str(path), timeout=10.0) as acquired:
            if not acquired:
                raise locking.LockTimeoutError("无法获得审计文件锁")
            yield


def _history():
    """展示用 audit.load_all 会跳过坏行。防重需完整日志，尤其不能在残行后追加意图。"""
    try:
        stream = audit.AUDIT_FILE.open(encoding="utf-8")
    except FileNotFoundError:
        return
    with stream:
        for line in stream:
            entry = json.loads(line)
            if not line.endswith("\n") or not isinstance(entry, dict) or not entry.get("id"):
                raise ValueError("审计记录不完整")
            yield entry


def _written(entry: dict[str, Any]) -> bool:
    if "phase" not in entry and "outcome" not in entry and "idem" not in entry:
        # 旧版仅在收到成功回执后落一条带工具和参数的记录。
        return bool(entry.get("server") and entry.get("tool") and isinstance(entry.get("args"), dict))
    return entry.get("phase") == "result" and entry.get("outcome") == "written"


def _prior_write(idem: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """只有关联同一意图的明确未发送证据可解除该次占用。旧 failed 不能解锁。"""
    pending = {}
    written = None
    for row in _history():
        if payload.get("rollback_of"):
            same = row.get("rollback_of") == payload["rollback_of"]
        else:
            same = not row.get("rollback_of") and all(
                row.get(k) == payload[k] for k in ("server", "tool", "args"))
        if row.get("idem") != idem and not same:
            continue
        ref = row.get("intent_id") or row["id"]
        if _written(row):
            pending.pop(ref, None)
            written = row
        elif (row.get("phase") == "result" and row.get("outcome") == "failed"
              and row.get("write_state") == "not_sent" and row.get("idem") == idem
              and pending.get(ref, {}).get("phase") == "intent"):
            del pending[ref]
        else:
            pending[ref] = row
    return next(iter(pending.values()), written)


def _pending(idem: str, intent_id: str, reason: str, detail: str,
             state: str = "unknown") -> dict[str, Any]:
    label = "已写未结算" if state == "written_unsettled" else "结果未知"
    return {"ok": False, "reason": reason, "write_state": state, "requires_recheck": True,
            "intent_id": intent_id, "idempotency_key": idem,
            "detail": f"{detail}。{label}，待授权回查，禁止重发（意图 {intent_id}，幂等键 {idem}）"}


def _valid_block(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    kind = block.get("type")
    if kind == "text":
        return isinstance(block.get("text"), str)
    if kind in ("image", "audio"):
        return all(isinstance(block.get(k), str) and block[k] for k in ("data", "mimeType"))
    if kind == "resource_link":
        return all(isinstance(block.get(k), str) and block[k] for k in ("uri", "name"))
    if kind == "resource":
        item = block.get("resource")
        return (isinstance(item, dict) and isinstance(item.get("uri"), str)
                and any(isinstance(item.get(k), str) for k in ("text", "blob")))
    return False


def _confirmed(reply: Any) -> bool:
    """仅判别 MCP 回执。真实业务效果还需上层凭原单回查。"""
    if not isinstance(reply, dict) or reply.get("isError", False) is not False:
        return False
    data = reply.get("structuredContent", {})
    if not isinstance(data, dict) or any(d.get("ok") is False or d.get("error") for d in (data, reply)):
        return False
    content = reply.get("content")
    return isinstance(content, list) and bool(content or data) and all(map(_valid_block, content))


def _perform_write(spec: dict, tool: str, args: dict[str, Any], idem: str,
                   payload: dict[str, Any], what: str = "写入") -> dict[str, Any]:
    try:
        with _audit_lock():
            previous = _prior_write(idem, payload)
            if previous:
                ref = previous.get("intent_id") or previous["id"]
                if _written(previous):
                    return {"ok": False, "reason": "duplicate", "write_state": "written",
                            "intent_id": ref, "prior_audit_id": previous["id"], "idempotency_key": idem,
                            "detail": f"同一动作已{what}，拒绝重复提交（审计 {previous['id']}）"}
                return {**_pending(idem, ref, "unsettled", f"上次{what}未结清"),
                        "prior_audit_id": previous["id"]}
            intent_id = audit.record({**payload, "idem": idem, "phase": "intent"})
    except Exception as exc:  # 读取、加锁或落意图失败，尚未发出写请求
        return {"ok": False, "reason": "audit_failed", "idempotency_key": idem,
                "detail": f"无法确认审计，未{what}：{security.redact_text(str(exc))}"}

    # 互斥区只覆盖本地读写。远端调用期间，其他进程能看到未决意图。
    client = None
    state = "not_sent"
    result = None
    error = ""
    try:
        client = MCPClient(spec)
        client.initialize()
        state = "unknown"
        reply = client.call_tool(tool, args)
        if not _confirmed(reply):
            raise MCPError("未收到有效的 MCP 成功回执")
        result = security.redact_obj(reply)
        state = "written"
    except Exception as exc:
        error = security.redact_text(str(exc))
    finally:
        if client is not None:
            with suppress(Exception):
                client.close()

    # 兼容历史 outcome / reason。failed 仅表示本次调用失败，业务状态由 write_state 给出。
    entry = {**payload, "idem": idem, "phase": "result", "intent_id": intent_id,
             "outcome": "written" if state == "written" else "failed", "write_state": state}
    if state == "written":
        entry["result"] = result
    else:
        entry.update(error=error, requires_recheck=state == "unknown")
    try:
        with _audit_lock():
            aid = audit.record(entry)
    except Exception as exc:
        issue = security.redact_text(str(exc))
        if state == "written":
            return {**_pending(idem, intent_id, "unsettled", f"{what}成功但记账失败：{issue}",
                               "written_unsettled"), "audit_error": issue, "result": result}
        return _pending(idem, intent_id, "unsettled", f"{what}异常，补记失败：{issue}")

    if state == "unknown":
        return _pending(idem, intent_id, "write_failed", f"{what}未获确认：{error}")
    if state == "not_sent":
        return {"ok": False, "reason": "mcp_init_failed", "write_state": state,
                "intent_id": intent_id, "idempotency_key": idem, "detail": f"MCP 初始化失败，未{what}：{error}"}
    return {"ok": True, "intent_id": intent_id, "audit_id": aid, "write_state": state,
            "idempotency_key": idem, "result": result}


def _effective_change_pct(a: Action) -> float | None:
    """调价幅度：显式 change_pct 与 current/new 反算值都算，取绝对幅度最大的那个。

    任一来源为非有限值（NaN/±inf）时原样返回该非有限值，由调用方 fail-closed 拒绝：
    否则 NaN 参与 max(..., key=abs) 会毒化比较，绕过 ±20% 幅度闸。
    bid 动作还必须有可信基线（current_bid 有限且 > 0、new_bid 有限），
    缺失/不可解析/<= 0 一律返回 NaN 哨兵，不得跳过反算或只凭自报 change_pct 放行。
    """
    pcts: list[float] = []

    def _as_float(v: Any) -> float:
        # bool 是 int 子类：float(True)=1.0 会被当成合法基线，必须显式拒绝。
        if v is None or isinstance(v, bool):
            return float("nan")
        try:
            return float(v)
        except (TypeError, ValueError):
            return float("nan")

    if a.change_pct is not None:
        pct = _as_float(a.change_pct)
        if not math.isfinite(pct):
            return pct
        pcts.append(pct)
    cur = _as_float(a.current_bid)
    new = _as_float(a.new_bid)
    if not (math.isfinite(cur) and math.isfinite(new)):
        return cur if not math.isfinite(cur) else new
    if cur <= 0:
        return float("nan")
    back = (new - cur) / cur
    if not math.isfinite(back):
        return back
    pcts.append(back)
    return max(pcts, key=abs)


def _precheck(a: Action) -> dict[str, Any] | None:
    """执行前独立复核：护栏标记、字段完整性、单次调价 ≤±20%。"""
    def fail(reason: str, detail: str) -> dict[str, Any]:
        return {"ok": False, "dry_run": False, "reason": reason, "detail": detail}

    if a.blocked:
        return fail("blocked", f"动作已被护栏拦截：{a.block_reason or '未给出原因'}")
    if not a.executable:
        return fail("not_executable", f"动作字段不完整，无法安全执行：{a.summary()}")
    if a.kind != "negative":
        pct = _effective_change_pct(a)
        if pct is not None:
            if not math.isfinite(pct):
                return fail("magnitude",
                            f"单次调 bid 幅度非有限值或基线不可信（{pct}），"
                            f"无法复核 ±{MAX_BID_CHANGE:.0%} 上限，拒绝写入")
            if abs(pct) > MAX_BID_CHANGE + _EPS:
                return fail("magnitude",
                            f"单次调 bid 幅度 {pct:+.0%} 超过 ±{MAX_BID_CHANGE:.0%} 上限，拒绝写入")
    return None


def execute(action: Action, server_name: str, dry_run: bool = True) -> dict[str, Any]:
    """执行单个动作。dry_run=True 仅预览不写。返回 {ok, dry_run, detail, ...}。"""
    key = "negative" if action.kind == "negative" else "bid"
    if dry_run:
        return {"ok": True, "dry_run": True, "detail": f"[DRY-RUN] 将执行：{action.summary()}"}

    gate = _precheck(action)
    if gate is not None:
        return gate

    try:
        spec, wa = _write_spec(server_name, key)
    except MCPError as e:
        return {"ok": False, "dry_run": False, "reason": "mcp_config", "detail": f"无法执行：{e}"}

    args = _fill(wa.get("args", {}), _action_fields(action))
    idem = _idem_key("execute", server_name, wa["tool"], args)
    payload = {
        "server": server_name, "kind": action.kind, "search_term": action.search_term,
        "tool": wa["tool"], "args": args,
        "before": {"current_bid": action.current_bid},
        "after": {"new_bid": action.new_bid, "negate_match": action.negate_match},
        "fields": _action_fields(action),
    }
    out = _perform_write(spec, wa["tool"], args, idem, payload)
    if out["ok"]:
        out["detail"] = f"已执行：{action.summary()}（审计 {out['audit_id']}）"
    return {**out, "dry_run": False}


def rollback(entry_id: str) -> dict[str, Any]:
    """只允许撤回有明确成功证据的原始写入，补偿请求也受防重保护。"""
    try:
        entry = audit.get(entry_id)
    except (OSError, ValueError, AttributeError):
        return {"ok": False, "reason": "audit_failed", "detail": "无法读取审计，拒绝回滚"}
    if not entry:
        return {"ok": False, "detail": f"未找到审计记录 {entry_id}"}
    if not _written(entry) or entry.get("kind") not in {"negative", "reduce_bid", "scale_up"}:
        return {"ok": False, "reason": "not_written",
                "detail": f"审计记录 {entry_id} 不是已成功写入的记录，拒绝回滚"}
    server_name = entry.get("server", "")
    key = "negative_rollback" if entry.get("kind") == "negative" else "bid_rollback"
    try:
        spec, wa = _write_spec(server_name, key)
    except MCPError as e:
        return {"ok": False, "detail": f"无法回滚：{e}"}
    fields = dict(entry.get("fields", {}))
    args = _fill(wa.get("args", {}), fields)
    chain_id = entry.get("intent_id") or entry_id
    idem = _idem_key("rollback", chain_id, wa["tool"], args)
    payload = {"server": server_name, "kind": "rollback", "rollback_of": entry_id,
               "tool": wa["tool"], "args": args, "fields": fields}
    out = _perform_write(spec, wa["tool"], args, idem, payload, what="回滚")
    if out["ok"]:
        out["detail"] = f"已回滚 {entry_id}：{entry.get('kind')} {entry.get('search_term')}"
    return out
