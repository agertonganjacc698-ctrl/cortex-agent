"""Service lifecycle checks. Never launch or signal a real process."""
from __future__ import annotations

import argparse
import ast
import hashlib
import http.client
import importlib.util
import inspect
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import threading
import time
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


@contextmanager
def _api_server():
    with service.make_server("127.0.0.1", 0, api_token=TOKEN) as server:
        task = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        task.start()
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            yield conn
        finally:
            conn.close()
            server.shutdown()
            task.join(2)


def test_dispatch_and_manifest_baseline(monkeypatch):
    monkeypatch.setattr(service.retrieval, "capabilities", lambda: {})
    declared = {_route(e["method"], e["path"]) for e in service.manifest()["endpoints"]}
    implemented = _dispatch_routes()
    missing, unlisted = _route_gaps(implemented, declared)
    assert not missing
    # SC02 closes the implemented historical omissions; only other historical gaps may stay unlisted.
    historical = HISTORICAL_REQUESTS.keys() | OTHER_HISTORICAL_GAPS
    assert HISTORICAL_REQUESTS.keys() <= declared
    assert unlisted <= OTHER_HISTORICAL_GAPS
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
    with _api_server() as conn:
        conn.request(method, template.format(id="sc01") + "?from=0", body, headers)
        reply = conn.getresponse()
        assert (reply.status, json.loads(reply.read())) == (status, expected)
        leaf.assert_called_once_with(*args)


def test_delete_rejects_multi_segment_session_path(monkeypatch):
    leaf = Mock(return_value={"ok": True})
    monkeypatch.setattr(service, "chat_session_delete", leaf)
    with _api_server() as conn:
        conn.request("DELETE", "/v1/chat/sessions/sc02/live?from=0",
                     headers={"Authorization": "Bearer " + TOKEN})
        reply = conn.getresponse()
        assert (reply.status, json.loads(reply.read())) == (
            404, {"ok": False, "error": "not_found", "path": "/v1/chat/sessions/sc02/live"})
        leaf.assert_not_called()


@pytest.mark.parametrize("method,template", HISTORICAL_REQUESTS)
def test_historical_http_requires_authorization(monkeypatch, method, template):
    module, name, args = HISTORICAL_REQUESTS[method, template]
    leaf = Mock(side_effect=AssertionError("unauthorized request reached handler"))
    monkeypatch.setattr(module, name, leaf)
    body = json.dumps(args[0]) if method == "POST" else None
    with _api_server() as conn:
        conn.request(method, template.format(id="sc01"), body,
                     {"Content-Type": "application/json"})
        reply = conn.getresponse()
        assert (reply.status, json.loads(reply.read())) == (401, {"ok": False, "error": "unauthorized"})
        leaf.assert_not_called()


@pytest.fixture
def deep_health_forbidden(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("light readiness touched deep health or side effects")

    for target, name in (
        (service, "health"),
        (service.config, "get_model_config"),
        (service.model_health, "status"),
        (service.knowledge, "list_cards"),
        (service.knowledge, "list_user_cards"),
        (service.retrieval, "capabilities"),
        (service, "_vision_chain_status"),
        (service.memory, "sync_markdown_index"),
        (service.memory, "maybe_prune_episodes"),
    ):
        monkeypatch.setattr(target, name, fail)
    return fail


@pytest.mark.parametrize("path", ["/health?ready=1", "/v1/health?ready=1"])
def test_ready_probe_is_lightweight_first_and_repeated(deep_health_forbidden, path):
    headers = {"Authorization": "Bearer " + TOKEN}
    with _api_server() as conn:
        for _ in range(2):
            conn.request("GET", path, headers=headers)
            reply = conn.getresponse()
            body = json.loads(reply.read())
            assert reply.status == 200
            assert (body["ok"], body["name"], body["version"], body["ready"]) == (
                True, "cortex-agent", service.__version__, True)
            assert body["capabilities"] == "unknown"
            conn.close()


def test_ready_probe_requires_explicit_ready_one(monkeypatch, deep_health_forbidden):
    deep = Mock(return_value={"ok": True, "deep": True})
    monkeypatch.setattr(service, "health", deep)
    monkeypatch.setattr(service, "ready_health", deep_health_forbidden)
    paths = ("/health", "/v1/health", "/health?ready=true")
    headers = {"Authorization": "Bearer " + TOKEN}
    with _api_server() as conn:
        for path in paths:
            conn.request("GET", path, headers=headers)
            reply = conn.getresponse()
            assert (reply.status, json.loads(reply.read())) == (200, {"ok": True, "deep": True})
            conn.close()
    assert deep.call_count == len(paths)


@pytest.mark.parametrize("path", ["/health?ready=1", "/v1/health?ready=1"])
def test_ready_probe_requires_authorization(monkeypatch, deep_health_forbidden, path):
    monkeypatch.setattr(service, "ready_health", deep_health_forbidden)
    with _api_server() as conn:
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            conn.request("GET", path, headers=headers)
            reply = conn.getresponse()
            assert (reply.status, json.loads(reply.read())) == (401, {"ok": False, "error": "unauthorized"})
            conn.close()


class _Loopback:
    """Deferred-start loopback endpoint shared by endpoint() and spawn tests."""

    def __init__(self, *, redirect=None, payload=None, payloads=None, status=None,
                 delay=0.0, calls=None, port=0):
        self.redirect = redirect
        self.payload = payload
        self.payloads = payloads
        self.status = status
        self.delay = delay
        self.calls = calls
        self.hits = []
        self.port = port
        self._server = None
        self._task = None

    def start(self):
        loop = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                token = self.headers.get("Authorization")
                loop.hits.append(token)
                if loop.calls is not None:
                    loop.calls.append((self.command, self.path, token))
                if loop.delay:
                    time.sleep(loop.delay)
                body = b'{"ok":true}'
                if loop.redirect:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{loop.redirect}/health")
                elif loop.status is not None:
                    self.send_response(loop.status)
                elif token != "Bearer " + TOKEN:
                    self.send_response(401)
                else:
                    self.send_response(200)
                    chosen = loop.payload
                    if loop.payloads is not None:
                        chosen = loop.payloads[min(len(loop.hits) - 1, len(loop.payloads) - 1)]
                    if chosen is not None:
                        body = chosen if isinstance(chosen, bytes) else json.dumps(chosen).encode()
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = self._server.server_port
        self._task = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02})
        self._task.start()
        return self.port

    def stop(self):
        if self._server is None:
            return
        self._server.shutdown()
        self._task.join(3)
        self._server.server_close()
        self._server = None
        self._task = None


@contextmanager
def endpoint(redirect=None, *, payload=None, status=None, delay=0.0, calls=None):
    loop = _Loopback(redirect=redirect, payload=payload, status=status, delay=delay, calls=calls)
    port = loop.start()
    try:
        yield port, loop.hits
    finally:
        loop.stop()


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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


READY_HEALTH = {
    "ok": True,
    "name": "cortex-agent",
    "ready": True,
    "version": "test-version",
    "capabilities": "unknown",
}


def test_service_status_defaults_to_full_health_probe():
    calls = []
    with endpoint(payload=READY_HEALTH, calls=calls) as (port, hits):
        status = sm.service_status(host="127.0.0.1", port=port, api_token=TOKEN)
        assert status["health_running"] is True
        assert calls == [("GET", "/health", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]


@pytest.mark.parametrize("wait", [True, False])
def test_service_start_precheck_uses_ready_probe_when_already_running(wait):
    calls = []
    with endpoint(payload=READY_HEALTH, calls=calls) as (port, hits):
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=wait)
        assert result["ok"] and result["already_running"] is True
        assert result["service"]["health_running"] is True
        assert (result["service"]["health"]["ready"], result["service"]["health"]["version"],
                result["service"]["health"]["capabilities"]) == (True, "test-version", "unknown")
        assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]


def test_service_start_wait_polls_ready_probe_until_positive_ready(monkeypatch):
    port = _free_port()
    calls = []
    loop = _Loopback(
        port=port,
        calls=calls,
        payloads=[
            {"ok": True, "name": "cortex-agent", "ready": False, "version": "v1", "capabilities": "unknown"},
            READY_HEALTH,
        ],
    )
    spawns = []

    def spawn(cmd, **kwargs):
        spawns.append(cmd)
        loop.start()
        return SimpleNamespace(pid=4242, poll=lambda: None)

    monkeypatch.setattr(sm.subprocess, "Popen", spawn)
    try:
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=True, timeout=5)
    finally:
        loop.stop()
    assert result["ok"] and result["started"] is True and result["pid"] == 4242
    assert len(spawns) == 1
    assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)] * 2
    assert loop.hits == ["Bearer " + TOKEN] * 2
    assert result["service"]["health"]["ready"] is True
    assert (result["service"]["health"]["version"], result["service"]["health"]["capabilities"]) == (
        "test-version", "unknown")


def test_service_start_no_wait_skips_wait_polling_and_does_not_treat_probe_false_as_ready(monkeypatch):
    port = _free_port()
    calls = []
    loop = _Loopback(port=port, calls=calls, payload=READY_HEALTH)
    spawns = []

    def spawn(cmd, **kwargs):
        spawns.append(cmd)
        loop.start()
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(sm.subprocess, "Popen", spawn)
    try:
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=False)
    finally:
        loop.stop()
    assert result["ok"] and result["started"] is True and result["pid"] == 4242
    assert len(spawns) == 1
    assert calls == [] and loop.hits == []
    assert result["service"]["health"] == {"ok": False, "skipped": True}
    assert result["service"]["health_running"] is False


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"ok": True, "name": "cortex-agent", "version": "0.9.0",
                      "checks": {"model": "ok"}}, id="old-full-snapshot"),
        pytest.param({"ok": True}, id="old-without-name"),
    ],
)
def test_service_start_ready_probe_accepts_old_snapshot_and_missing_name(payload):
    calls = []
    with endpoint(payload=payload, calls=calls) as (port, hits):
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=True)
        assert result["ok"] and result["already_running"] is True
        assert result["service"]["health_running"] is True
        assert result["service"]["health"] == payload
        assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]


@pytest.mark.parametrize("wait", [True, False])
def test_service_start_precheck_rejects_negative_ready(wait):
    calls = []
    payload = {"ok": True, "name": "cortex-agent", "ready": False, "version": "v1", "capabilities": "unknown"}
    with endpoint(payload=payload, calls=calls) as (port, hits):
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=wait)
        assert result["ok"] is False and result["error"] == "not_ready"
        assert result["service"]["health_running"] is False
        assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]


def test_service_start_precheck_rejects_wrong_identity_without_launch():
    calls = []
    payload = {"ok": True, "name": "other-service", "ready": True}
    with endpoint(payload=payload, calls=calls) as (port, hits):
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=False)
        assert result["ok"] is False and result["error"] == "invalid_health"
        assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]


@pytest.mark.parametrize("status", [401, 403])
def test_service_start_precheck_rejects_auth_failure(status):
    calls = []
    with endpoint(status=status, payload=READY_HEALTH, calls=calls) as (port, hits):
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=False)
        assert result["ok"] is False and result["error"] == f"http_{status}"
        assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]


def test_service_start_precheck_does_not_follow_redirect_or_forward_token():
    calls = []
    with endpoint() as (proxy, proxy_hits), endpoint(redirect=proxy, calls=calls) as (port, hits):
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=False)
        assert result["ok"] is False and result["error"] == "http_302"
        assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]
        assert proxy_hits == []


def test_service_start_precheck_timeout_is_failure_without_launch():
    calls = []
    with endpoint(payload=READY_HEALTH, delay=0.6, calls=calls) as (port, hits):
        result = sm.service_start(host="127.0.0.1", port=port, api_token=TOKEN, wait=False, timeout=0.2)
        assert result["ok"] is False and result["error"] == "health_probe_failed"
        assert calls == [("GET", "/health?ready=1", "Bearer " + TOKEN)]
        assert hits == ["Bearer " + TOKEN]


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


def test_http_controls_use_authenticated_listener_without_touching_other_processes(
        monkeypatch, deep_health_forbidden):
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
            assert data["result"]["service"]["health"]["ready"] is True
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


REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_constitution.py"
REAL_ENGINEERING_MODULES = (
    "code_agent.py",
    "coder_agent.py",
    "code_review.py",
    "git_workflow.py",
    "patcher.py",
    "workspace.py",
)
FROZEN_NAME_KEYWORDS = (
    "onnx_embedding",
    "wordpiece",
    "memory_vectors",
    "memory_decay",
    "mcp_pool",
    "mcp_server",
    "cortex_test_",
)
FROZEN_SKIP_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "tmp", ".astra", "build", "dist", ".pytest_cache",
}
FROZEN_CORE_FILES = {
    "cortex_agent/core/loop.py",
    "cortex_agent/core/policy.py",
    "cortex_agent/core/approval.py",
    "cortex_agent/core/store.py",
    "cortex_agent/core/llm.py",
}
FROZEN_NAME_EXEMPTIONS = {
    "tests/",
    "scripts/build_onnx_embedding.py",
    "cortex_agent/onnx_embedding.py",
    "cortex_agent/wordpiece.py",
    "cortex_agent/memory_vectors.py",
    "cortex_agent/memory_decay.py",
    "cortex_agent/mcp_pool.py",
    "cortex_agent/mcp_server.py",
}
LEGACY_LAYOUT_SHA256 = "5e55380ab59c5c75e39871484c49a8a98e8a55a7b673834a1e4c6a842eb8564e"
FROZEN_GUARD_SHA256 = "5ff45284fed93496508f4d72e0a9c077bb16a202386375590957db101553124c"


def _load_constitution_gate():
    spec = importlib.util.spec_from_file_location("check_constitution", GATE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run_gate(mod, root: Path, monkeypatch, capsys, *extra: str):
    calls = []

    def fake_run_pytest(_root):
        calls.append(_root)
        return True, "stub pytest ok"

    monkeypatch.setattr(mod, "run_pytest", fake_run_pytest)
    monkeypatch.setattr(sys, "argv", ["check_constitution.py", "--root", str(root), *extra])
    capsys.readouterr()
    code = mod.main()
    captured = capsys.readouterr()
    return code, captured.out + captured.err, list(calls)


def _clean_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root, "cortex_agent/workspace.py", "x = 1\n")
    _write(root, "cortex_agent/core/loop.py", "x = 1\n")
    return root


def _lines(count: int) -> str:
    return "x = 1\n" * count


def _error_line(out: str, index: int = 1) -> str:
    prefix = f"{index}. "
    lines = [line.strip() for line in out.splitlines() if line.strip().startswith(prefix)]
    assert len(lines) == 1, out
    return lines[0]


@pytest.mark.parametrize("filename", REAL_ENGINEERING_MODULES)
def test_real_engineering_modules_are_legal_names_but_name_guard_catches_probe(
    tmp_path, monkeypatch, capsys, filename
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    target = root / "cortex_agent" / filename
    target.parent.mkdir(parents=True)
    source = REPO_ROOT / "cortex_agent" / filename
    target.write_bytes(source.read_bytes())
    assert target.read_bytes() == source.read_bytes()

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    with monkeypatch.context() as m:
        m.setattr(mod, "FORBIDDEN_NAME_KEYWORDS", mod.FORBIDDEN_NAME_KEYWORDS + (filename,))
        code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
        assert (code, len(calls)) == (1, 0)
        hits = [line for line in out.splitlines() if "[禁区文件/目录]" in line]
        assert len(hits) == 1
        assert f"`cortex_agent/{filename}`" in hits[0]
        assert f"`{filename}`" in hits[0]

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


def test_legacy_layout_membership_does_not_exempt_forbidden_name(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    target = root / "cortex_agent" / "action_queue.py"
    target.parent.mkdir(parents=True)
    target.write_bytes((REPO_ROOT / "cortex_agent" / "action_queue.py").read_bytes())

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    with monkeypatch.context() as m:
        m.setattr(mod, "FORBIDDEN_NAME_KEYWORDS", mod.FORBIDDEN_NAME_KEYWORDS + ("action_queue.py",))
        code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
        assert (code, len(calls)) == (1, 0)
        hits = [line for line in out.splitlines() if "[禁区文件/目录]" in line]
        assert len(hits) == 1
        assert "`cortex_agent/action_queue.py`" in hits[0]
        assert "`action_queue.py`" in hits[0]

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


def test_root_generated_dirs_and_nested_bytecode_are_ignored(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, "build/wordpiece.py", "x = 1\n")
    _write(root, "cortex_agent/amazon/__pycache__/wordpiece.cpython-312.pyc", "")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


@pytest.mark.parametrize(
    "rel, expected, text",
    [
        ("cortex_agent/amazon/build/wordpiece.py", "[禁区文件/目录]", "x = 1\n"),
        ("cortex_agent/dist/wordpiece.py", "[禁区文件/目录]", "x = 1\n"),
        ("cortex_agent/tmp/neutral.py", "[旧文件布局]", "x = 1\n"),
        ("cortex_agent/.astra/neutral.py", "[旧文件布局]", "x = 1\n"),
        ("cortex_agent/tests/neutral.py", "[旧文件布局]", "x = 1\n"),
        ("cortex_agent/amazon/__pycache__/neutral.py", "[依赖违规]", "from cortex_agent import core\n"),
    ],
)
def test_package_internal_generated_like_dirs_are_not_blanket_skipped(
    tmp_path, monkeypatch, capsys, rel, expected, text
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, text)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    assert expected in out
    assert rel in out
    if expected == "[依赖违规]":
        hit = next(line for line in out.splitlines() if "[依赖违规]" in line)
        assert f"{rel}:1" in hit
        assert "cortex_agent.core" in hit


@pytest.mark.parametrize(
    "rel",
    [
        "tests/wordpiece.py",
        "scripts/build_onnx_embedding.py",
        "cortex_agent/wordpiece.py",
    ],
)
def test_name_exemptions_allow_exact_root_tests_script_and_top_level_files(
    tmp_path, monkeypatch, capsys, rel
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


@pytest.mark.parametrize(
    "rel, keyword",
    [
        ("tests2/wordpiece.py", "wordpiece"),
        ("scripts/build_onnx_embedding.py.bak", "onnx_embedding"),
        ("cortex_agent/wordpiece.py.bak", "wordpiece"),
        ("cortex_agent/wordpiece/other.py", "wordpiece"),
        ("cortex_agent/wordpiece.py/other.py", "wordpiece"),
    ],
)
def test_name_exemptions_reject_near_suffixes_tests2_and_same_named_dirs(
    tmp_path, monkeypatch, capsys, rel, keyword
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    assert "[禁区文件/目录]" in out
    assert keyword in out


@pytest.mark.parametrize(
    "rel",
    [
        "cortex_agent/config/wordpiece.json",
        "cortex_agent/evals/wordpiece.py",
    ],
)
def test_config_and_evals_are_still_name_scanned(tmp_path, monkeypatch, capsys, rel):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, "x = 1\n" if rel.endswith(".py") else "{}")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    hits = [line for line in out.splitlines() if "[禁区文件/目录]" in line]
    assert len(hits) == 1
    assert f"`{rel}`" in hits[0]


def test_config_cannot_hide_new_business_python_file(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, "cortex_agent/config/neutral.py", "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    first = _error_line(out)
    assert "[旧文件布局]" in first
    assert "LEGACY_LAYOUT_UPPER_BOUND" in first
    assert "cortex_agent/config/neutral.py" in first


def test_layout_added_module_reports_baseline_diff_and_recovers(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, "cortex_agent/workspace.py", "x = 1\n")

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    added = _write(root, "cortex_agent/neutral.py", "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    first = _error_line(out)
    assert "[旧文件布局]" in first
    assert "LEGACY_LAYOUT_UPPER_BOUND" in first
    assert "cortex_agent/neutral.py" in first

    added.unlink()
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


def test_layout_replacement_reports_added_and_removed_paths(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    old = _write(root, "cortex_agent/workspace.py", "x = 1\n")

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    old.unlink()
    added = _write(root, "cortex_agent/neutral.py", "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    first = _error_line(out)
    assert "[旧文件布局]" in first
    assert "cortex_agent/neutral.py" in first
    assert "cortex_agent/workspace.py" in first

    added.unlink()
    _write(root, "cortex_agent/workspace.py", "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (
            lambda m: setattr(m, "LEGACY_STAGE_A_EXCLUDE", tuple(m.LEGACY_STAGE_A_EXCLUDE) + ("scripts/neutral.py",)),
            ["LEGACY_STAGE_A_EXCLUDE", "scripts/neutral.py", "旧值 8", "新值 9"],
        ),
        (
            lambda m: setattr(m, "SCAN_SKIP_DIRS", set(m.SCAN_SKIP_DIRS) | {"vendor"}),
            ["SCAN_SKIP_DIRS", "vendor", "旧值 9", "新值 10"],
        ),
        (
            lambda m: setattr(m, "CORE_WHITELIST", set(m.CORE_WHITELIST) | {"cortex_agent/core/extra.py"}),
            ["CORE_WHITELIST", "cortex_agent/core/extra.py", "旧值 5", "新值 6"],
        ),
        (
            lambda m: setattr(m, "LINE_LIMIT_EXEMPTIONS", {"cortex_agent/amazon/rules_ads.py": 401}),
            ["LINE_LIMIT_EXEMPTIONS", "cortex_agent/amazon/rules_ads.py", "旧值 400", "新值 401"],
        ),
        (
            lambda m: setattr(
                m,
                "LINE_LIMIT_EXEMPTIONS",
                {**m.LINE_LIMIT_EXEMPTIONS, "cortex_agent/amazon/calc_profit.py": 500},
            ),
            ["LINE_LIMIT_EXEMPTIONS", "cortex_agent/amazon/calc_profit.py", "旧值 无", "新值 500"],
        ),
    ],
)
def test_expanding_active_guard_table_fails_before_pytest(
    tmp_path, monkeypatch, capsys, mutate, expected
):
    mod = _load_constitution_gate()
    root = _clean_root(tmp_path)
    originals = {
        name: getattr(mod, name)
        for name in ("LEGACY_STAGE_A_EXCLUDE", "SCAN_SKIP_DIRS", "CORE_WHITELIST", "LINE_LIMIT_EXEMPTIONS")
    }

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    mutate(mod)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    first = _error_line(out)
    assert "[豁免扩张]" in first
    for token in expected:
        assert token in first

    for name, value in originals.items():
        setattr(mod, name, value)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


def test_safe_narrowing_guard_tables_is_not_expansion(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = _clean_root(tmp_path)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    mod.SCAN_SKIP_DIRS = set(mod.SCAN_SKIP_DIRS) - {"tmp"}
    mod.CORE_WHITELIST = set(mod.CORE_WHITELIST) - {"cortex_agent/core/policy.py"}
    mod.LEGACY_STAGE_A_EXCLUDE = tuple(
        item for item in mod.LEGACY_STAGE_A_EXCLUDE if item != "scripts/build_onnx_embedding.py"
    )
    mod.LINE_LIMIT_EXEMPTIONS = {"cortex_agent/amazon/rules_ads.py": 399}
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)
    assert "[豁免扩张]" not in out
    assert "[守卫完整性]" not in out


@pytest.mark.parametrize("which", ["layout", "small"])
def test_tampering_frozen_upper_bound_reports_digest_mismatch(
    tmp_path, monkeypatch, capsys, which
):
    mod = _load_constitution_gate()
    root = _clean_root(tmp_path)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    if which == "layout":
        original_layout = mod.LEGACY_LAYOUT_UPPER_BOUND["cortex_agent"]
        mod.LEGACY_LAYOUT_UPPER_BOUND["cortex_agent"] = original_layout[:-1]
    else:
        original_frozen = mod.FROZEN_CORE_WHITELIST
        mod.FROZEN_CORE_WHITELIST = set(mod.FROZEN_CORE_WHITELIST) | {"cortex_agent/core/extra.py"}
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    first = _error_line(out)
    assert "[守卫完整性]" in first
    assert "摘要不符" in first
    assert ("LEGACY_LAYOUT_UPPER_BOUND" if which == "layout" else "FROZEN_GUARD_SHA256") in first

    if which == "layout":
        mod.LEGACY_LAYOUT_UPPER_BOUND["cortex_agent"] = original_layout
    else:
        mod.FROZEN_CORE_WHITELIST = original_frozen
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)


def test_frozen_gate_tables_match_verified_baseline_limits():
    mod = _load_constitution_gate()
    assert mod.FORBIDDEN_NAME_KEYWORDS == FROZEN_NAME_KEYWORDS
    assert set(mod.SCAN_SKIP_DIRS) == FROZEN_SKIP_DIRS
    assert set(mod.FROZEN_SCAN_SKIP_DIRS) == FROZEN_SKIP_DIRS
    assert mod.CORE_WHITELIST == FROZEN_CORE_FILES
    assert mod.FROZEN_CORE_WHITELIST == FROZEN_CORE_FILES
    assert mod.LINE_LIMIT_EXEMPTIONS == {"cortex_agent/amazon/rules_ads.py": 400}
    assert mod.FROZEN_LINE_LIMIT_EXEMPTIONS == {"cortex_agent/amazon/rules_ads.py": 400}
    assert set(mod.LEGACY_STAGE_A_EXCLUDE) == FROZEN_NAME_EXEMPTIONS
    assert set(mod.FROZEN_LEGACY_STAGE_A_EXCLUDE) == FROZEN_NAME_EXEMPTIONS
    assert mod.LEGACY_LAYOUT_SHA256 == LEGACY_LAYOUT_SHA256
    assert mod.FROZEN_GUARD_SHA256 == FROZEN_GUARD_SHA256
    counts = {parent: len(names) for parent, names in mod.LEGACY_LAYOUT_UPPER_BOUND.items()}
    assert counts == {
        "cortex_agent": 163,
        "cortex_agent/datasources": 4,
        "cortex_agent/feishu_relay": 8,
        "cortex_agent/providers": 11,
        "cortex_agent/rule_engine_scripts": 3,
    }
    paths = sorted(
        f"{parent}/{name}"
        for parent, names in mod.LEGACY_LAYOUT_UPPER_BOUND.items()
        for name in names
    )
    assert len(paths) == 189
    digest = hashlib.sha256(("".join(p + "\n" for p in paths)).encode("utf-8")).hexdigest()
    assert digest == LEGACY_LAYOUT_SHA256


@pytest.mark.parametrize(
    "rel, count, limit",
    [
        ("cortex_agent/amazon/calc_profit.py", 300, 300),
        ("cortex_agent/amazon/calc_profit.py", 301, 300),
        ("cortex_agent/core/loop.py", 200, 200),
        ("cortex_agent/core/loop.py", 201, 200),
        ("cortex_agent/amazon/rules_ads.py", 400, 400),
        ("cortex_agent/amazon/rules_ads.py", 401, 400),
    ],
)
def test_file_line_limit_boundaries_for_normal_loop_and_exemption(
    tmp_path, monkeypatch, capsys, rel, count, limit
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, _lines(count))
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    if count <= limit:
        assert (code, len(calls)) == (0, 1)
    else:
        assert (code, len(calls)) == (1, 0)
        first = _error_line(out)
        assert "[行数超标]" in first
        assert f"`{rel}` 共 {count} 行，超过上限 {limit} 行" in first


def test_core_total_line_limit_boundary_898_plus_two_plus_one(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    cases = ((898, 175, 0), (900, 177, 0), (901, 178, 1))
    for total, approval_lines, expected_code in cases:
        root = tmp_path / f"repo_{total}"
        sizes = {
            "loop.py": 200,
            "approval.py": approval_lines,
            "store.py": 174,
            "policy.py": 174,
            "llm.py": 175,
        }
        assert sum(sizes.values()) == total
        for name, count in sizes.items():
            _write(root, f"cortex_agent/core/{name}", _lines(count))
        code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
        if expected_code == 0:
            assert (code, len(calls)) == (0, 1)
        else:
            assert (code, len(calls)) == (1, 0)
            first = _error_line(out)
            assert "[core 总行数超标]" in first
            assert "901" in first and "900" in first


def test_sixth_core_file_hits_whitelist_and_count_together(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    for name in ("loop.py", "policy.py", "approval.py", "store.py", "llm.py", "extra.py"):
        _write(root, f"cortex_agent/core/{name}", "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    assert "[core 白名单违规]" in out
    assert "[core 数量超标]" in out
    assert "cortex_agent/core/extra.py" in out


def test_nested_loop_under_core_is_not_whitelisted_or_special_capped(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, "cortex_agent/core/nested/loop.py", _lines(201))
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    first = _error_line(out)
    assert "[core 白名单违规]" in first
    assert "cortex_agent/core/nested/loop.py" in first
    assert "[行数超标]" not in out


def test_total_business_module_limit_ignores_config_and_evals(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    for name in ("loop.py", "policy.py", "approval.py", "store.py", "llm.py"):
        _write(root, f"cortex_agent/core/{name}", "x = 1\n")
    for index in range(5):
        _write(root, f"cortex_agent/amazon/m{index}.py", "x = 1\n")
    for index in range(9):
        _write(root, f"cortex_agent/adapters/a{index}.py", "x = 1\n")
    _write(root, "cortex_agent/main.py", "x = 1\n")
    _write(root, "cortex_agent/config/policy.json", "{}\n")
    _write(root, "cortex_agent/evals/test_sample.py", "x = 1\n")

    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    _write(root, "cortex_agent/adapters/extra.py", "x = 1\n")
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    first = _error_line(out)
    assert "[文件总数超标]" in first
    assert "21" in first and "20" in first


def test_init_files_skip_size_and_placeholder_but_still_check_dependencies_syntax(
    tmp_path, monkeypatch, capsys
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, "cortex_agent/amazon/__init__.py", "def placeholder():\n    pass\n" + _lines(400))
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)

    root_dep = tmp_path / "repo_dep"
    _write(root_dep, "cortex_agent/amazon/__init__.py", "from cortex_agent import core\n")
    code, out, calls = _run_gate(mod, root_dep, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    hit = next(line for line in out.splitlines() if "[依赖违规]" in line)
    assert "cortex_agent/amazon/__init__.py:1" in hit
    assert "cortex_agent.core" in hit

    root_syntax = tmp_path / "repo_syntax"
    _write(root_syntax, "cortex_agent/core/__init__.py", "def broken(:\n")
    code, out, calls = _run_gate(mod, root_syntax, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    hit = next(line for line in out.splitlines() if "[语法错误]" in line)
    assert "cortex_agent/core/__init__.py" in hit


@pytest.mark.parametrize(
    "rel, body, fail, target",
    [
        ("cortex_agent/amazon/sample.py", "from . import core as c\n", False, ""),
        ("cortex_agent/amazon/sample.py", "from .core import x\n", False, ""),
        ("cortex_agent/amazon/sample.py", "from .. import core as c\n", True, "cortex_agent.core"),
        ("cortex_agent/amazon/sample.py", "from ..core import x\n", True, "cortex_agent.core"),
        ("cortex_agent/amazon/sample.py", "from cortex_agent import core as c\n", True, "cortex_agent.core"),
        ("cortex_agent/amazon/sample.py", "import core\n", True, "core"),
        ("cortex_agent/amazon/sample.py", "import cortex_agent.core as c\n", True, "cortex_agent.core"),
        ("cortex_agent/amazon/sample.py", "from cortex_agent import adapters\n", True, "cortex_agent.adapters"),
        ("cortex_agent/amazon/sub/sample.py", "from . import core\n", False, ""),
        ("cortex_agent/amazon/sub/sample.py", "from .. import core\n", False, ""),
        ("cortex_agent/amazon/sub/sample.py", "from ..core import x\n", False, ""),
        ("cortex_agent/amazon/sub/sample.py", "from ... import core\n", True, "cortex_agent.core"),
        ("cortex_agent/amazon/sub/sample.py", "from ...core import x\n", True, "cortex_agent.core"),
        ("cortex_agent/amazon/__init__.py", "from . import core\n", False, ""),
        ("cortex_agent/amazon/__init__.py", "from .. import core\n", True, "cortex_agent.core"),
        ("cortex_agent/amazon/sub/__init__.py", "from .. import core\n", False, ""),
        ("cortex_agent/amazon/sub/__init__.py", "from ... import core\n", True, "cortex_agent.core"),
        ("cortex_agent/core/llm.py", "from cortex_agent import amazon as a\n", True, "cortex_agent.amazon"),
        ("cortex_agent/core/llm.py", "from .. import amazon\n", True, "cortex_agent.amazon"),
        ("cortex_agent/core/llm.py", "from . import loop\n", False, ""),
        ("cortex_agent/core/llm.py", "import adapters\n", False, ""),
        ("cortex_agent/adapters/sample.py", "from cortex_agent import core, amazon\n", False, ""),
    ],
)
def test_relative_absolute_bare_and_alias_imports_resolve_by_package_depth(
    tmp_path, monkeypatch, capsys, rel, body, fail, target
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    if not fail:
        assert (code, len(calls)) == (0, 1)
        assert "[依赖违规]" not in out
    else:
        assert (code, len(calls)) == (1, 0)
        hit = next(line for line in out.splitlines() if "[依赖违规]" in line)
        assert f"{rel}:1" in hit
        assert f"`{target}`" in hit


@pytest.mark.parametrize(
    "rel, body, line, target",
    [
        (
            "cortex_agent/amazon/sample.py",
            'import importlib as il\nil.import_module("cortex_agent.core")\n',
            2,
            "cortex_agent.core",
        ),
        (
            "cortex_agent/amazon/sample.py",
            'from importlib import import_module as load\nload("cortex_agent.adapters")\n',
            2,
            "cortex_agent.adapters",
        ),
        ("cortex_agent/amazon/sample.py", '__import__("cortex_agent.core")\n', 1, "cortex_agent.core"),
        (
            "cortex_agent/amazon/sample.py",
            'import importlib\nimportlib.import_module("cortex_agent.core")\n',
            2,
            "cortex_agent.core",
        ),
        ("cortex_agent/core/llm.py", '__import__("cortex_agent.amazon")\n', 1, "cortex_agent.amazon"),
    ],
)
def test_dynamic_import_literal_calls_are_rejected(
    tmp_path, monkeypatch, capsys, rel, body, line, target
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    hits = [line_text for line_text in out.splitlines() if "[动态导入违规]" in line_text]
    assert len(hits) == 1
    assert f"{rel}:{line}" in hits[0]
    assert f"`{target}`" in hits[0]


@pytest.mark.parametrize("target", ["cortex_agent.core", "cortex_agent.adapters"])
def test_getattr_importlib_import_module_literal_is_rejected(
    tmp_path, monkeypatch, capsys, target
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    rel = "cortex_agent/amazon/sample.py"
    body = f'import importlib\ngetattr(importlib, "import_module")("{target}")\n'
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    hits = [line_text for line_text in out.splitlines() if "[动态导入违规]" in line_text]
    assert len(hits) == 1
    assert f"{rel}:2" in hits[0]
    assert f"`{target}`" in hits[0]


def test_getattr_importlib_import_module_same_layer_is_allowed(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    rel = "cortex_agent/amazon/sample.py"
    body = 'import importlib\ngetattr(importlib, "import_module")("cortex_agent.amazon")\n'
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)
    assert "[动态导入违规]" not in out


@pytest.mark.parametrize(
    "body",
    [
        (
            'import importlib\n'
            'def getattr(obj, name):\n'
            '    return obj\n'
            'getattr(importlib, "import_module")("cortex_agent.core")\n'
        ),
        (
            'import importlib\n'
            'def shadow(getattr):\n'
            '    getattr(importlib, "import_module")("cortex_agent.core")\n'
        ),
    ],
)
def test_getattr_importlib_import_module_shadowed_getattr_is_allowed(
    tmp_path, monkeypatch, capsys, body
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    rel = "cortex_agent/amazon/sample.py"
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)
    assert "[动态导入违规]" not in out


@pytest.mark.parametrize(
    "rel, body",
    [
        (
            "cortex_agent/amazon/sample.py",
            'from importlib import import_module as load\ndef load(name):\n    return name\nload("cortex_agent.core")\n',
        ),
        (
            "cortex_agent/amazon/sample.py",
            'from importlib import import_module as load\ndef shadow(load):\n    load("cortex_agent.core")\n',
        ),
        (
            "cortex_agent/amazon/sample.py",
            'import importlib as il\ndef shadow(il):\n    il.import_module("cortex_agent.core")\n',
        ),
        (
            "cortex_agent/amazon/sample.py",
            'def shadow(__import__):\n    __import__("cortex_agent.core")\n',
        ),
        (
            "cortex_agent/amazon/sample.py",
            'from importlib import import_module as load\nimport math as load\nload("cortex_agent.core")\n',
        ),
        (
            "cortex_agent/amazon/sample.py",
            '__import__ = lambda name: name\n__import__("cortex_agent.core")\n',
        ),
        (
            "cortex_agent/amazon/sample.py",
            'import importlib as il\nil = object()\nil.import_module("cortex_agent.core")\n',
        ),
    ],
)
def test_dynamic_import_shadowed_names_are_allowed(tmp_path, monkeypatch, capsys, rel, body):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)
    assert "[动态导入违规]" not in out


def test_dynamic_import_local_shadow_does_not_hide_later_real_call(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    rel = "cortex_agent/amazon/sample.py"
    body = (
        'from importlib import import_module as load\n'
        "\n"
        "def shadow(load):\n"
        '    load("cortex_agent.core")\n'
        "\n"
        'load("cortex_agent.core")\n'
    )
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    hits = [line for line in out.splitlines() if "[动态导入违规]" in line]
    assert len(hits) == 1
    assert f"{rel}:6" in hits[0]
    assert f"{rel}:4" not in hits[0]


def test_dynamic_import_inner_assignment_does_not_pollute_outer(tmp_path, monkeypatch, capsys):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    rel = "cortex_agent/amazon/sample.py"
    body = (
        'from importlib import import_module as load\n'
        "\n"
        "def inner():\n"
        "    load = lambda name: name\n"
        '    load("cortex_agent.core")\n'
        "\n"
        'load("cortex_agent.core")\n'
    )
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (1, 0)
    hits = [line for line in out.splitlines() if "[动态导入违规]" in line]
    assert len(hits) == 1
    assert f"{rel}:7" in hits[0]
    assert f"{rel}:5" not in hits[0]


@pytest.mark.parametrize(
    "body, line",
    [
        ('from importlib import import_module as load\nTARGET = "cortex_agent.core"\nload(TARGET)\n', 3),
        ('import importlib as il\nil.import_module(name)\n', 2),
        ('import_module("cortex_agent.core")\n', 1),
    ],
)
def test_dynamic_import_variable_or_unknown_binding_is_pending_not_rejected(
    tmp_path, monkeypatch, capsys, body, line
):
    mod = _load_constitution_gate()
    root = tmp_path / "repo"
    rel = "cortex_agent/amazon/sample.py"
    _write(root, rel, body)
    code, out, calls = _run_gate(mod, root, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)
    assert "[动态导入违规]" not in out
    hit = next(line_text for line_text in out.splitlines() if "[待核]" in line_text)
    assert f"{rel}:{line}" in hit


def test_current_repository_passes_constitution_gate(monkeypatch, capsys):
    mod = _load_constitution_gate()
    code, out, calls = _run_gate(mod, REPO_ROOT, monkeypatch, capsys)
    assert (code, len(calls)) == (0, 1)
    assert "[PASS] cortex_agent/evals" in out
    assert "ALL GREEN" not in out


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
