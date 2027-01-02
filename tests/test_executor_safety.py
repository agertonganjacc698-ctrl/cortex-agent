"""executor 写路径的安全语义：intent/结果落账、幂等、复核、关闭 client、结构化信封。

只测行为，不碰真实 MCP：MCPClient 用假实现替换。
"""
from __future__ import annotations

import threading

import pytest

from cortex_agent import audit, config, executor
from cortex_agent.actions import Action
from cortex_agent.mcp_client import MCPError


@pytest.fixture()
def fake_mcp(monkeypatch):
    """替换 executor.MCPClient 的假客户端；记录实例、调用与 close()。"""
    class FakeMCP:
        init_error = None
        call_error = None
        instances: list = []

        def __init__(self, spec):
            self.spec = spec
            self.calls: list = []
            self.closed = False
            FakeMCP.instances.append(self)

        def initialize(self):
            if FakeMCP.init_error:
                raise FakeMCP.init_error

        def call_tool(self, name, arguments=None):
            if FakeMCP.call_error:
                raise FakeMCP.call_error
            self.calls.append((name, arguments))
            return {"content": [{"type": "text", "text": "done"}]}

        def close(self):
            self.closed = True

    monkeypatch.setattr(executor, "MCPClient", FakeMCP)
    return FakeMCP


@pytest.fixture()
def mcp_server(cortex_home):
    config.mcp_set_server("testgw", {
        "transport": "http",
        "url": "http://127.0.0.1:9/mcp",
        "writeActions": {
            "bid": {"tool": "update_bid",
                    "args": {"keyword": "{search_term}", "bid": "{new_bid}"}},
            "bid_rollback": {"tool": "update_bid",
                             "args": {"keyword": "{search_term}", "bid": "{current_bid}"}},
            "negative": {"tool": "add_negative_keyword",
                         "args": {"keyword": "{search_term}", "match_type": "{negate_match}"}},
            "negative_rollback": {"tool": "remove_negative_keyword",
                                  "args": {"keyword": "{search_term}"}},
        },
    })
    return "testgw"


def _bid_action(**over) -> Action:
    base = dict(kind="reduce_bid", search_term="term-a", current_bid=1.0,
                new_bid=1.1, change_pct=0.1)
    base.update(over)
    return Action(**base)


def test_dry_run_does_not_touch_mcp(fake_mcp, mcp_server):
    r = executor.execute(Action(kind="negative", search_term="t"), mcp_server)
    assert r["ok"] is True and r["dry_run"] is True
    assert fake_mcp.instances == []


def test_audit_failure_after_write_reports_unsettled(monkeypatch, mcp_server, fake_mcp):
    real_record = audit.record

    def flaky(entry):
        if entry.get("phase") == "result" and entry.get("outcome") == "written":
            raise OSError("audit disk full")
        return real_record(entry)

    monkeypatch.setattr(audit, "record", flaky)
    action = _bid_action()
    r = executor.execute(action, mcp_server, dry_run=False)

    assert r["ok"] is False
    assert r["reason"] == "unsettled"
    assert r["idempotency_key"]
    assert r["intent_id"]
    assert "audit disk full" in r["detail"]

    # 写其实发生了：调用一次、参数正确、client 已关闭。
    inst = fake_mcp.instances[0]
    assert inst.calls == [("update_bid", {"keyword": "term-a", "bid": "1.1"})]
    assert inst.closed is True

    # intent 留在审计里，可核对 / 回滚。
    entries = audit.load_all()
    assert any(e.get("idem") == r["idempotency_key"] and e.get("phase") == "intent"
               for e in entries)

    # 再执行会被幂等键拒绝，不会二次写入。
    r2 = executor.execute(action, mcp_server, dry_run=False)
    assert r2["ok"] is False
    assert r2["reason"] == "unsettled"
    assert len(fake_mcp.instances) == 1


def test_same_action_writes_only_once(mcp_server, fake_mcp):
    action = Action(kind="negative", search_term="bad term", negate_match="negativeExact")
    first = executor.execute(action, mcp_server, dry_run=False)
    assert first["ok"] is True
    assert first["audit_id"]

    second = executor.execute(action, mcp_server, dry_run=False)
    assert second["ok"] is False
    assert second["reason"] == "duplicate"
    assert second["idempotency_key"] == first["idempotency_key"]

    assert len(fake_mcp.instances) == 1
    assert len(fake_mcp.instances[0].calls) == 1


def test_client_closed_on_success(mcp_server, fake_mcp):
    r = executor.execute(Action(kind="negative", search_term="t"), mcp_server, dry_run=False)
    assert r["ok"] is True
    assert fake_mcp.instances[0].closed is True


def test_write_error_is_enveloped_and_client_closed(mcp_server, fake_mcp):
    fake_mcp.call_error = MCPError("gateway 500")
    r = executor.execute(Action(kind="negative", search_term="t"), mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "write_failed"
    assert "gateway 500" in r["detail"]
    assert fake_mcp.instances[0].closed is True


def test_initialize_error_is_enveloped_not_raised(mcp_server, fake_mcp):
    fake_mcp.init_error = MCPError("握手失败")
    r = executor.execute(Action(kind="negative", search_term="t"), mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "mcp_init_failed"
    assert "握手失败" in r["detail"]
    assert fake_mcp.instances[0].closed is True


@pytest.mark.parametrize("change_pct,current_bid,new_bid", [
    (0.25, 1.0, 1.25),    # 显式 change_pct 超 ±20%
    (-0.30, 1.0, 0.70),   # 显式 change_pct 超 ±20%（降价方向）
    (None, 1.0, 1.30),    # change_pct 缺失，按 current/new 反算 +30%
    (None, 1.0, 0.70),    # change_pct 缺失，按 current/new 反算 -30%
    (0.05, 1.0, 1.50),    # 谎报 change_pct，但 current/new 反算 +50%
])
def test_magnitude_gate_blocks_write(mcp_server, fake_mcp, change_pct, current_bid, new_bid):
    action = _bid_action(change_pct=change_pct, current_bid=current_bid, new_bid=new_bid)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "magnitude"
    assert fake_mcp.instances == []


def test_backcalc_within_limit_allows_write(mcp_server, fake_mcp):
    action = _bid_action(change_pct=None, current_bid=2.0, new_bid=1.8)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is True
    assert fake_mcp.instances[0].calls == [("update_bid", {"keyword": "term-a", "bid": "1.8"})]


def test_blocked_action_never_writes(mcp_server, fake_mcp):
    action = Action(kind="negative", search_term="t", blocked=True, block_reason="命中保护词")
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "blocked"
    assert "命中保护词" in r["detail"]
    assert fake_mcp.instances == []


def test_rollback_is_idempotent_and_closes_client(mcp_server, fake_mcp):
    r = executor.execute(_bid_action(), mcp_server, dry_run=False)
    assert r["ok"] is True

    rb = executor.rollback(r["audit_id"])
    assert rb["ok"] is True

    rb2 = executor.rollback(r["audit_id"])
    assert rb2["ok"] is False
    assert rb2["reason"] == "duplicate"

    # execute 一个 client，rollback 一个 client；第二次回滚没有再建 client。
    assert len(fake_mcp.instances) == 2
    assert fake_mcp.instances[1].calls == [("update_bid", {"keyword": "term-a", "bid": "1.0"})]
    assert all(i.closed for i in fake_mcp.instances)


def test_concurrent_same_action_writes_exactly_once(mcp_server, fake_mcp):
    """并发执行同一动作：幂等检查与 intent 落账必须原子，写接口只能调用一次。"""
    barrier = threading.Barrier(2, timeout=10)
    results: list = []
    action = Action(kind="negative", search_term="race term", negate_match="negativeExact")

    def _run():
        barrier.wait()
        results.append(executor.execute(action, mcp_server, dry_run=False))

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 2
    assert len([r for r in results if r.get("ok")]) == 1, results
    assert len([r for r in results if not r.get("ok")]) == 1, results
    assert len(fake_mcp.instances) == 1
    assert len(fake_mcp.instances[0].calls) == 1


@pytest.mark.parametrize("over", [
    {"current_bid": True, "new_bid": 1.05, "change_pct": 0.05},
    {"current_bid": 1.0, "new_bid": True, "change_pct": 0.05},
    {"current_bid": 1.0, "new_bid": 1.05, "change_pct": True},
], ids=["bool-current", "bool-new", "bool-pct"])
def test_bool_baseline_is_rejected(mcp_server, fake_mcp, over):
    """bool 不是合法数值基线：float(True)=1.0 不能骗过幅度复核。"""
    action = _bid_action(**over)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "magnitude"
    assert fake_mcp.instances == []


def test_rollback_refuses_intent_and_failed_records(mcp_server, fake_mcp):
    """只有已成功写入的结果记录才能回滚；intent 与 failed 记录不凭空多写一次。"""
    r = executor.execute(_bid_action(), mcp_server, dry_run=False)
    assert r["ok"] is True
    assert len(fake_mcp.instances) == 1

    intent = executor.rollback(r["intent_id"])
    assert intent["ok"] is False and intent["reason"] == "not_written"
    assert len(fake_mcp.instances) == 1

    fake_mcp.call_error = MCPError("gateway 500")
    failed = executor.execute(
        _bid_action(search_term="term-b"), mcp_server, dry_run=False)
    assert failed["ok"] is False
    failed_row = [e for e in audit.load_all()
                  if e.get("outcome") == "failed" and e.get("search_term") == "term-b"][-1]
    before = len(fake_mcp.instances)
    rb = executor.rollback(failed_row["id"])
    assert rb["ok"] is False and rb["reason"] == "not_written"
    assert len(fake_mcp.instances) == before
