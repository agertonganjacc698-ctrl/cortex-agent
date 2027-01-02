"""MCP writeActions templates and validation."""
from __future__ import annotations

import io
import json
import multiprocessing
import os
import sys

import pytest

from cortex_agent import audit, config, executor, locking, memory_lock
from cortex_agent.actions import Action
from cortex_agent.mcp_client import MCPError


def test_mcp_write_template_validates():
    from cortex_agent import mcp_write

    spec = dict(mcp_write.WRITE_ACTIONS_TEMPLATE)
    assert mcp_write.validate_spec(spec) == []
    text = mcp_write.template_json()
    assert "negative_rollback" in text
    assert "{search_term}" in text


def test_mcp_write_validation_errors():
    from cortex_agent import mcp_write

    errors = mcp_write.validate_spec({"writeActions": {"negative": {"args": {}}}})
    assert "writeActions.negative.tool 为空" in errors
    assert "缺少 writeActions.bid" in errors


def test_cli_mcp_template_and_validate(cortex_home, capsys):
    from cortex_agent import config, mcp_write
    from cortex_agent.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["mcp", "template"])
    assert args.func(args) == 0
    assert "writeActions" in capsys.readouterr().out

    config.mcp_set_server("writer", {"transport": "http", "url": "http://x", **mcp_write.WRITE_ACTIONS_TEMPLATE})
    args = parser.parse_args(["mcp", "validate", "writer"])
    assert args.func(args) == 0
    assert "OK MCP 写入映射" in capsys.readouterr().out


def test_mcp_data_source_suggestion():
    from cortex_agent import mcp_source

    result = {
        "structuredContent": {
            "data": {
                "rows": [{
                    "date": "2026-06-01",
                    "asin": "B0X",
                    "campaignName": "SP Auto",
                    "searchTerm": "karaoke machine",
                    "clicks": 12,
                    "spend": 8.5,
                    "orders": 1,
                    "sales": 39.99,
                }]
            }
        }
    }
    suggestion = mcp_source.suggest_data_source("get_report", {"asin": "{asin}"}, result)
    ds = suggestion["dataSource"]
    assert ds["rows_path"] == "data.rows"
    assert ds["field_map"]["ASIN"] == "asin"
    assert ds["field_map"]["Customer Search Term"] == "searchTerm"
    assert suggestion["coverage"]["mapped"] >= 7


def test_cli_mcp_suggest(cortex_home, monkeypatch, capsys):
    from cortex_agent import config, mcp_client
    from cortex_agent.cli import build_parser

    config.mcp_set_server("reporter", {"transport": "http", "url": "http://mcp.test"})
    calls = []

    def fake_rpc(self, method, params=None):
        calls.append(method)
        if method == "initialize":
            return {}
        if method == "tools/call":
            return {
                "structuredContent": {
                    "data": {
                        "rows": [{
                            "date": "2026-06-01",
                            "asin": "B0X",
                            "campaignName": "SP Auto",
                            "searchTerm": "karaoke machine",
                            "clicks": 12,
                            "spend": 8.5,
                            "orders": 1,
                            "sales": 39.99,
                        }]
                    }
                }
            }
        return {}

    monkeypatch.setattr(mcp_client.MCPClient, "_rpc", fake_rpc)
    monkeypatch.setattr(mcp_client.MCPClient, "_notify", lambda *a, **k: None)
    parser = build_parser()
    args = parser.parse_args(["mcp", "suggest", "reporter", "get_report", "--args", '{"asin":"{asin}"}'])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "MCP dataSource 映射建议" in out
    assert '"rows_path": "data.rows"' in out
    assert '"Customer Search Term": "searchTerm"' in out
    assert calls[:2] == ["initialize", "tools/call"]


def test_mcp_stdio_client(tmp_path):
    from cortex_agent.mcp_client import MCPClient

    server = tmp_path / "server.py"
    server.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg=json.loads(line)\n"
        "    if 'id' not in msg:\n"
        "        continue\n"
        "    method=msg.get('method')\n"
        "    if method=='initialize':\n"
        "        result={'serverInfo': {'name': 'fake'}}\n"
        "    elif method=='tools/list':\n"
        "        result={'tools': [{'name': 'echo', 'description': 'Echo'}]}\n"
        "    elif method=='tools/call':\n"
        "        result={'structuredContent': {'ok': True, 'args': msg['params']['arguments']}}\n"
        "    else:\n"
        "        result={}\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':result}), flush=True)\n",
        encoding="utf-8",
    )
    client = MCPClient({"transport": "stdio", "command": sys.executable, "args": [str(server)]})
    try:
        assert client.initialize()["serverInfo"]["name"] == "fake"
        assert client.list_tools()[0]["name"] == "echo"
        assert client.call_tool("echo", {"x": 1})["structuredContent"]["args"]["x"] == 1
    finally:
        client.close()


def test_mcp_doctor(cortex_home, capsys):
    from cortex_agent import config, mcp_status, mcp_write
    from cortex_agent.cli import build_parser

    config.mcp_set_server("stdio", {"transport": "stdio", "command": sys.executable, **mcp_write.WRITE_ACTIONS_TEMPLATE})
    config.mcp_set_server("broken", {"transport": "http"})

    rows = mcp_status.status()
    assert any(r["name"] == "stdio" and r["ok"] for r in rows)
    assert any(r["name"] == "broken" and not r["ok"] for r in rows)
    assert "MCP Doctor" in mcp_status.render(rows)

    parser = build_parser()
    args = parser.parse_args(["mcp", "doctor"])
    assert args.func(args) == 1
    assert "missing_url" in capsys.readouterr().out


def test_mcp_doctor_security_hints():
    from cortex_agent import mcp_status, mcp_write

    row = mcp_status.check_server("plain", {
        "transport": "http",
        "url": "http://mcp.example",
        "headers": {"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz"},
    })
    assert not row["ok"]
    assert "auth_over_plain_http" in row["security"]
    assert any("https" in tip for tip in row["suggestions"])

    missing = mcp_status.check_server("local", {"transport": "stdio", "command": "definitely-missing-mcp-bin"})
    assert not missing["ok"]
    assert "stdio_command_not_found" in missing["security"]

    writer = mcp_status.check_server("writer", {"transport": "http", "url": "https://mcp.example", **mcp_write.WRITE_ACTIONS_TEMPLATE})
    assert writer["ok"]
    assert any("--execute" in tip for tip in writer["suggestions"])
    rendered = mcp_status.render([row, writer])
    assert "security=auth_over_plain_http" in rendered
    assert "writeActions 已配置" in rendered


def test_cortex_mcp_server_lists_and_calls_readonly_tools(cortex_home):
    from cortex_agent import mcp_server, task_runner, traces

    tools = mcp_server.list_tools()
    names = {tool["name"] for tool in tools}
    assert "cortex_knowledge_search" in names
    assert "cortex_code_plan" in names
    assert "cortex_code_bundle" in names
    assert "cortex_task_list" in names
    assert "cortex_task_detail" in names
    assert "cortex_task_resume" in names
    assert "cortex_trace_list" in names
    assert "cortex_trace_stats" in names
    assert "execute_actions" not in names

    task = task_runner.create("MCP task", steps=["inspect", "finish"])
    task_runner.start_next(task["id"])
    traces.record("mcp-session", "turn-1", "tool_call", "knowledge_search", ok=True, duration_ms=5, summary="ok")
    traces.record("mcp-session", "turn-1", "tool_call", "bad_tool", ok=False, duration_ms=7, summary="fail")

    init = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["name"] == "cortex-agent"

    listed = mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert any(tool["name"] == "cortex_retrieval_search" for tool in listed["result"]["tools"])
    assert any(tool["name"] == "cortex_code_bundle" for tool in listed["result"]["tools"])

    called = mcp_server.handle_message({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "cortex_knowledge_search", "arguments": {"query": "否词", "limit": 2}},
    })
    assert called["result"]["structuredContent"]["ok"] is True
    assert called["result"]["structuredContent"]["results"]
    assert called["result"]["isError"] is False

    tasks = mcp_server.handle_message({
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "cortex_task_list", "arguments": {"limit": 5}},
    })
    assert any(row["id"] == task["id"] for row in tasks["result"]["structuredContent"]["tasks"])

    detail = mcp_server.handle_message({
        "jsonrpc": "2.0",
        "id": 6,
        "method": "tools/call",
        "params": {"name": "cortex_task_detail", "arguments": {"id": task["id"]}},
    })
    assert detail["result"]["structuredContent"]["task"]["id"] == task["id"]

    resume = mcp_server.handle_message({
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "cortex_task_resume", "arguments": {"id": task["id"]}},
    })
    assert "Cortex Task Resume" in resume["result"]["structuredContent"]["resume"]
    assert resume["result"]["structuredContent"]["next_step"]["title"] == "inspect"

    trace_rows = mcp_server.handle_message({
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {"name": "cortex_trace_list", "arguments": {"session_id": "mcp-session", "limit": 5}},
    })
    assert len(trace_rows["result"]["structuredContent"]["traces"]) == 2

    trace_stats = mcp_server.handle_message({
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": "cortex_trace_stats", "arguments": {"limit": 10}},
    })
    assert trace_stats["result"]["structuredContent"]["stats"]["failures"] >= 1

    missing = mcp_server.handle_message({
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {"name": "cortex_missing", "arguments": {}},
    })
    assert missing["result"]["isError"] is True


def test_cortex_mcp_server_stdio_loop(cortex_home):
    from cortex_agent import mcp_server

    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n" +
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
    )
    stdout = io.StringIO()
    assert mcp_server.serve_stdio(stdin, stdout) == 0
    rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert rows[0]["result"]["serverInfo"]["name"] == "cortex-agent"
    assert any(tool["name"] == "cortex_health" for tool in rows[1]["result"]["tools"])


def test_cli_mcp_self_config(cortex_home, capsys):
    from cortex_agent.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["mcp", "self-config"])
    assert args.func(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["transport"] == "stdio"
    assert data["args"] == ["mcp", "serve"]


# SC28 执行层。唯一的外部执行器是下面的内存桩，账本仍使用真实临时文件。
class _Gateway:
    def __init__(self):
        self.requests = self.effects = self.queries = 0
        self.apply = True
        self.reply = {"content": [{"type": "text", "text": "done"}]}

    def initialize(self):
        pass

    def call_tool(self, name, args):
        self.requests += 1
        self.effects += int(self.apply)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def close(self):
        pass

    def query(self):
        self.queries += 1
        return self.effects


@pytest.fixture
def gateway(cortex_home, monkeypatch):
    config.mcp_set_server("mock", {
        "transport": "http", "url": "http://127.0.0.1:9/mcp",
        "writeActions": {
            "negative": {"tool": "deny", "args": {"q": "{search_term}"}},
            "negative_rollback": {"tool": "undo", "args": {"q": "{search_term}"}},
        },
    })
    fake = _Gateway()
    monkeypatch.setattr(executor, "MCPClient", lambda spec: fake)
    return fake


def _submit(term="item", **kwargs):
    return executor.execute(Action(kind="negative", search_term=term, **kwargs), "mock", dry_run=False)


@pytest.mark.parametrize("acquired", [True, False])
def test_executor_fallback_lock(gateway, monkeypatch, acquired):
    # 模拟没有 fcntl 的平台。能取得 OS 锁才可以写。
    from contextlib import nullcontext

    attempts = []

    def lock(path, timeout):
        attempts.append(path)
        return nullcontext(acquired)

    monkeypatch.setattr(locking, "fcntl", None)
    monkeypatch.setattr(memory_lock, "_flock", lock)
    result = _submit()
    assert result["ok"] is acquired
    assert attempts and len(set(attempts)) == 1
    assert gateway.requests == gateway.effects == int(acquired)
    if not acquired:
        assert result["reason"] == "audit_failed" and not audit.load_all()


class TestSingleSubmission:

    def test_oauth_challenge_does_not_repeat_write(self, cortex_home, monkeypatch):
        import httpx
        from cortex_agent import mcp_client, mcp_oauth

        config.mcp_set_server("mock", {"url": "http://127.0.0.1:9/mcp",
                                      "writeActions": {"negative": {"tool": "deny"}}})
        sent = []

        def challenge(self, body):
            sent.append(body["method"])
            if len(sent) == 1:
                return httpx.Response(401)
            return {"result": {"content": [{"type": "text", "text": "done"}]}}

        monkeypatch.setattr(mcp_client.MCPClient, "initialize", lambda self: {})
        monkeypatch.setattr(executor.MCPClient, "_stream_call", challenge)
        monkeypatch.setattr(mcp_oauth, "token", lambda url: "mock")
        monkeypatch.setattr(mcp_oauth, "refresh", lambda url: True)
        result = _submit()
        assert sent == ["tools/call"]
        assert not result["ok"] and result["requires_recheck"]

    @pytest.mark.parametrize("transport,case", [
        (transport, case)
        for transport in ("http", "sse")
        for case in ("valid", "missing", "different", "float", "missing_text")
    ] + [("http", "redirect")])
    def test_write_response_envelope(self, cortex_home, monkeypatch, transport, case):
        import httpx
        from cortex_agent import mcp_client

        config.mcp_set_server("mock", {"url": "http://127.0.0.1:9/mcp",
                                      "writeActions": {"negative": {"tool": "deny"}}})
        sent = []

        def respond(self, body):
            sent.append(body["method"])
            block = {"type": "text", "text": "done"}
            data = {"jsonrpc": "2.0", "id": body["id"], "result": {"content": [block]}}
            if case == "missing":
                del data["id"]
            elif case == "different":
                data["id"] += 1
            elif case == "float":
                data["id"] = float(data["id"])
            elif case == "missing_text":
                del block["text"]
            if transport == "sse":
                return data
            return httpx.Response(302 if case == "redirect" else 200, json=data)

        monkeypatch.setattr(mcp_client.MCPClient, "initialize", lambda self: {})
        monkeypatch.setattr(executor.MCPClient, "_stream_call", respond)
        first, second = _submit(), _submit()
        if case == "valid":
            assert first["ok"] and second["reason"] == "duplicate"
        else:
            self._assert_unknown(first, second)
        assert sent == ["tools/call"]

    @pytest.mark.parametrize("sse", [False, True])
    @pytest.mark.parametrize("status", [200, 201, 302, 401])
    def test_write_http_status_before_body(self, cortex_home, monkeypatch, sse, status):
        from contextlib import contextmanager

        import httpx
        from cortex_agent import mcp_oauth

        config.mcp_set_server("mock", {"url": "http://127.0.0.1:9/mcp",
                                      "writeActions": {"negative": {"tool": "deny"}}})
        sent = []

        @contextmanager
        def stream(method, url, **kwargs):
            body = kwargs["json"]
            sent.append(body["method"])
            assert not kwargs.get("follow_redirects")
            reply = {"jsonrpc": "2.0", "id": body["id"],
                     "result": {"content": [{"type": "text", "text": "done"}]}}
            if sse:
                progress = {"jsonrpc": "2.0", "method": "notifications/progress"}
                events = f"data: {json.dumps(progress)}\n\ndata: {json.dumps(reply)}\n\n"
                yield httpx.Response(status, headers={"Content-Type": "text/event-stream"}, text=events)
            else:
                yield httpx.Response(status, json=reply)

        monkeypatch.setattr(executor.MCPClient, "initialize", lambda self: {})
        monkeypatch.setattr(mcp_oauth, "token", lambda url: "mock")
        monkeypatch.setattr(mcp_oauth, "refresh", lambda url: True)
        monkeypatch.setattr(httpx, "stream", stream)
        first, second = _submit(), _submit()
        if status in (200, 201):
            assert first["ok"] and second["reason"] == "duplicate"
        else:
            self._assert_unknown(first, second)
        assert sent == ["tools/call"]

    @staticmethod
    def _assert_unknown(first, second):
        for res in (first, second):
            assert not res["ok"] and res["write_state"] == "unknown" and res["requires_recheck"]
        assert first["intent_id"] == second["intent_id"]
        intent, result = audit.load_all()
        assert not executor.rollback(intent["id"])["ok"]
        assert not executor.rollback(result["id"])["ok"]

    def test_success(self, gateway):
        first, second = _submit(), _submit()
        assert gateway.requests == gateway.effects == 1
        assert first["ok"] and second["reason"] == "duplicate"
        assert first["idempotency_key"] == second["idempotency_key"]
        assert audit.get(first["audit_id"])["intent_id"] == first["intent_id"]
        assert executor.rollback(first["audit_id"])["ok"]
        assert executor.rollback(first["audit_id"])["reason"] == "duplicate"
        assert gateway.requests == gateway.effects == 2

    @pytest.mark.parametrize("applied", [False, True])
    def test_lost_receipt(self, gateway, applied):
        gateway.apply = applied
        gateway.reply = MCPError("lost receipt")
        first, second = _submit(), _submit()
        assert (gateway.requests, gateway.effects, gateway.queries) == (1, int(applied), 0)
        intent, result = audit.load_all()
        assert result["intent_id"] == intent["id"] and result["write_state"] == "unknown"
        for response in (first, second):
            assert not response["ok"] and response["write_state"] == "unknown"
            assert response["requires_recheck"] and "禁止重发" in response["detail"]
            assert response["intent_id"] == intent["id"]
            assert response["idempotency_key"] == intent["idem"]
        assert not executor.rollback(intent["id"])["ok"]
        assert not executor.rollback(result["id"])["ok"]
        # 由测试模拟另行授权的回查，不能拿桩的内部状态替执行器决定成功或失败。
        assert gateway.query() == int(applied)
        assert not _submit()["ok"]
        assert gateway.requests == gateway.queries == 1

    @pytest.mark.parametrize("reply", [
        None, {}, {"isError": True, "content": []}, {"content": [None]},
        {"content": [], "structuredContent": {"ok": False}},
        {"content": [{"type": "text", "text": 123}]}, {"content": [{"type": "image"}]},
    ])
    def test_untrusted_reply(self, gateway, reply):
        gateway.reply = reply
        self._assert_unknown(_submit(), _submit())
        assert gateway.requests == 1

    def test_no_dispatch(self, gateway, monkeypatch):
        assert executor.execute(Action(kind="negative", search_term="item"), "mock")["dry_run"]
        assert not _submit(blocked=True)["ok"]

        def fail(entry):
            raise OSError("disk full")

        monkeypatch.setattr(audit, "record", fail)
        assert _submit()["reason"] == "audit_failed"
        assert gateway.requests == gateway.effects == 0
        assert not audit.load_all()

    def test_init_failure_is_proven_before_send(self, gateway, monkeypatch):
        def fail():
            raise MCPError("offline")

        with monkeypatch.context() as patch:
            patch.setattr(gateway, "initialize", fail)
            assert _submit()["write_state"] == "not_sent"
        assert gateway.requests == 0
        assert _submit()["ok"]
        assert gateway.requests == 1

    def test_written_but_audit_unavailable(self, gateway, monkeypatch):
        record = audit.record

        def fail_after_write(entry):
            if entry["phase"] == "result":
                raise OSError("disk full")
            return record(entry)

        monkeypatch.setattr(audit, "record", fail_after_write)
        first = _submit()
        assert first["write_state"] == "written_unsettled" and first["requires_recheck"]
        assert not first["ok"] and first["result"] == gateway.reply
        assert audit.get(first["intent_id"])["phase"] == "intent"
        assert not _submit()["ok"]
        assert gateway.requests == gateway.effects == 1

    def test_rollback_lost_receipt(self, gateway):
        aid = _submit()["audit_id"]
        gateway.reply = TimeoutError("late")
        first, second = executor.rollback(aid), executor.rollback(aid)
        assert first["write_state"] == second["write_state"] == "unknown"
        assert first["intent_id"] == second["intent_id"]
        assert gateway.requests == gateway.effects == 2  # 一次正向，一次补偿，无重复补偿

    def test_later_init_failure_cannot_cancel_uncertainty(self, gateway):
        key = executor._idem_key("execute", "mock", "deny", {"q": "item"})
        earlier = audit.record({"phase": "intent", "idem": key})
        later = audit.record({"phase": "intent", "idem": key})
        audit.record({"phase": "result", "idem": key, "intent_id": later,
                      "outcome": "failed", "write_state": "not_sent"})
        assert _submit()["intent_id"] == earlier
        assert gateway.requests == 0

    def test_lost_receipt_and_audit_failure(self, gateway, monkeypatch):
        record = audit.record

        def fail_result(entry):
            if entry["phase"] == "result":
                raise OSError("disk full")
            return record(entry)

        monkeypatch.setattr(audit, "record", fail_result)
        gateway.reply = TimeoutError("lost")
        first, second = _submit(), _submit()
        assert first["write_state"] == second["write_state"] == "unknown"
        assert first["intent_id"] == second["intent_id"]
        assert gateway.requests == 1

    def test_legacy_success_and_rollback(self, gateway):
        aid = audit.record({"server": "mock", "kind": "negative", "tool": "deny",
                            "args": {"q": "item"}, "fields": {"search_term": "item"}})
        assert _submit()["reason"] == "duplicate"
        audit.record({"server": "mock", "kind": "rollback", "tool": "undo",
                      "args": {"q": "item"}, "rollback_of": aid})
        assert executor.rollback(aid)["reason"] == "duplicate"
        assert gateway.requests == 0
        assert _submit("other")["ok"] and gateway.requests == 1

    def test_legacy_failure_and_corrupt_audit(self, gateway):
        key = executor._idem_key("execute", "mock", "deny", {"q": "item"})
        audit.record({"phase": "result", "idem": key, "intent_id": "old", "outcome": "failed"})
        assert _submit()["write_state"] == "unknown"
        with audit.AUDIT_FILE.open("a", encoding="utf-8") as stream:
            stream.write('{"idem":')
        assert _submit("other")["reason"] == "audit_failed"
        assert gateway.requests == 0

    @pytest.mark.parametrize("mode,count", [("parallel", 1), ("before", 0), ("after", 1)])
    def test_process_restart(self, gateway, mode, count):
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2) if mode == "parallel" else None
        requests = ctx.Value("i", 0)
        workers = [ctx.Process(target=_worker, args=(mode, barrier, requests))
                   for _ in range(2 if barrier else 1)]
        for proc in workers:
            proc.start()
        for proc in workers:
            proc.join(timeout=15)
            assert proc.exitcode == (0 if barrier else 42)
        again = _submit()
        assert not again["ok"] and gateway.requests == 0
        assert requests.value == count
        if not barrier:
            assert again["write_state"] == "unknown" and again["requires_recheck"]


def _worker(mode, barrier, requests):
    # spawn 继承当前用例的独立 CORTEX_HOME。模拟执行器进程突然退出，不运行 finally。
    class WorkerGateway(_Gateway):
        def initialize(self):
            if mode == "before":
                os._exit(42)

        def call_tool(self, name, args):
            with requests.get_lock():
                requests.value += 1
            if mode == "after":
                os._exit(42)
            return super().call_tool(name, args)

    executor.MCPClient = lambda spec: WorkerGateway()
    if barrier:
        barrier.wait(timeout=10)
    _submit()
