"""The importer can opt into create-only writes, including across serve processes."""
from __future__ import annotations

import http.client
import json
import multiprocessing
import os
import threading
from pathlib import Path

import pytest

from cortex_agent import service, sessions


def _payload(text, sid="imp-assistant-abc"):
    return {"id": sid, "model": "test", "messages": [{"role": "user", "content": text}]}


@pytest.fixture
def post(cortex_home):
    server = service.make_server("127.0.0.1", 0, api_token="test-only")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()

    def send(body):
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        try:
            conn.request("POST", "/v1/chat/sessions/import", json.dumps(body),
                         {"Authorization": "Bearer test-only", "Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        yield send
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def test_create_only_and_legacy_updates(post):
    first = _payload("first")
    assert post(dict(first, if_absent=True)) == (200, {"ok": True, "id": first["id"], "turns": 1})
    path = sessions.path_for(first["id"])
    original = path.read_bytes()
    assert post(dict(_payload("second"), if_absent=True)) == (200, {"ok": False, "error": "session_exists"})
    assert path.read_bytes() == original
    for update in (_payload("updated"), dict(_payload("again"), if_absent=False)):
        assert post(update)[1]["ok"]
        assert sessions.load(first["id"])["messages"] == update["messages"]
    assert not list(path.parent.glob("*.tmp"))


def test_flag_requires_json_boolean(post):
    for value in ("false", 1, 0, None, [], {}):
        status, data = post(dict(_payload("ignore"), if_absent=value))
        assert status == 400 and data["ok"] is False
    assert not sessions.path_for(_payload("")["id"]).exists()


def test_no_read_or_replacement_of_old_record(cortex_home, monkeypatch):
    old = sessions.path_for("imp-brain-A")
    old.write_bytes(b"previous record")
    alias = old.with_name("imp-brain-a.json")
    sid = alias.stem if alias.exists() else old.stem
    monkeypatch.setattr(sessions, "load", lambda sid: pytest.fail("read old session"))
    result = service.chat_session_import(dict(_payload("new", sid), if_absent=True))
    assert result == {"ok": False, "error": "session_exists"}
    assert old.read_bytes() == b"previous record"
    assert not list(old.parent.glob("*.tmp"))


def _compete(home, barrier, queue, text):
    sessions._DIR = home / "sessions"
    barrier.wait(timeout=15)
    result = service.chat_session_import(dict(_payload(text), if_absent=True))
    queue.put((text, result["ok"]))


def test_only_one_process_publishes(cortex_home):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    writers = [ctx.Process(target=_compete, args=(cortex_home, barrier, queue, name)) for name in ("a", "b")]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(timeout=25)
        assert writer.exitcode == 0
    results = dict(queue.get(timeout=2) for _ in writers)
    assert sorted(results.values()) == [False, True]
    winner = next(text for text, ok in results.items() if ok)
    assert sessions.load(_payload("")["id"])["messages"] == _payload(winner)["messages"]
    assert not list((cortex_home / "sessions").glob("*.tmp"))


def test_publication_failure_does_not_overwrite_or_leave_temp(post, monkeypatch):
    def fail(*args, **kwargs):
        raise PermissionError("blocked")

    if os.name == "nt":
        monkeypatch.setattr(Path, "rename", fail)
    else:
        monkeypatch.setattr(os, "link", fail)
    status, data = post(dict(_payload("new"), if_absent=True))
    assert status == 500 and not data["ok"]
    path = sessions.path_for(_payload("")["id"])
    assert not path.exists()
    assert not list(path.parent.glob("*.tmp"))


def test_manifest_advertises_exclusive_import(cortex_home):
    assert service.manifest()["capabilities"]["chat_import_if_absent"] is True
