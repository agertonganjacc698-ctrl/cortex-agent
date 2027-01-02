"""task_id 强校验：任务目录之外的文件一个都读不到、写不了。

`_task_path` 是所有入口（MCP / HTTP / CLI）唯一的路径构造点；
曾经 `id="../auth"` 能读到 `~/.cortex/auth.json`（OAuth 令牌）。
"""
from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request

import pytest

from cortex_agent import task_runner

_ALLOWED_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


def _plant(home, name: str, payload: dict) -> None:
    (home / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_task_dir_is_isolated_under_cortex_home(cortex_home):
    assert task_runner.TASK_DIR == cortex_home / "tasks"


def test_traversal_cannot_read_config(cortex_home):
    _plant(cortex_home, "config.json", {"marker": "outside-config"})
    with pytest.raises(ValueError):
        task_runner.load("../config")


def test_traversal_cannot_read_auth_token(cortex_home):
    _plant(cortex_home, "auth.json", {"access_token": "super-secret-token"})
    with pytest.raises(ValueError) as excinfo:
        task_runner.load("../auth")
    # 拒绝信息里也不能把令牌带出来
    assert "super-secret-token" not in str(excinfo.value)


@pytest.mark.parametrize("bad_id", [
    "../config", "../auth", "a/b", "..\\auth", "/etc/passwd", "", "..%2Fauth",
    ".", "..", "a\x00b", "foo bar", "a:b", "a*", "CON", "a\nb",
])
def test_illegal_ids_are_rejected(cortex_home, bad_id):
    with pytest.raises(ValueError):
        task_runner.load(bad_id)


def test_illegal_id_cannot_write_outside_task_dir(cortex_home):
    with pytest.raises(ValueError):
        task_runner.append_log("../evil", "should never land")
    assert not (cortex_home / "evil.json").exists()


def test_created_task_still_loads_and_updates(cortex_home):
    task = task_runner.create("Legit task", steps=["one", "two"])
    assert _ALLOWED_ID.fullmatch(task["id"])
    assert task_runner.load(task["id"])["title"] == "Legit task"

    updated = task_runner.update_step(task["id"], 1, "completed", "done")
    assert updated["steps"][0]["status"] == "completed"
    assert task_runner.load(task["id"])["steps"][0]["notes"] == "done"

    assert task_runner.set_status(task["id"], "cancelled")["status"] == "cancelled"
    assert task_runner.load(task["id"])["status"] == "cancelled"


def test_create_with_non_ascii_title_yields_a_loadable_id(cortex_home):
    task = task_runner.create("发布 v2")
    assert _ALLOWED_ID.fullmatch(task["id"])
    assert task_runner.load(task["id"])["title"] == "发布 v2"


def test_same_second_create_never_overwrites_existing_task(cortex_home, monkeypatch):
    """同秒同标题连续创建必须得到不同 ID，不能把前一条任务静默覆盖。"""
    monkeypatch.setattr(task_runner.time, "strftime", lambda *a, **k: "20261224000000")
    first = task_runner.create("Same title")
    second = task_runner.create("Same title")
    assert first["id"] != second["id"]
    assert task_runner.load(first["id"])["title"] == "Same title"
    assert task_runner.load(second["id"])["title"] == "Same title"


def test_legacy_non_ascii_task_file_still_loads_and_updates(cortex_home):
    """升级前 `_slug` 允许中文：机器上已有的中文 ID 任务文件必须还能读写。"""
    task_dir = cortex_home / "tasks"
    task_dir.mkdir(parents=True, exist_ok=True)
    legacy_id = "20261201-发布-v2"
    _plant(task_dir, f"{legacy_id}.json", {
        "id": legacy_id,
        "title": "旧任务",
        "status": "pending",
        "created_at": 1.0,
        "updated_at": 1.0,
        "notes": "",
        "steps": [{"index": 1, "title": "one", "status": "pending", "notes": ""}],
        "events": [],
        "resume": {},
    })

    assert legacy_id in [t["id"] for t in task_runner.list_tasks()]
    assert task_runner.load(legacy_id)["title"] == "旧任务"

    updated = task_runner.update_step(legacy_id, 1, "completed", "done")
    assert updated["steps"][0]["status"] == "completed"
    assert task_runner.load(legacy_id)["steps"][0]["notes"] == "done"


def test_http_get_illegal_task_id_returns_structured_400(cortex_home):
    """HTTP GET 的非法 task id 必须返回结构化 400，不得抛原始 Traceback 断连接。"""
    from cortex_agent import service

    server = service.make_server("127.0.0.1", 0, api_token="test-token")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        for path in ("/v1/tasks/..%2Fauth", "/v1/tasks/..%2Fauth/resume"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}",
                headers={"Authorization": "Bearer test-token"})
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                urllib.request.urlopen(req, timeout=5)
            err = excinfo.value
            assert err.code == 400
            body = json.loads(err.read().decode("utf-8"))
            assert body["ok"] is False and "非法任务 ID" in body["error"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
