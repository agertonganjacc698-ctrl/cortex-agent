"""executor 幅度复核的 fail-closed 语义：change_pct / 反算值为 NaN、±inf 一律拒绝。

NaN 会让 `max(..., key=abs)` 与 `abs(pct) > 0.2` 都失效，必须显式用 isfinite 拦截。
正常有限值的 ±20% 边界判定保持不变。
"""
from __future__ import annotations

import pytest

from cortex_agent import config, executor
from cortex_agent.actions import Action


@pytest.fixture()
def fake_mcp(monkeypatch):
    """替换 executor.MCPClient 的假客户端；记录实例与调用。"""
    class FakeMCP:
        instances: list = []

        def __init__(self, spec):
            self.spec = spec
            self.calls: list = []
            self.closed = False
            FakeMCP.instances.append(self)

        def initialize(self):
            pass

        def call_tool(self, name, arguments=None):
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
        },
    })
    return "testgw"


def _bid_action(**over) -> Action:
    base = dict(kind="reduce_bid", search_term="term-a", current_bid=1.0,
                new_bid=1.1, change_pct=0.1)
    base.update(over)
    return Action(**base)


@pytest.mark.parametrize("change_pct,current_bid,new_bid", [
    pytest.param(float("nan"), 1.0, 1.5, id="nan-with-backcalc-over"),
    pytest.param(float("nan"), 1.0, 1.1, id="nan-only-poison"),
    pytest.param(float("inf"), 1.0, 1.5, id="pos-inf"),
    pytest.param(float("-inf"), 1.0, 1.5, id="neg-inf"),
    pytest.param(float("inf"), 1.0, 1.05, id="pos-inf-small-backcalc"),
])
def test_nonfinite_change_pct_rejected(fake_mcp, mcp_server,
                                        change_pct, current_bid, new_bid):
    action = _bid_action(change_pct=change_pct, current_bid=current_bid, new_bid=new_bid)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "magnitude"
    assert "非有限值" in r["detail"]
    assert fake_mcp.instances == []


@pytest.mark.parametrize("change_pct,current_bid,new_bid", [
    pytest.param(0.05, float("nan"), 1.5, id="current-nan"),
    pytest.param(0.05, 1.0, float("nan"), id="new-nan"),
    pytest.param(0.05, 1.0, float("inf"), id="new-inf"),
    pytest.param(0.05, float("inf"), 1.0, id="current-inf"),
    pytest.param(None, 1.0, float("nan"), id="new-nan-no-explicit"),
    pytest.param(None, float("nan"), 1.5, id="current-nan-no-explicit"),
])
def test_nonfinite_backcalc_rejected(fake_mcp, mcp_server,
                                     change_pct, current_bid, new_bid):
    action = _bid_action(change_pct=change_pct, current_bid=current_bid, new_bid=new_bid)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "magnitude"
    assert "非有限值" in r["detail"]
    assert fake_mcp.instances == []


@pytest.mark.parametrize("change_pct,current_bid,new_bid,bid_arg", [
    pytest.param(0.2, 1.0, 1.2, "1.2", id="explicit-plus-20-boundary"),
    pytest.param(-0.2, 1.0, 0.8, "0.8", id="explicit-minus-20-boundary"),
    pytest.param(None, 1.0, 1.2, "1.2", id="backcalc-plus-20-boundary"),
    pytest.param(None, 1.0, 0.8, "0.8", id="backcalc-minus-20-boundary"),
    pytest.param(0.05, 1.0, 1.05, "1.05", id="small-move"),
])
def test_finite_within_limit_still_allowed(fake_mcp, mcp_server,
                                           change_pct, current_bid, new_bid, bid_arg):
    action = _bid_action(change_pct=change_pct, current_bid=current_bid, new_bid=new_bid)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is True
    assert fake_mcp.instances[0].calls == [("update_bid", {"keyword": "term-a", "bid": bid_arg})]


@pytest.mark.parametrize("change_pct,current_bid,new_bid", [
    pytest.param(0.05, 0.0, 1.5, id="zero-current-explicit-small"),
    pytest.param(None, 0.0, 1.5, id="zero-current-no-explicit"),
    pytest.param(0.05, -1.0, 1.5, id="negative-current-explicit-small"),
    pytest.param(None, -1.0, 1.5, id="negative-current-no-explicit"),
    pytest.param(0.05, None, 1.5, id="missing-current-explicit-small"),
    pytest.param(None, None, 1.5, id="missing-current-no-explicit"),
    pytest.param(0.05, "abc", 1.5, id="unparseable-current-explicit-small"),
    pytest.param(None, "abc", 1.5, id="unparseable-current-no-explicit"),
    pytest.param(0.05, 1.0, "abc", id="unparseable-new-explicit-small"),
    pytest.param(None, 1.0, "abc", id="unparseable-new-no-explicit"),
])
def test_untrusted_bid_baseline_rejected(fake_mcp, mcp_server,
                                         change_pct, current_bid, new_bid):
    action = _bid_action(change_pct=change_pct, current_bid=current_bid, new_bid=new_bid)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "magnitude"
    assert fake_mcp.instances == []


@pytest.mark.parametrize("change_pct,current_bid,new_bid", [
    pytest.param(None, 1.0, 1.25, id="backcalc-over"),
    pytest.param(0.25, 1.0, 1.05, id="explicit-over"),
    pytest.param(0.05, 1.0, 1.5, id="lied-explicit-over"),
    pytest.param(None, 1.0, 0.75, id="backcalc-under"),
])
def test_finite_beyond_limit_still_rejected(fake_mcp, mcp_server,
                                            change_pct, current_bid, new_bid):
    action = _bid_action(change_pct=change_pct, current_bid=current_bid, new_bid=new_bid)
    r = executor.execute(action, mcp_server, dry_run=False)
    assert r["ok"] is False
    assert r["reason"] == "magnitude"
    assert fake_mcp.instances == []
