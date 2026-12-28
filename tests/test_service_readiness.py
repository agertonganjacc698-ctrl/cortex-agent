"""Service lifecycle checks. Never launch or signal a real process."""
from __future__ import annotations

import argparse
import ast
import http.client
import inspect
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from cortex_agent import cli, service, self_manage as sm, web_search_providers


TOKEN = "synthetic-test-only"

# SC01, docs/refactor/08. The keys are historical requests, independent of discovery.
# Each value names the last call to intercept and the arguments it should receive.
HISTORICAL_REQUESTS = {
    ("DELETE", "/v1/chat/sessions/{id}"): (service, "chat_session_delete", ("sc01",)),
    ("GET", "/v1/chat/sessions/{id}/live"): (service.live_turn, "get", ("sc01",)),
    ("GET", "/v1/chat/permissions/pending"): (service, "pending_permissions_state", ()),
    ("GET", "/v1/config/search"): (web_search_providers, "status", ()),
    ("POST", "/v1/chat/permission"): (service, "resolve_permission", ("sc01", "deny")),
    ("POST", "/v1/chat/rewind"): (service, "chat_rewind", ({"session_id": "sc01"},)),
    ("POST", "/v1/config/search"): (web_search_providers, "configure", ({"provider": "fixture"},)),
}
OTHER_HISTORICAL_GAPS = {
    ("GET", "/v1/health"),
    ("GET", "/v1/feishu/approval/{id}"),
    ("POST", "/v1/feishu/action"),
    ("POST", "/v1/feishu/approval/resolve"),
    ("POST", "/v1/feishu/approval/rollback"),
}


@pytest.fixture(autouse=True)
def isolated(cortex_home, monkeypatch):
    monkeypatch.setenv("CORTEX_API_TOKEN", TOKEN)
    monkeypatch.setattr(sm, "_pid_running", lambda *_: False)
    monkeypatch.setattr(sm, "_discover_service_pid", lambda *_: 0)
    monkeypatch.setattr(sm.os, "kill", lambda *_: pytest.fail("unexpected signal"))
    monkeypatch.setattr(sm.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected command"))
    monkeypatch.setattr(sm.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))


def _route(method, path):
    return method, re.sub(r"\{[^/{}]+\}", "{id}", urlsplit(path).path)


def _dispatch_routes():
    """Read the handler's path guards. OpenAPI is generated from manifest itself."""
    handler = ast.parse(inspect.getsource(service._Handler)).body[0]
    routes = set()
    for fn in handler.body:
        if not isinstance(fn, ast.FunctionDef) or not fn.name.startswith("do_"):
            continue
        method = fn.name[3:]
        for branch in fn.body:
            if not isinstance(branch, ast.If):
                continue
            guard = ast.unparse(branch.test)
            if not guard.startswith("parsed.path"):
                continue
            paths = [n.value for n in ast.walk(branch.test)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("/")]
            assert paths, guard
            if guard.startswith("parsed.path.startswith"):
                prefix = paths[0] + "{id}"
                if method == "POST" and prefix in ("/v1/auth/{id}", "/v1/tasks/{id}"):
                    source = ast.unparse(branch)
                    if "task_update(" in source:
                        source += ast.unparse(ast.parse(inspect.getsource(service.task_update)))
                    paths = [prefix + "/" + action for action in re.findall(r"action == '([^']+)'", source)]
                elif prefix == "/v1/tasks/{id}":
                    paths = [prefix] + [prefix + "/" + part for part in
                                        re.findall(r"parts\[3\] == '([^']+)'", ast.unparse(branch))]
                else:
                    paths = [prefix + "".join(paths[1:])]
            assert paths, guard
            routes.update(_route(method, path) for path in paths)
    return routes


def _route_gaps(implemented, declared):
    missing = (HISTORICAL_REQUESTS.keys() | OTHER_HISTORICAL_GAPS | declared) - implemented
    return missing, implemented - declared


def test_dispatch_and_manifest_baseline(monkeypatch):
    monkeypatch.setattr(service.retrieval, "capabilities", lambda: {})
    declared = {_route(e["method"], e["path"]) for e in service.manifest()["endpoints"]}
    implemented = _dispatch_routes()
    missing, unlisted = _route_gaps(implemented, declared)
    assert not missing
    # SC02 may close gaps. Replay the historical omissions separately from today's manifest.
    historical = HISTORICAL_REQUESTS.keys() | OTHER_HISTORICAL_GAPS
    assert unlisted <= historical
    assert _route_gaps(implemented, declared - historical) == (set(), historical)


def test_missing_search_get_is_distinct_from_unlisted_post():
    routes = _dispatch_routes()
    get = _route("GET", "/v1/config/search?probe=1")
    post = ("POST", "/v1/config/search")
    assert _route_gaps(routes - {get}, routes - {get, post}) == ({get}, {post})


@pytest.mark.parametrize("method,template", HISTORICAL_REQUESTS)
def test_historical_http_dispatch(monkeypatch, method, template):
    module, name, args = HISTORICAL_REQUESTS[method, template]
    payload = {"ok": True, "handler": name}
    status, expected = 200, payload
    body = None
    if name == "get":  # A known live route with no current turn has its own 404.
        payload = None
        status, expected = 404, {"ok": False, "error": "no_live_turn"}
    elif name == "resolve_permission":
        body = json.dumps({"request_id": "sc01", "choice": "deny"})
        payload = True
        expected = {"ok": True, "request_id": "sc01", "error": ""}
    elif method == "POST":
        body = json.dumps(args[0])
    leaf = Mock(return_value=payload)
    monkeypatch.setattr(module, name, leaf)
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
    with service.make_server("127.0.0.1", 0, api_token=TOKEN) as server:
        task = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        task.start()
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            conn.request(method, template.format(id="sc01") + "?from=0", body, headers)
            reply = conn.getresponse()
            assert (reply.status, json.loads(reply.read())) == (status, expected)
            leaf.assert_called_once_with(*args)
        finally:
            conn.close()
            server.shutdown()
            task.join(2)


@contextmanager
def endpoint(redirect=None):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            token = self.headers.get("Authorization")
            hits.append(token)
            if redirect:
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{redirect}/health")
            elif token != "Bearer " + TOKEN:
                self.send_response(401)
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')  # old daemons did not always return name

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        task = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        task.start()
        try:
            yield server.server_port, hits
        finally:
            server.shutdown()
            task.join(3)


def test_direct_probe_and_redirect(monkeypatch):
    with endpoint() as (proxy, unexpected), endpoint() as (port, hits), endpoint(proxy) as (entry, redirected):
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy}")
        monkeypatch.setenv("no_proxy", "")
        assert sm._probe_health("localhost", port, api_token=TOKEN)["ok"]
        assert not sm._probe_health("127.0.0.1", port, api_token="wrong")["ok"]
        result = sm._probe_health("127.0.0.1", entry, api_token=TOKEN)
        assert not result["ok"] and TOKEN not in repr(result)
        assert hits == ["Bearer " + TOKEN, "Bearer wrong"]
        assert redirected == ["Bearer " + TOKEN] and not unexpected


def test_http_targets_do_not_receive_parent_token(monkeypatch):
    with endpoint() as (port, hits):
        assert not service.system_service_status({"port": port})["service"]["health_running"]
        assert not service.system_service_start({"port": port})["ok"]
        assert not service.system_service_stop({"port": port})["ok"]
        assert hits == [None, None, None]


def test_http_child_environment_is_isolated(monkeypatch):
    monkeypatch.setattr(sm, "_probe_health", lambda *a, **kw: {"ok": False})
    children = []

    def spawn(cmd, **kwargs):
        children.append((cmd, kwargs["env"]))
        return SimpleNamespace(pid=42)

    monkeypatch.setattr(sm.subprocess, "Popen", spawn)
    assert service.system_service_start({"wait": False})["ok"]
    assert "CORTEX_API_TOKEN" not in children[0][1]
    assert sm.service_start(wait=False)["ok"]
    assert children[1][1]["CORTEX_API_TOKEN"] == TOKEN
    assert TOKEN not in " ".join(children[1][0]) and TOKEN not in sm._pid_file().read_text()
    assert not service.system_service_start({"allow_remote": True, "host": "0.0.0.0", "wait": False})["ok"]


def test_cli_status_uses_env_or_override(capsys):
    with endpoint() as (port, hits):
        args = argparse.Namespace(action="service-status", host="127.0.0.1", port=port, api_token=None, timeout=1)
        assert cli._cmd_self(args) == 0
        args.api_token = "wrong"
        assert cli._cmd_self(args) == 1
        assert hits == ["Bearer " + TOKEN, "Bearer wrong"]
        assert TOKEN not in capsys.readouterr().out


def test_pid_liveness_is_not_readiness(monkeypatch):
    sm._write_pid_meta({"pid": 42, "port": 8765})
    monkeypatch.setattr(sm, "_pid_running", lambda *_: True)
    monkeypatch.setattr(sm, "_pid_matches_service", lambda *_: True)
    monkeypatch.setattr(sm, "_probe_health", lambda *a, **kw: {"ok": False})
    assert sm.service_start(wait=False)["ok"]
    assert not sm.service_start(wait=True, timeout=0.01)["ok"]


def test_wrong_port_does_not_replace_pid_or_signal(monkeypatch):
    sm._write_pid_meta({"pid": 42, "port": 9001})
    monkeypatch.setattr(sm, "_pid_running", lambda *_: True)
    monkeypatch.setattr(sm, "_pid_matches_service", lambda *_: True)
    monkeypatch.setattr(sm, "_probe_health", lambda *a, **kw: {"ok": False})
    assert not sm.service_start(port=9002, wait=False)["ok"]
    assert not sm.service_stop(port=9002)["ok"]
    assert sm._read_pid_meta()["pid"] == 42


def test_unauthorized_does_not_touch_existing_process(monkeypatch):
    with endpoint() as (port, _):
        sm._write_pid_meta({"pid": 42, "port": port})
        monkeypatch.setattr(sm, "_pid_running", lambda *_: True)
        monkeypatch.setattr(sm, "_pid_matches_service", lambda *_: True)
        assert not sm.service_start(port=port, api_token="wrong")["ok"]
        assert not sm.service_stop(port=port, api_token="wrong")["ok"]


def test_implicit_port_is_default_only(monkeypatch):
    monkeypatch.setattr(sm, "_pid_cmdline", lambda *_: ["python", "-m", "cortex_agent.cli", "serve"])
    assert sm._pid_matches_service(42, 8765)
    assert not sm._pid_matches_service(42, 9912)


def test_authenticated_http_status_defaults_to_own_listener(monkeypatch):
    monkeypatch.setattr(service, "health", lambda: {"ok": True, "name": "cortex-agent"})
    with service.make_server("127.0.0.1", 0, api_token=TOKEN) as server:
        task = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        task.start()
        try:
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            conn.request("GET", "/v1/system/service/status", headers={"Authorization": "Bearer " + TOKEN})
            reply = json.loads(conn.getresponse().read())
            conn.close()
            assert reply["service"]["port"] == server.server_port
            assert reply["service"]["health_running"]
            assert TOKEN not in repr(reply)
            status = service.system_service_status({"host": "localhost"}, listener=server.server_address)
            assert status["service"]["health_running"]
        finally:
            server.shutdown()
            task.join(timeout=2)


@pytest.mark.parametrize("port", [0, -1, 65536, "invalid", 8765.5, True])
def test_invalid_management_port_cannot_fall_back_to_default(monkeypatch, port):
    monkeypatch.setattr(sm, "_probe_health", lambda *a, **kw: pytest.fail("unexpected probe"))
    assert not service.system_service_start({"port": port})["ok"]
    assert not service.system_service_stop({"port": port})["ok"]
    assert not service.system_service_status({"port": port})["ok"]


def test_wait_uses_child_token_and_does_not_report_pid_as_healthy(monkeypatch):
    calls = []

    def probe(host, port, **kwargs):
        calls.append(kwargs.get("api_token"))
        return {"ok": len(calls) == 2}

    def spawn(cmd, **kwargs):
        assert kwargs["env"]["CORTEX_API_TOKEN"] == "override"
        return SimpleNamespace(pid=42, poll=lambda: None)

    monkeypatch.setattr(sm, "_probe_health", probe)
    monkeypatch.setattr(sm.subprocess, "Popen", spawn)
    result = sm.service_start(api_token="override", port=9211)
    assert calls == ["override", "override"]
    assert result["ok"] and result["service"]["health_running"]
    assert "override" not in repr(result)


def test_timeout_and_exit_are_failures_without_echoing_service_logs(monkeypatch):
    monkeypatch.setattr(sm, "_probe_health", lambda *a, **kw: {"ok": False})
    proc = SimpleNamespace(pid=42, poll=lambda: None)
    monkeypatch.setattr(sm.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(sm, "service_log_tail", lambda *a: pytest.fail("raw log"))
    result = sm.service_start(timeout=0.01)
    assert not result["ok"] and result["error"] == "health_timeout"
    proc.poll = lambda: 7
    proc.returncode = 7
    result = sm.service_start()
    assert not result["ok"] and result["error"] == "process_exited"


def test_explicit_remote_binding_never_probes_network_address(monkeypatch):
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *a, **kw: pytest.fail("nonlocal probe"))
    calls = []

    def spawn(cmd, **kwargs):
        calls.append(kwargs["env"].get("CORTEX_API_TOKEN"))
        return SimpleNamespace(pid=42)

    monkeypatch.setattr(sm.subprocess, "Popen", spawn)
    assert not sm.service_start(host="example.invalid", wait=False)["ok"]
    assert sm.service_start(host="example.invalid", allow_remote=True, api_token="explicit", wait=False)["ok"]
    assert calls == ["explicit"]


@pytest.mark.parametrize("action", ["service-start", "service-stop"])
def test_cli_reports_authorization_failure_without_signalling(action):
    with endpoint() as (port, hits):
        args = argparse.Namespace(action=action, host="127.0.0.1", port=port, api_token="invalid",
                                  timeout=1, allow_remote=False, no_wait=False, force=False)
        assert cli._cmd_self(args) == 1
        assert hits == ["Bearer invalid"]


def test_stop_timeout_uses_single_deadline(monkeypatch):
    clock = [0.0]
    signals = []
    sm._write_pid_meta({"pid": 42, "port": 8765})
    monkeypatch.setattr(sm, "_probe_health", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(sm, "_pid_running", lambda *_: True)
    monkeypatch.setattr(sm, "_pid_matches_service", lambda *_: True)
    monkeypatch.setattr(sm, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0],
                                                   sleep=lambda sec: clock.__setitem__(0, clock[0] + sec)))
    monkeypatch.setattr(sm.os, "kill", lambda pid, sig: signals.append(pid))
    if sm.os.name == "nt":
        def timed_out(*a, **kw):
            assert kw["timeout"] <= 0.1
            raise sm.subprocess.TimeoutExpired("taskkill", kw["timeout"])

        monkeypatch.setattr(sm.subprocess, "run", timed_out)
    result = sm.service_stop(timeout=0.1)
    assert not result["ok"] and clock[0] <= 0.1
    assert sm._read_pid_meta()["pid"] == 42
    if sm.os.name != "nt":
        assert signals == [42]


def test_http_controls_use_authenticated_listener_without_touching_other_processes(monkeypatch):
    monkeypatch.setattr(service, "health", lambda: {"ok": True})  # legacy response without name
    monkeypatch.setattr(sm, "_probe_health", lambda *a, **kw: {"ok": False, "reachable": True, "error": "http_401"})
    with service.make_server("127.0.0.1", 0, api_token=TOKEN) as server:
        task = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        task.start()

        def post(action, body=b"{}", token=TOKEN):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                conn.request("POST", "/v1/system/service/" + action, body,
                             {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        try:
            status, data = post("start")
            assert status == 200 and data["result"]["already_running"]
            assert data["result"]["service"]["port"] == server.server_port
            assert TOKEN not in repr(data)
            assert post("stop")[1]["ok"] is False  # embedded listener
            assert task.is_alive()
            server.allow_self_stop = True
            assert post("stop", token="invalid")[0] == 401
            assert post("stop", b"not json")[0] == 400
            assert post("stop", b"[]")[0] == 400
            assert post("stop", b'{"port":1}')[1]["ok"] is False
            assert post("stop", b'{"host":"example.invalid"}')[1]["ok"] is False
            assert task.is_alive()
            status, data = post("stop")
            assert status == 202 and data["ok"] and data["result"]["accepted"]
            task.join(2)
            assert not task.is_alive()
        finally:
            server.shutdown()
            task.join(2)


def test_cli_owns_only_its_listener_and_stops_worker_event(monkeypatch):
    from cortex_agent import serve_workers, stdio_utf8

    actions = []
    worker_events = []

    class FakeServer:
        server_address = ("127.0.0.1", 9911)

        def serve_forever(self):
            actions.append(self.allow_self_stop)

        def server_close(self):
            actions.append("closed")

    monkeypatch.setattr(stdio_utf8, "force_utf8", lambda: None)
    monkeypatch.setattr(service, "make_server", lambda *a, **kw: FakeServer())
    monkeypatch.setattr(serve_workers, "start_all", lambda stop: worker_events.append(stop) or {})
    monkeypatch.setattr(service.memory, "sync_markdown_index", lambda: None)
    monkeypatch.setattr(service.memory, "maybe_prune_episodes", lambda: {})
    args = argparse.Namespace(host="127.0.0.1", port=9911, allow_remote=False, api_token=TOKEN)
    assert cli._cmd_serve(args) == 0
    service.run()
    assert actions == [True, "closed", False, "closed"]
    assert all(event.is_set() for event in worker_events)


@pytest.mark.parametrize("skip, expected", [(False, 1), (True, 0)])
def test_constitution_without_evals_never_claims_test_success(tmp_path, monkeypatch, capsys, skip, expected):
    from scripts import check_constitution

    args = ["check_constitution.py", "--root", str(tmp_path)]
    if skip:
        args.append("--skip-tests")
    monkeypatch.setattr(sys, "argv", args)
    assert check_constitution.main() == expected
    out = capsys.readouterr().out
    assert ("仅静态检查" if skip else "缺少 cortex_agent/evals") in out
    assert "[PASS] cortex_agent/evals" not in out
    assert "ALL GREEN" not in out
