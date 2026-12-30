"""工具桥：权限由 ops 判、agent 只弹卡；老 ops 上自己拦；长任务陪跑；结果分页。

前四条对应 2026-11-30 体检实测到的四个洞：只读档直接执行写操作、无人值守档同样执行、
目录接口一坏审批被跳过、点一次「同类都批准」放行全部写类能力。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cortex_agent import agent_tools as at, ops_bridge, permission


class FakeOps:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.reply = {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                path = self.path.rsplit("/", 1)[-1]
                outer.calls.append((path, body))
                r = outer.reply.get(path, {"ok": True})
                r = r(body) if callable(r) else r
                code = 200
                if isinstance(r, tuple):
                    code, r = r
                raw = json.dumps(r).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/b"

    def paths(self):
        return [p for p, _ in self.calls]


@pytest.fixture()
def ops():
    f = FakeOps()
    yield f
    f.srv.shutdown()


WRITE = {"name": "w", "title": "写", "destructive": True}
WRITE2 = {"name": "w2", "title": "写二", "destructive": True}
READ = {"name": "r", "title": "读", "destructive": False}


def _ctx(ops, version=None, **kw):
    c = at.ToolContext(workspace="/tmp", **kw)
    c.ops_bridge = {"base_url": ops.url, "token": "t", **({"version": version} if version else {})}
    return c


def _call(c, name="w", args=None):
    return at.dispatch_result("klieop_ops_call_tool", {"name": name, "arguments": args or {}}, c).text


# ── 老 ops：agent 自己拦 ────────────────────────────────────────────────────

def test_v1_readonly_blocks_writes_but_not_reads(ops):
    ops.reply["tools"] = {"ok": True, "tools": [WRITE, READ]}
    c = _ctx(ops, plan_mode=True)
    assert "只读" in _call(c) and "call" not in ops.paths()
    _call(c, "r")
    assert "call" in ops.paths()


def test_v1_unattended_policy_mode_blocks_writes(ops):
    ops.reply["tools"] = {"ok": True, "tools": [WRITE]}
    c = _ctx(ops, plan_mode=False)
    c.perm.policy_auto = True
    _call(c)
    assert "call" not in ops.paths()


@pytest.mark.parametrize("bad", [(500, {"detail": "x"}), {"ok": False, "error": "x"}])
def test_v1_catalog_failure_fails_closed(ops, bad):
    ops.reply["tools"] = bad
    c = _ctx(ops, plan_mode=False)
    c.perm.prompt_fn = lambda *a: "approve"
    assert "已拦截" in _call(c) and "call" not in ops.paths()


def test_v1_session_approval_is_per_tool(ops):
    ops.reply["tools"] = {"ok": True, "tools": [WRITE, WRITE2]}
    asked = []
    c = _ctx(ops, plan_mode=False)
    c.perm.prompt_fn = lambda t, b, o, m: asked.append(m) or "session"
    _call(c)
    _call(c)
    _call(c, "w2")
    assert len(asked) == 2


# ── 新 ops：ops 说了算 ──────────────────────────────────────────────────────

def test_v2_grant_id_is_the_card_id_and_travels_to_call(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "ask", "grant_id": "G1", "title": "发信",
                            "preview": "收件人", "risk": "R3", "allow_session": False}
    seen = {}
    c = _ctx(ops, 2, plan_mode=False)
    c.perm.prompt_fn = lambda t, b, o, m: seen.update(opts=[x[0] for x in o], meta=m) or "approve"
    _call(c, args={"text": "hi"})
    assert seen["meta"]["request_id"] == "G1" and "session" not in seen["opts"]
    body = dict(ops.calls)["call"]
    assert body["grant"] == "G1" and body["arguments"] == {"text": "hi"}


@pytest.mark.parametrize("choice", ["deny", "abort"])
def test_v2_refusal_never_calls(ops, choice):
    ops.reply["prepare"] = {"ok": True, "decision": "ask", "grant_id": "G", "title": "x"}
    c = _ctx(ops, 2)
    c.perm.prompt_fn = lambda *a: choice
    _call(c)
    assert "call" not in ops.paths() and c.perm.aborted is (choice == "abort")


def test_v2_auto_mode_still_asks_when_ops_says_so(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "ask", "grant_id": "G", "title": "发信"}
    asked = []
    c = _ctx(ops, 2)
    c.perm.accept_edits = True
    c.perm.prompt_fn = lambda *a: asked.append(1) or "approve"
    _call(c)
    assert asked


def test_v2_no_channel_refuses(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "ask", "grant_id": "G", "title": "发信"}
    assert "已拦截" in _call(_ctx(ops, 2)) and "call" not in ops.paths()


def test_v2_denied_by_ops(ops):
    ops.reply["prepare"] = {"ok": False, "error": "not_allowed", "detail": "只读档", "page": "/mail"}
    c = _ctx(ops, 2, plan_mode=True)
    assert "只读档" in _call(c) and c.readonly_blocks == 1 and "call" not in ops.paths()


def test_v2_readonly_context_refuses_side_effects(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R2", "title": "写"}
    c = _ctx(ops, 2)
    c.ops_readonly = True
    _call(c)
    assert "call" not in ops.paths()


def test_v2_prepare_failure_fails_closed(ops):
    ops.reply["prepare"] = (500, {"detail": "x"})
    _call(_ctx(ops, 2))
    assert "call" not in ops.paths()


def test_v2_follows_long_task(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "T"}
    n = []
    ops.reply["task"] = lambda b: n.append(1) or ({"ok": True, "pending": True, "task_id": "T"}
                                                  if len(n) < 3 else {"ok": True, "result": "完成"})
    assert "完成" in _call(_ctx(ops, 2)) and len(n) == 3


def test_v2_long_task_is_cancellable(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "T"}
    c = _ctx(ops, 2)
    c.cancel_check = lambda: True
    with pytest.raises(KeyboardInterrupt):
        _call(c)


def test_v2_long_task_gives_up_without_losing_the_id(ops, monkeypatch):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "T9"}
    ops.reply["task"] = {"ok": True, "pending": True, "task_id": "T9"}
    monkeypatch.setattr(ops_bridge, "_task_timeout", lambda: 0.0)
    out = _call(_ctx(ops, 2))
    assert "T9" in out and "不要重新发起" in out


def test_release_only_for_v2(ops):
    ops_bridge.release({"base_url": ops.url, "token": "t"})
    ops_bridge.release({"base_url": ops.url, "token": "t", "version": 2})
    for t in threading.enumerate():
        if t.name == "ops-bridge-release":
            t.join(5)
    assert ops.paths() == ["release"]


def test_arguments_as_json_string(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R0"}
    _call(_ctx(ops, 2), args='{"a": 1}')
    assert dict(ops.calls)["call"]["arguments"] == {"a": 1}


def test_listing_renders_params_compactly(ops):
    ops.reply["tools"] = {"ok": True, "total": 30, "tools": [
        {"name": "mail.send", "board": "买家来信", "title": "发送回复", "description": "发", "risk": "R3",
         "parameters": {"properties": {"mid": {"type": "string"}, "text": {"type": "string", "description": "正文"}},
                        "required": ["mid"]}}]}
    out = at.dispatch("klieop_ops_list_tools", {"query": "回信"}, _ctx(ops, 2))
    assert "mail.send" in out and "mid*:string" in out and "对外动作" in out and "30" in out
    assert len(out) < 400


def test_remote_approval_uses_given_card_id():
    from cortex_agent import service
    sent = []

    def send(ev, data):
        sent.append(data)
        service.resolve_permission(data["request_id"], "approve")
    r = service.RemoteApproval(send, "s", timeout=5)
    assert r.prompt("t", "b", [("approve", "批准"), ("deny", "拒绝")], {"request_id": "CARD7", "risk": "R3"}) == "approve"
    assert sent[0]["request_id"] == "CARD7" and sent[0]["risk"] == "R3"


def test_permission_engine_untouched():
    assert permission.APPROVE == "approve"


# ── SC19：子任务只读分级、R1 额度与去重计费 ─────────────────────────────────

_SC19_TOKEN = "sc19-bridge-token-0123456789abcdef"
_SC19_PARENT_TOOLS = frozenset({"dispatch_subagent", "klieop_ops_call_tool"})


def _sc19_quota_ctx(ops):
    c = _ctx(ops, 2, ops_readonly=False)
    c.ops_bridge["token"] = _SC19_TOKEN
    port = ops.srv.server_port
    c.session_id = f"sc19-session-{port}"
    c.task_id = f"sc19-task-{port}"
    c.workspace = f"/tmp/sc19-workspace-{port}"
    c.allowed_tools = _SC19_PARENT_TOOLS
    c.authorized_scope = "sc19-scope"
    c.provider = _Sc19Provider()
    return c


def _sc19_prompt_recorder(asked):
    def prompt(*_args):
        asked.append(1)
        return "approve"
    return prompt


def _sc19_summary(raw):
    pairs = (
        ("SC19-SUB-R0-UNIQ", "查到库存 [来源:R0]"),
        ("SC19-SUB-R1-UNIQ", "核实计费 [来源:R1]"),
        ("SC19-SUB-CONC-UNIQ", "核实计费 [来源:R1]"),
        ("SC19-V1-R0-OK", "查到库存 [来源:R0]"),
        ("SC19-R0-OK", "查到结果 [来源:R0]"),
        ("SC19-R1-OK", "核实计费 [来源:R1]"),
        ("SC19-UNIQ-1", "核实计费 [来源:R1]"),
        ("SC19-CONC-UNIQ", "核实计费 [来源:R1]"),
        ("SC19-one", "核实参数一 [来源:R1]"),
        ("SC19-two", "核实参数二 [来源:R1]"),
    )
    for marker, text in pairs:
        if marker in raw:
            return text
    if "已拦截" in raw or "只读" in raw or "未获" in raw or "取消" in raw:
        return "已拦截 [来源:拒绝]"
    if '"ok": false' in raw or '"ok":false' in raw:
        return "调用未成功 [来源:失败]"
    return "调用已返回 [来源:其他]"


class _Sc19Provider:
    def __init__(self, args=None, *, by_task=None, tool="w"):
        self.args = args or {}
        self.by_task = by_task or {}
        self.tool = tool
        self.tool_lists = []
        self.receipts = []
        self._lock = threading.Lock()
        self._tls = threading.local()

    def begin(self, name, args):
        self._tls.params = (name, args)
        self._tls.receipt = None

    def end(self):
        receipt = getattr(self._tls, "receipt", None)
        self._tls.params = None
        self._tls.receipt = None
        return receipt

    def _pick(self, messages):
        text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        for key, spec in self.by_task.items():
            if key in text:
                return spec
        return {"name": self.tool, "arguments": self.args}

    def chat(self, messages, tools=None, **kw):
        names = [t["function"]["name"] for t in (tools or [])]
        with self._lock:
            self.tool_lists.append(names)
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if not tool_msgs:
            params = getattr(self._tls, "params", None)
            if params is None:
                spec = self._pick(messages)
            else:
                spec = {"name": params[0], "arguments": params[1]}
            return {"content": "", "tool_calls": [
                {"id": "sc19-tool-call", "name": "klieop_ops_call_tool", "arguments": spec}]}
        raw = str(tool_msgs[-1].get("content") or "")
        with self._lock:
            self.receipts.append(raw)
        self._tls.receipt = raw
        return {"content": _sc19_summary(raw), "tool_calls": []}


def _sc19_subagent_ctx(ops, provider, tmp_path, allowed_tools=_SC19_PARENT_TOOLS):
    tag = tmp_path.name
    c = at.ToolContext(provider=provider, session_id=f"sc19-session-{tag}",
                       task_id=f"sc19-task-{tag}", workspace=str(tmp_path),
                       allowed_tools=allowed_tools)
    c.authorized_scope = "sc19-scope"
    c.ops_bridge = {"base_url": ops.url, "token": _SC19_TOKEN, "version": 2}
    return c


def _sc19_operator_role():
    from cortex_agent import subagents
    return sorted(subagents._OPERATOR_TEMPLATE_NAMES)[0]  # noqa: SLF001


def _sc19_dispatch(ctx, task, *, role=None, tools=None, extra=None):
    args = {"task": task}
    if role is not None:
        args["role"] = role
    if tools is not None:
        args["tools"] = tools
    if extra:
        args.update(extra)
    return at.t_dispatch_subagent(args, ctx)


def _sc19_run(ctx, name, args):
    provider = ctx.provider
    provider.begin(name, args)
    try:
        task = f"查询{name}-{threading.get_ident()}"
        _sc19_dispatch(ctx, task, role="researcher", tools=["klieop_ops_call_tool"])
    finally:
        receipt = provider.end()
    return receipt


def _sc19_payload(text):
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def test_sc19_allocate_validation(ops, cortex_home):
    for units in (True, False, 0, -1, 1.5, "1", None):
        c = _sc19_quota_ctx(ops)
        assert ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=units) is None
        assert getattr(c, "ops_r1_quota", None) is None
    for sid in ("   ", "", 123, None):
        c = _sc19_quota_ctx(ops)
        assert ops_bridge.allocate_subagent_quota(c, snapshot_id=sid, units=1) is None
        assert getattr(c, "ops_r1_quota", None) is None
    for field, value in (("authorized_scope", ""), ("authorized_scope", None),
                         ("session_id", ""), ("task_id", ""), ("workspace", "")):
        c = _sc19_quota_ctx(ops)
        setattr(c, field, value)
        assert ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1) is None
        assert getattr(c, "ops_r1_quota", None) is None
    for case in ("v1", "missing_token", "missing_call_tool", "missing_dispatch"):
        c = _sc19_quota_ctx(ops)
        if case == "v1":
            c.ops_bridge["version"] = 1
        elif case == "missing_token":
            c.ops_bridge["token"] = ""
        elif case == "missing_call_tool":
            c.allowed_tools = frozenset({"dispatch_subagent"})
        else:
            c.allowed_tools = frozenset({"klieop_ops_call_tool"})
        assert ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1) is None
        assert getattr(c, "ops_r1_quota", None) is None
    c = _sc19_quota_ctx(ops)
    c.ops_readonly = True
    assert ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1) is None
    assert getattr(c, "ops_r1_quota", None) is None
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=3)
    assert q is c.ops_r1_quota and q.remaining == 3


def test_sc19_v1_readonly_allows_explicit_r0_nondestructive(ops):
    ops.reply["tools"] = {"ok": True, "tools": [
        {"name": "r", "title": "读", "destructive": False, "risk": "R0"}]}
    asked = []
    c = _ctx(ops, plan_mode=False)
    c.ops_readonly = True
    c.perm.prompt_fn = _sc19_prompt_recorder(asked)
    assert _call(c, "r")
    assert "call" in ops.paths() and not asked


def test_sc19_v1_readonly_refusals_never_call_or_ask(ops):
    bad = [
        {"ok": True, "tools": [{"name": "r", "destructive": False}]},
        {"ok": True, "tools": [{"name": "r", "destructive": False, "risk": "R1"}]},
        {"ok": True, "tools": [{"name": "r", "destructive": True, "risk": "R0"}]},
        {"ok": True, "tools": [{"name": "r", "destructive": False, "risk": "R2"}]},
        {"ok": False, "error": "x"},
        (500, {"detail": "x"}),
    ]
    for tools_reply in bad:
        ops.reply["tools"] = tools_reply
        asked = []
        c = _ctx(ops, plan_mode=False)
        c.ops_readonly = True
        c.perm.prompt_fn = _sc19_prompt_recorder(asked)
        assert _call(c, "r")
        assert "call" not in ops.paths() and not asked


def test_sc19_v2_readonly_allows_r0_without_quota(ops):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R0", "title": "查"}
    ops.reply["call"] = {"ok": True, "data": "SC19-R0-OK"}
    asked = []
    c = _ctx(ops, 2)
    c.ops_readonly = True
    c.perm.prompt_fn = _sc19_prompt_recorder(asked)
    out = _call(c, "r", {"k": 1})
    assert "SC19-R0-OK" in out and ops.paths().count("call") == 1 and not asked


def test_sc19_v2_readonly_refusals_no_call_no_card(ops):
    bad = [
        {"ok": True, "decision": "allow", "risk": "R1"},
        {"ok": True, "decision": "allow"},
        {"ok": True, "decision": "allow", "risk": "R2"},
        {"ok": True, "decision": "allow", "risk": "R3"},
        {"ok": True, "decision": "allow", "risk": "R9"},
        {"ok": True, "decision": "allow", "risk": "r0"},
        {"ok": True, "decision": "ask", "risk": "R0", "grant_id": "G"},
        {"ok": True, "decision": "deny", "risk": "R0"},
        {"ok": True, "risk": "R0"},
        {"ok": False, "decision": "allow", "risk": "R0", "error": "no"},
        {"decision": "allow", "risk": "R0"},
        {"ok": 1, "decision": "allow", "risk": "R0"},
    ]
    for prep in bad:
        ops.reply["prepare"] = prep
        asked = []
        c = _ctx(ops, 2)
        c.ops_readonly = True
        c.perm.prompt_fn = _sc19_prompt_recorder(asked)
        assert _call(c)
        assert "call" not in ops.paths() and not asked


def test_sc19_v2_readonly_r1_allowed_with_parent_quota(ops, cortex_home):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "data": "SC19-R1-OK"}
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
    assert q is not None
    asked = []
    c.perm.prompt_fn = _sc19_prompt_recorder(asked)
    out = _sc19_run(c, "w", {"x": 1})
    assert "SC19-R1-OK" in out and ops.paths().count("call") == 1
    assert q.remaining == 0 and not asked


def test_sc19_r1_self_grant_fields_rejected(ops, cortex_home):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "data": "SHOULD-NOT-CALL"}
    c = _sc19_quota_ctx(ops)
    c.ops_bridge.update({"ops_r1_quota": {"remaining": 5}, "r1_quota": 5})
    c.ops_context = {"ops_r1_quota": {"remaining": 5}, "r1_quota": 5}
    out = _sc19_run(c, "w", {"x": 1, "ops_r1_quota": {"remaining": 5}, "units": 5})
    assert out and getattr(c, "ops_r1_quota", None) is None
    assert "call" not in ops.paths()


def test_sc19_r1_sequential_same_snapshot_normalized_args_dedupe(ops, cortex_home):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "data": "SC19-UNIQ-1"}
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
    assert q is not None
    out1 = _sc19_run(c, "w", {"a": 1, "b": 2})
    out2 = _sc19_run(c, "w", {"b": 2, "a": 1})
    assert "SC19-UNIQ-1" in out1 and "SC19-UNIQ-1" in out2
    assert ops.paths().count("prepare") == 2 and ops.paths().count("call") == 1
    assert q.remaining == 0
    out3 = _sc19_run(c, "w", {"a": 9, "b": 2})
    assert "SC19-UNIQ-1" not in out3 and ops.paths().count("call") == 1
    c.ops_r1_quota = None
    out4 = _sc19_run(c, "w", {"a": 1, "b": 2})
    assert "SC19-UNIQ-1" not in out4 and ops.paths().count("call") == 1


def test_sc19_r1_concurrent_same_key_single_http_call(ops, cortex_home):
    from concurrent.futures import ThreadPoolExecutor
    barrier = threading.Barrier(2, timeout=10)

    def prep(_body):
        barrier.wait()
        return {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}

    ops.reply["prepare"] = prep
    ops.reply["call"] = {"ok": True, "data": "SC19-CONC-UNIQ"}
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
    assert q is not None
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(_sc19_run, c, "w", {"a": 1, "b": 2})
        f2 = ex.submit(_sc19_run, c, "w", {"b": 2, "a": 1})
        out1, out2 = f1.result(timeout=30), f2.result(timeout=30)
    assert "SC19-CONC-UNIQ" in out1 and "SC19-CONC-UNIQ" in out2
    assert ops.paths().count("prepare") == 2 and ops.paths().count("call") == 1
    assert q.remaining == 0


def test_sc19_r1_concurrent_different_args_single_unit_no_overspend(ops, cortex_home):
    from concurrent.futures import ThreadPoolExecutor
    barrier = threading.Barrier(2, timeout=10)

    def prep(_body):
        barrier.wait()
        return {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}

    ops.reply["prepare"] = prep
    ops.reply["call"] = lambda b: {"ok": True, "data": f"SC19-{b['arguments']['k']}"}
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
    assert q is not None
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(_sc19_run, c, "w", {"k": "one"})
        f2 = ex.submit(_sc19_run, c, "w", {"k": "two"})
        outs = [f1.result(timeout=30), f2.result(timeout=30)]
    assert q.remaining == 0 and ops.paths().count("call") == 1
    calls = [b for p, b in ops.calls if p == "call"]
    winner = calls[0]["arguments"]["k"]
    assert winner in ("one", "two") and any(f"SC19-{winner}" in o for o in outs)
    assert sum(f"SC19-{v}" in o for o in outs for v in ("one", "two")) == 1


def test_sc19_r1_revalidation_after_prepare_blocks_call(ops, cortex_home):
    allow = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    for case in ("revoke", "snapshot", "cancel"):
        c = _sc19_quota_ctx(ops)
        q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
        assert q is not None

        def prep(_body, _c=c, _case=case):
            if _case == "revoke":
                _c.ops_r1_quota = None
            elif _case == "snapshot":
                _c.task_id = "sc19-task-changed"
            else:
                _c.cancel_check = lambda: True
            return allow

        ops.reply["prepare"] = prep
        try:
            _sc19_run(c, "w", {"x": 1})
        except KeyboardInterrupt:
            pass
    assert ops.paths().count("prepare") == 3 and "call" not in ops.paths()


def test_sc19_r1_http_error_no_resend_no_refund(ops, cortex_home):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    for code, marker in ((500, "sc19-boom"), (504, "sc19-504-boom")):
        ops.reply["call"] = (code, {"detail": marker})
        c = _sc19_quota_ctx(ops)
        q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
        assert q is not None
        base_calls = ops.paths().count("call")
        out1 = _sc19_run(c, "w", {"x": 1})
        data1 = _sc19_payload(out1)
        assert data1.get("ok") is False and marker not in out1
        assert q.remaining == 0 and ops.paths().count("call") == base_calls + 1
        out2 = _sc19_run(c, "w", {"x": 1})
        data2 = _sc19_payload(out2)
        assert data2.get("ok") is False and marker not in out2
        assert ops.paths().count("call") == base_calls + 1
        c.ops_r1_quota = None
        assert ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1) is None
        out3 = _sc19_run(c, "w", {"x": 1})
        assert out3 and ops.paths().count("call") == base_calls + 1


def test_sc19_r1_pending_timeout_keeps_task_id_no_resend(ops, cortex_home):
    from cortex_agent import config
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "SC19-T9"}
    ops.reply["task"] = {"ok": True, "pending": True, "task_id": "SC19-T9"}
    config.set_setting("ops_task_timeout", 0.1)
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
    assert q is not None
    out1 = _sc19_run(c, "w", {"x": 1})
    data1 = _sc19_payload(out1)
    assert data1.get("ok") is False and "SC19-T9" in out1
    assert ops.paths().count("call") == 1 and q.remaining == 0
    assert any(p == "task" and b.get("task_id") == "SC19-T9" for p, b in ops.calls)
    out2 = _sc19_run(c, "w", {"x": 1})
    data2 = _sc19_payload(out2)
    assert data2.get("ok") is False and "SC19-T9" in out2
    assert ops.paths().count("call") == 1


def test_sc19_r1_cross_task_mismatch_rejected(ops, cortex_home):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "T0"}
    ops.reply["task"] = {"ok": True, "task_id": "T1", "result": "BAD-CROSS-TASK"}
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=1)
    assert q is not None
    out1 = _sc19_run(c, "w", {"x": 1})
    out2 = _sc19_run(c, "w", {"x": 1})
    for out in (out1, out2):
        data = _sc19_payload(out)
        assert data.get("ok") is False
        assert "T0" in out and "T1" not in out and "BAD-CROSS-TASK" not in out
    assert ops.paths().count("call") == 1 and q.remaining == 0


def test_sc19_six_bridge_paths_real_http(ops):
    seen = []
    base = ops.srv.RequestHandlerClass

    class Rec(base):
        def do_POST(self):
            seen.append(self.path)
            super().do_POST()

    ops.srv.RequestHandlerClass = Rec
    ops.url = f"http://127.0.0.1:{ops.srv.server_port}/api/cortex-agent-bridge"
    ops.reply["tools"] = {"ok": True, "tools": [
        {"name": "mail.send", "board": "买家来信", "title": "发送回复", "risk": "R0",
         "parameters": {"properties": {}, "required": []}}]}
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R0", "title": "发信"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "SC19-TASK"}
    ops.reply["task"] = {"ok": True, "result": "SC19-TASK-DONE"}
    ops.reply["result"] = {"ok": True, "result_id": "SC19-RID", "items": [{"id": "R1"}]}
    c = _ctx(ops, 2)
    tools_out = at.dispatch("klieop_ops_list_tools", {"query": "回信"}, c)
    call_out = _call(c, "mail.send", {"mid": "m1"})
    res_out = ops_bridge.read_result(c, {"result_id": "SC19-RID", "offset": 1, "limit": 2})
    ops_bridge.release(c.ops_bridge)
    for t in threading.enumerate():
        if t.name == "ops-bridge-release":
            t.join(5)
    assert "mail.send" in tools_out and "SC19-TASK-DONE" in call_out and "SC19-RID" in res_out
    names = ("tools", "prepare", "call", "task", "result", "release")
    assert seen == [f"/api/cortex-agent-bridge/{n}" for n in names]


def test_sc19_subagent_r0_default_without_quota_through_real_http(ops, cortex_home, tmp_path):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R0", "title": "查库存"}
    ops.reply["call"] = {"ok": True, "data": "SC19-SUB-R0-UNIQ"}
    prov = _Sc19Provider({"sku": "A1"})
    ctx = _sc19_subagent_ctx(ops, prov, tmp_path)
    out = _sc19_dispatch(ctx, "查库存", role=_sc19_operator_role(), tools=["klieop_ops_call_tool"])
    assert "查到库存 [来源:R0]" in out
    assert "SC19-SUB-R0-UNIQ" not in out
    assert prov.receipts and "SC19-SUB-R0-UNIQ" in prov.receipts[-1]
    assert prov.tool_lists and set(prov.tool_lists[0]) == {"klieop_ops_call_tool"}
    assert ops.paths().count("prepare") == 1 and ops.paths().count("call") == 1
    assert getattr(ctx, "ops_r1_quota", None) is None


def test_sc19_subagent_r1_without_quota_refused_zero_call(ops, cortex_home, tmp_path):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "data": "SHOULD-NOT-CALL"}
    prov = _Sc19Provider({"x": 1})
    ctx = _sc19_subagent_ctx(ops, prov, tmp_path)
    out = _sc19_dispatch(ctx, "查额度", role=_sc19_operator_role(), tools=["klieop_ops_call_tool"])
    assert "call" not in ops.paths() and "SHOULD-NOT-CALL" not in out
    assert "已拦截 [来源:拒绝]" in out
    assert prov.tool_lists and "klieop_ops_call_tool" in prov.tool_lists[0]
    assert prov.receipts and "已拦截" in prov.receipts[-1]


def test_sc19_subagent_r1_with_quota_succeeds_and_reuses_snapshot_result(ops, cortex_home, tmp_path):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "data": "SC19-SUB-R1-UNIQ"}
    prov = _Sc19Provider({"x": 1})
    ctx = _sc19_subagent_ctx(ops, prov, tmp_path)
    q = ops_bridge.allocate_subagent_quota(ctx, snapshot_id="inventory-v1", units=1)
    assert q is not None
    role = _sc19_operator_role()
    out1 = _sc19_dispatch(ctx, "第一次查", role=role, tools=["klieop_ops_call_tool"])
    out2 = _sc19_dispatch(ctx, "第二次查", role=role, tools=["klieop_ops_call_tool"])
    assert "核实计费 [来源:R1]" in out1 and "核实计费 [来源:R1]" in out2
    assert "SC19-SUB-R1-UNIQ" not in out1 and "SC19-SUB-R1-UNIQ" not in out2
    assert len(prov.receipts) == 2 and all("SC19-SUB-R1-UNIQ" in r for r in prov.receipts)
    assert ops.paths().count("prepare") == 2 and ops.paths().count("call") == 1
    assert q.remaining == 0


def test_sc19_subagent_forged_quota_fields_refused(ops, cortex_home, tmp_path):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "data": "SHOULD-NOT-CALL"}
    prov = _Sc19Provider({"x": 1, "ops_r1_quota": {"remaining": 9}, "units": 9})
    ctx = _sc19_subagent_ctx(ops, prov, tmp_path)
    ctx.ops_context = {"ops_r1_quota": {"remaining": 9}, "r1_quota": 9}
    ctx.ops_bridge.update({"ops_r1_quota": {"remaining": 9}, "r1_quota": 9})
    out = _sc19_dispatch(ctx, "查额度", role=_sc19_operator_role(), tools=["klieop_ops_call_tool"],
                         extra={"ops_r1_quota": {"remaining": 9}, "units": 9})
    assert "call" not in ops.paths() and "SHOULD-NOT-CALL" not in out
    assert "已拦截 [来源:拒绝]" in out
    assert prov.receipts and "已拦截" in prov.receipts[-1]


def test_sc19_subagent_mount_gates(ops, cortex_home, tmp_path):
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R0"}
    ops.reply["call"] = {"ok": True, "data": "SHOULD-NOT-MOUNT"}
    op_role = _sc19_operator_role()
    variants = ("request_empty", "parent_missing_call", "parent_missing_dispatch",
                "parent_none", "no_bridge", "unknown_role")
    for variant in variants:
        allowed = set(_SC19_PARENT_TOOLS)
        allowed_arg = None
        tools = ["klieop_ops_call_tool"]
        role = op_role
        if variant == "request_empty":
            tools = []
        elif variant == "parent_missing_call":
            allowed.discard("klieop_ops_call_tool")
        elif variant == "parent_missing_dispatch":
            allowed.discard("dispatch_subagent")
        elif variant == "unknown_role":
            role = "sc19-no-such-role"
        if variant != "parent_none":
            allowed_arg = frozenset(allowed)
        prov = _Sc19Provider({})
        ctx = _sc19_subagent_ctx(ops, prov, tmp_path, allowed_tools=allowed_arg)
        if variant == "no_bridge":
            ctx.ops_bridge = {}
        out = _sc19_dispatch(ctx, f"查库存{variant}", role=role, tools=tools)
        assert out
        assert all("klieop_ops_call_tool" not in names for names in prov.tool_lists)
    assert not ops.calls


def test_sc19_subagent_v1_explicit_r0_read_allowed_missing_risk_blocked(ops, cortex_home, tmp_path):
    ops.reply["call"] = {"ok": True, "data": "SC19-V1-R0-OK"}
    ops.reply["tools"] = {"ok": True, "tools": [
        {"name": "r", "title": "读", "destructive": False, "risk": "R0"}]}
    prov1 = _Sc19Provider({"sku": "A1"}, tool="r")
    ctx1 = _sc19_subagent_ctx(ops, prov1, tmp_path)
    ctx1.ops_bridge["version"] = 1
    out1 = _sc19_dispatch(ctx1, "查库存", role=_sc19_operator_role(), tools=["klieop_ops_call_tool"])
    assert "查到库存 [来源:R0]" in out1
    assert "SC19-V1-R0-OK" not in out1
    assert prov1.receipts and "SC19-V1-R0-OK" in prov1.receipts[-1]
    assert ops.paths().count("call") == 1
    ops.reply["tools"] = {"ok": True, "tools": [
        {"name": "r", "title": "读", "destructive": False}]}
    prov2 = _Sc19Provider({"sku": "A1"}, tool="r")
    ctx2 = _sc19_subagent_ctx(ops, prov2, tmp_path)
    ctx2.ops_bridge["version"] = 1
    out2 = _sc19_dispatch(ctx2, "查库存", role=_sc19_operator_role(), tools=["klieop_ops_call_tool"])
    assert "已拦截 [来源:拒绝]" in out2
    assert prov2.receipts and "已拦截" in prov2.receipts[-1]
    assert ops.paths().count("call") == 1


def test_sc19_subagent_r1_concurrent_tasks_share_snapshot_dedupe(ops, cortex_home, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    barrier = threading.Barrier(2, timeout=10)

    def prep(_body):
        barrier.wait()
        return {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}

    ops.reply["prepare"] = prep
    ops.reply["call"] = {"ok": True, "data": "SC19-SUB-CONC-UNIQ"}
    by_task = {
        "并发甲": {"name": "w", "arguments": {"a": 1, "b": 2}},
        "并发乙": {"name": "w", "arguments": {"b": 2, "a": 1}},
    }
    prov = _Sc19Provider(by_task=by_task)
    ctx = _sc19_subagent_ctx(ops, prov, tmp_path)
    q = ops_bridge.allocate_subagent_quota(ctx, snapshot_id="inventory-v1", units=1)
    assert q is not None
    role = _sc19_operator_role()
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(_sc19_dispatch, ctx, "查询并发甲", role=role, tools=["klieop_ops_call_tool"])
        f2 = ex.submit(_sc19_dispatch, ctx, "查询并发乙", role=role, tools=["klieop_ops_call_tool"])
        out1, out2 = f1.result(timeout=60), f2.result(timeout=60)
    assert "核实计费 [来源:R1]" in out1 and "核实计费 [来源:R1]" in out2
    assert "SC19-SUB-CONC-UNIQ" not in out1 and "SC19-SUB-CONC-UNIQ" not in out2
    assert len(prov.receipts) == 2 and all("SC19-SUB-CONC-UNIQ" in r for r in prov.receipts)
    assert ops.paths().count("prepare") == 2 and ops.paths().count("call") == 1
    assert q.remaining == 0


def test_sc19_step_mode_dispatch_still_blocked(ops, cortex_home, tmp_path):
    prov = _Sc19Provider({})
    ctx = _sc19_subagent_ctx(ops, prov, tmp_path)
    ctx.step_mode = True
    out = _sc19_dispatch(ctx, "查库存", role=_sc19_operator_role(), tools=["klieop_ops_call_tool"])
    assert "step_mode" in out and not prov.tool_lists and not ops.calls


@pytest.mark.parametrize("phase", ["call", "task"])
def test_sc19_r1_fix_revoked_pending_keeps_original_but_hides_it(ops, cortex_home, phase):
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=2)
    assert q is not None
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    original = {"ok": True, "pending": True, "task_id": "ORIGINAL-77131"}
    wrong = {"ok": True, "task_id": "WRONG-89263", "result": "NOT-AUTHORIZED"}

    def revoke_call(_body):
        c.ops_r1_quota = None
        return original

    def revoke_task(_body):
        c.ops_r1_quota = None
        return wrong

    if phase == "call":
        ops.reply["call"] = revoke_call
        ops.reply["task"] = wrong
        expected = ["prepare", "call"]
    else:
        ops.reply["call"] = original
        ops.reply["task"] = revoke_task
        expected = ["prepare", "call", "task"]
    prov = _Sc19Provider(args={"probe": "sc19-fix-r1"})
    c.provider = prov
    out = _sc19_dispatch(c, "查询库存", role="researcher", tools=["klieop_ops_call_tool"])
    assert ops.paths() == expected
    assert q.remaining == 1
    assert "ORIGINAL-77131" in repr(vars(q))
    assert len(prov.receipts) == 1
    assert _sc19_payload(prov.receipts[0]).get("ok") is False
    for marker in ("ORIGINAL-77131", "WRONG-89263", "NOT-AUTHORIZED"):
        assert marker not in out and marker not in prov.receipts[0]
        assert marker not in repr(prov.receipts)


@pytest.mark.parametrize("revoke", [True, False])
def test_sc19_r1_fix_same_args_downgrade_blocked_then_independent_r0(ops, cortex_home, revoke):
    c = _sc19_quota_ctx(ops)
    q = ops_bridge.allocate_subagent_quota(c, snapshot_id="inventory-v1", units=2)
    assert q is not None
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R1", "title": "耗额度"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "FIRST-21001"}
    ops.reply["task"] = {"ok": True, "task_id": "WRONG-32002", "result": "DENIED-43003"}
    first_args = {"probe": "FIRST-ARG-54004"}
    out1 = _sc19_run(c, "w", first_args)
    assert _sc19_payload(out1).get("ok") is False
    assert "FIRST-21001" in out1 and "FIRST-21001" in repr(vars(q))
    assert "WRONG-32002" not in out1 and "DENIED-43003" not in out1
    assert ops.paths().count("call") == 1 and q.remaining == 1
    if revoke:
        c.ops_r1_quota = None
    ops.reply["prepare"] = {"ok": True, "decision": "allow", "risk": "R0", "title": "只读"}
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "NEW-SECOND-CALL", "result": "SECOND-DATA-65005"}
    out2 = _sc19_run(c, "w", first_args)
    assert _sc19_payload(out2).get("ok") is False
    assert "NEW-SECOND-CALL" not in out2 and "SECOND-DATA-65005" not in out2
    assert "NEW-SECOND-CALL" not in repr(c.provider.receipts)
    assert ops.paths().count("call") == 1 and q.remaining == 1
    ops.reply["call"] = {"ok": True, "pending": True, "task_id": "THIRD-81007"}
    ops.reply["task"] = {"ok": True, "task_id": "THIRD-81007", "result": "THIRD-UNIQ-92008"}
    out3 = _sc19_run(c, "w", {"probe": "THIRD-ARG-76006"})
    assert _sc19_payload(out3).get("ok") is True
    assert "THIRD-UNIQ-92008" in out3
    call_bodies = [body for path, body in ops.calls if path == "call"]
    assert len(call_bodies) == 2 and q.remaining == 1
    assert "FIRST-ARG-54004" in json.dumps(call_bodies[0])
    assert "THIRD-ARG-76006" in json.dumps(call_bodies[1])
    assert "NEW-SECOND-CALL" not in json.dumps(call_bodies)
