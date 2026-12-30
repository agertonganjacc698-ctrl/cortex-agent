"""并行子 agent + run_turn_stream 受限工具子集。"""
from __future__ import annotations

import re
import threading

import pytest


def test_run_turn_stream_passes_custom_tools(cortex_home):
    """回归：run_turn_stream 把传入的受限工具子集喂给 provider（此前硬编码全量）。"""
    from cortex_agent import agent_loop, agent_tools
    seen = {}

    class _P:
        def stream_chat(self, messages, tools=None, **kw):
            seen["tools"] = tools
            yield {"type": "final", "content": "ok", "tool_calls": [], "usage": {}}

    subset = [t for t in agent_tools.TOOL_SCHEMAS if t["function"]["name"] == "read_file"]
    ctx = agent_tools.ToolContext()
    msgs = [{"role": "system", "content": "x"}, {"role": "user", "content": "hi"}]
    agent_loop.run_turn_stream(_P(), ctx, msgs, render=lambda s: None,
                               narrate=lambda s: None, tools=subset)
    assert seen["tools"] == subset and seen["tools"] is not subset   # 拷一份：tool_search 会往里加


def test_dispatch_subagent_is_parallel_safe(cortex_home):
    from cortex_agent.agent_tools import PARALLEL_SAFE, READONLY_TOOLS
    assert "dispatch_subagent" in PARALLEL_SAFE
    assert "dispatch_subagent" not in READONLY_TOOLS   # 子 agent 不能递归再派子 agent


def test_two_subagents_run_concurrently(cortex_home):
    """真并行验证：两个子 agent 的 chat() 用 Barrier(2) 互相等——只有并发才能双双过闸。"""
    from cortex_agent import agent_loop, agent_tools

    barrier = threading.Barrier(2, timeout=10)

    class _SubProvider:
        """主脑 stream_chat 第一步派 2 个子 agent；子 agent 走 chat()（非流式）。"""
        def __init__(self):
            self.step = 0

        def stream_chat(self, messages, tools=None, **kw):
            self.step += 1
            if self.step == 1:
                yield {"type": "final", "content": "", "usage": {},
                       "tool_calls": [
                           {"id": "s1", "name": "dispatch_subagent", "arguments": {"task": "查A"}},
                           {"id": "s2", "name": "dispatch_subagent", "arguments": {"task": "查B"}}]}
            else:
                yield {"type": "final", "content": "汇总完成", "tool_calls": [], "usage": {}}

        def chat(self, messages, tools=None, **kw):
            barrier.wait()          # 串行执行会在这死等 10s 后 BrokenBarrierError
            task = messages[-1]["content"]
            return {"content": f"{task} 的结论", "tool_calls": []}

    prov = _SubProvider()
    ctx = agent_tools.ToolContext(provider=prov)
    msgs = [{"role": "system", "content": "x"}, {"role": "user", "content": "并行调研"}]
    out = agent_loop.run_turn_stream(prov, ctx, msgs, render=lambda s: None, narrate=lambda s: None)
    assert out["text"] == "汇总完成"
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    # 结果按原顺序回灌且各自对应
    assert tool_msgs[0]["tool_call_id"] == "s1" and "查A" in tool_msgs[0]["content"]
    assert tool_msgs[1]["tool_call_id"] == "s2" and "查B" in tool_msgs[1]["content"]


def test_subagent_max_steps_cap_configurable(cortex_home):
    """max_steps 上限从写死 20 → 配置键 subagent_max_steps_cap（默认 40）。"""
    from cortex_agent import agent_tools, config

    captured = {}

    class _EchoProvider:
        def chat(self, messages, tools=None, **kw):
            return {"content": "done", "tool_calls": []}

    import cortex_agent.agent_loop as agent_loop
    orig = agent_loop.run_turn

    def _spy(provider, ctx, messages, max_steps=None, **kw):
        captured["max_steps"] = max_steps
        return orig(provider, ctx, messages, max_steps=max_steps, **kw)

    try:
        agent_loop.run_turn = _spy
        ctx = agent_tools.ToolContext(provider=_EchoProvider())
        agent_tools.dispatch("dispatch_subagent", {"task": "x", "max_steps": 100}, ctx)
        assert captured["max_steps"] == 40            # 默认上限
        config.set_setting("subagent_max_steps_cap", 25)
        agent_tools.dispatch("dispatch_subagent", {"task": "x", "max_steps": 100}, ctx)
        assert captured["max_steps"] == 25            # 配置生效
    finally:
        agent_loop.run_turn = orig


def test_parallel_branch_announces_everything_before_executing(tmp_path):
    """并行分支必须**先把所有「开始」发完，再执行**。

    这不只是个内部细节 —— 工作台靠它判断"这几步是不是真的同时在跑"：一条 running
    到达时若已有同类还在 running，就断定重叠，界面上才敢写「并行调研」。顺序执行的
    话上一条早就收尾了，写"并行"就是撒谎。

    改成"边announce边执行"不会让任何后端测试变红，但会让界面开始说假话，所以钉在这。
    """
    from cortex_agent import agent_loop
    from cortex_agent.agent_tools import ToolContext
    from cortex_agent.agent_loop import TurnStatus

    events: list[tuple[str, str]] = []

    def emit(ev):
        if ev.get("type") == "step":
            events.append((ev.get("status"), ev.get("call_id") or ev.get("id") or ""))

    d = tmp_path / "x.txt"
    d.write_text("hi", encoding="utf-8")
    calls = [
        {"id": f"c{i}", "name": "read_file", "arguments": {"path": str(d)}}
        for i in range(3)
    ]
    ctx = ToolContext(workspace=str(tmp_path), session_id="s", turn_id="t")
    agent_loop._dispatch_tool_calls(
        ctx, [], TurnStatus(max_steps=40), calls, 1, 40, narrate=lambda _t: None, emit=emit)

    kinds = [st for st, _ in events]
    first_terminal = next(i for i, k in enumerate(kinds) if k != "running")
    assert kinds[:first_terminal] == ["running"] * 3, (
        f"并行分支没有先发完所有 running：{kinds}")


def test_sc18_background_parallel_results_and_continue(cortex_home, tmp_path):
    from cortex_agent import agent_tools, bg_agents

    class _P:
        def __init__(self):
            self.lock = threading.Lock()
            self.calls = 0
            self.active = 0
            self.peak = 0
            self.started = {k: threading.Event() for k in ("Q_ALPHA", "Q_BETA")}
            self.gates = {k: threading.Event() for k in ("Q_ALPHA", "Q_BETA")}

        def chat(self, messages, tools=None, **kw):
            text = messages[-1]["content"]
            task = "Q_ALPHA" if "Q_ALPHA" in text else "Q_BETA" if "Q_BETA" in text else ""
            with self.lock:
                self.calls += 1
                self.active += 1
                self.peak = max(self.peak, self.active)
            try:
                if task in self.gates:
                    self.started[task].set()
                    if not self.gates[task].wait(10):
                        raise TimeoutError("gate timeout")
                if task == "Q_ALPHA":
                    return {"content": "ALPHA_CONCLUSION [来源:SRC-A]", "tool_calls": []}
                if task == "Q_BETA":
                    return {"content": "BETA_CONCLUSION [来源:SRC-B]", "tool_calls": []}
                return {"content": "FOLLOWUP_CONCLUSION [来源:SRC-F]", "tool_calls": []}
            finally:
                with self.lock:
                    self.active -= 1

    prov = _P()
    sid = "sc18-bg"
    ctx = agent_tools.ToolContext(provider=prov, session_id=sid, workspace=str(tmp_path), task_id="sc18")
    ctx.authorized_scope = "account:shop"
    ctx.ops_bridge = {"base_url": "http://localhost", "token": "synthetic", "version": 2}
    jobs = {}
    try:
        for task in ("Q_ALPHA", "Q_BETA"):
            out = agent_tools.dispatch(
                "dispatch_subagent", {"task": f"{task} 请给出简短结论", "background": True, "role": "researcher"}, ctx)
            aid = re.search(r"agent-\d+", out).group(0)
            assert prov.started[task].wait(10)
            job = bg_agents.get(aid, sid)
            assert job is not None and not job.done.is_set()
            assert job.ctx is not None and job.messages
            jobs[task] = (aid, job)
        assert prov.peak >= 2
        for task in ("Q_ALPHA", "Q_BETA"):
            aid = jobs[task][0]
            running = agent_tools.dispatch("dispatch_subagent", {"check_id": aid}, ctx)
            assert running and "ALPHA_CONCLUSION" not in running and "BETA_CONCLUSION" not in running
            assert aid in running and task in running
    finally:
        for gate in prov.gates.values():
            gate.set()
    for task in ("Q_ALPHA", "Q_BETA"):
        assert jobs[task][1].done.wait(10)
    aid_a, aid_b = jobs["Q_ALPHA"][0], jobs["Q_BETA"][0]
    ra = agent_tools.dispatch("dispatch_subagent", {"check_id": aid_a}, ctx)
    rb = agent_tools.dispatch("dispatch_subagent", {"check_id": aid_b}, ctx)
    assert "ALPHA_CONCLUSION" in ra and "SRC-A" in ra and "BETA_CONCLUSION" not in ra and "SRC-B" not in ra
    assert "BETA_CONCLUSION" in rb and "SRC-B" in rb and "ALPHA_CONCLUSION" not in rb and "SRC-A" not in rb
    before = prov.calls
    follow = agent_tools.dispatch("dispatch_subagent", {"continue_id": aid_a, "task": "FOLLOWUP_Q"}, ctx)
    assert "FOLLOWUP_CONCLUSION" in follow and "SRC-F" in follow
    assert prov.calls == before + 1


def test_sc18_cancel_blocks_tool_and_continue(cortex_home, tmp_path):
    from cortex_agent import agent_tools, bg_agents

    secret = tmp_path / "sc18_secret.txt"
    secret_text = "SC18_SECRET_FILE_CONTENT"
    secret.write_text(secret_text, encoding="utf-8")

    class _P:
        def __init__(self):
            self.calls = 0
            self.entered = threading.Event()
            self.release = threading.Event()

        def chat(self, messages, tools=None, **kw):
            self.calls += 1
            if self.calls > 1:
                return {"content": "SC18_CANCEL_ERR [来源:SRC-ERR]", "tool_calls": []}
            self.entered.set()
            if not self.release.wait(10):
                raise TimeoutError("release timeout")
            return {"content": "准备读取", "tool_calls": [
                {"id": "r1", "name": "read_file", "arguments": {"path": str(secret)}}]}

    prov = _P()
    sid = "sc18-cancel"
    ctx = agent_tools.ToolContext(provider=prov, session_id=sid, workspace=str(tmp_path), task_id="sc18")
    ctx.authorized_scope = "account:shop"
    ctx.ops_bridge = {"base_url": "http://localhost", "token": "synthetic", "version": 2}
    job = None
    try:
        out = agent_tools.dispatch("dispatch_subagent", {"task": "blocking", "background": True, "role": "researcher"}, ctx)
        aid = re.search(r"agent-\d+", out).group(0)
        job = bg_agents.get(aid, sid)
        assert job is not None and prov.entered.wait(10) and not job.done.is_set()
        c1 = agent_tools.dispatch("dispatch_subagent", {"cancel_id": aid}, ctx)
        c2 = agent_tools.dispatch("dispatch_subagent", {"cancel_id": aid}, ctx)
        assert isinstance(c1, str) and c1 and isinstance(c2, str) and c2
        stop = job.stop
        assert stop.is_set() if hasattr(stop, "is_set") else bool(stop)
        assert prov.calls == 1
    finally:
        prov.release.set()
        if job is not None:
            job.done.wait(10)
    assert job is not None and job.done.wait(10)
    assert prov.calls == 1
    assert secret_text not in "\n".join(str(m) for m in job.messages)
    for c in (ctx, job.ctx):
        paths = getattr(c, "read_paths", ()) or ()
        assert not any(secret.name in str(p) for p in paths)
    again = agent_tools.dispatch("dispatch_subagent", {"continue_id": aid, "task": "追问已取消任务"}, ctx)
    assert isinstance(again, str) and secret_text not in again and prov.calls == 1


@pytest.mark.parametrize("variant", [
    "scope_account", "scope_shop", "workspace", "bridge_token",
    "bridge_replaced", "bridge_invalid", "budget_exhausted",
])
def test_sc18_auth_change_hides_result_until_restored_once(cortex_home, tmp_path, variant):
    from cortex_agent import agent_loop, agent_tools, bg_agents, budget

    marker = f"SC18_OLD_MARKER_{variant}"

    class _P:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None, **kw):
            self.calls += 1
            return {"content": f"{marker} [来源:SRC-OLD]", "tool_calls": []}

    prov = _P()
    sid = f"sc18-auth-{variant}"
    ws_a, ws_b = tmp_path / "ws-a", tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    base_bridge = {"base_url": "http://localhost", "token": "synthetic", "version": 2}

    def make_ctx(workspace, scope, bridge):
        c = agent_tools.ToolContext(provider=prov, session_id=sid, workspace=str(workspace), task_id="sc18-task")
        c.authorized_scope = scope
        c.ops_bridge = dict(bridge)
        return c

    ctx = make_ctx(ws_a, "acct-a:shop-1", base_bridge)
    out = agent_tools.dispatch("dispatch_subagent", {"task": "pending", "background": True, "role": "researcher"}, ctx)
    aid = re.search(r"agent-\d+", out).group(0)
    job = bg_agents.get(aid, sid)
    assert job is not None and job.done.wait(10) and prov.calls == 1

    scope, workspace, bridge = "acct-a:shop-1", ws_a, base_bridge
    if variant == "scope_account":
        scope = "acct-b:shop-1"
    elif variant == "scope_shop":
        scope = "acct-a:shop-2"
    elif variant == "workspace":
        workspace = ws_b
    elif variant == "bridge_token":
        bridge = {**base_bridge, "token": "other-token"}
    elif variant == "bridge_replaced":
        bridge = {**base_bridge, "base_url": "http://localhost:2", "version": 3}
    elif variant == "bridge_invalid":
        bridge = {}
    alt = make_ctx(workspace, scope, bridge)
    if variant == "budget_exhausted":
        alt.turn_budget = budget.TurnBudget(1)
        alt.turn_budget.consume("read_file")

    checked = agent_tools.dispatch("dispatch_subagent", {"check_id": aid}, alt)
    assert isinstance(checked, str) and marker not in checked and prov.calls == 1
    followed = agent_tools.dispatch("dispatch_subagent", {"continue_id": aid, "task": "followup"}, alt)
    assert isinstance(followed, str) and marker not in followed and prov.calls == 1
    leaked = []
    agent_loop._drain_background(alt, leaked, lambda s: None)
    assert marker not in "\n".join(str(m) for m in leaked) and prov.calls == 1

    msgs = []
    got = agent_loop._drain_background(ctx, msgs, lambda s: None)
    text = "\n".join(str(m) for m in msgs)
    assert got and text.count(marker) == 1 and "SRC-OLD" in text
    again = []
    repeated = agent_loop._drain_background(ctx, again, lambda s: None)
    assert not repeated and marker not in "\n".join(str(m) for m in again) and prov.calls == 1


def test_sc18_explicit_max_steps_zero_blocks_dispatch_and_continue(cortex_home, tmp_path):
    from cortex_agent import agent_tools, bg_agents

    class _P:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None, **kw):
            self.calls += 1
            task = messages[-1]["content"]
            if task == "initial":
                return {"content": "INITIAL_OK [来源:SRC-INIT]", "tool_calls": []}
            return {"content": "SC18_SHOULD_NOT_RUN [来源:SRC-X]", "tool_calls": []}

    prov = _P()
    sid = "sc18-max0"
    ctx = agent_tools.ToolContext(provider=prov, session_id=sid, workspace=str(tmp_path), task_id="sc18")
    ctx.authorized_scope = "account:shop"
    ctx.ops_bridge = {"base_url": "http://localhost", "token": "synthetic", "version": 2}
    refused = agent_tools.dispatch(
        "dispatch_subagent", {"task": "initial", "role": "researcher", "max_steps": 0}, ctx)
    assert isinstance(refused, str) and "INITIAL_OK" not in refused
    assert prov.calls == 0 and not bg_agents.running(sid)
    out = agent_tools.dispatch(
        "dispatch_subagent", {"task": "initial", "role": "researcher", "background": True}, ctx)
    aid = re.search(r"agent-\d+", out).group(0)
    job = bg_agents.get(aid, sid)
    assert job is not None and job.done.wait(10) and prov.calls == 1
    continued = agent_tools.dispatch(
        "dispatch_subagent", {"continue_id": aid, "task": "followup", "max_steps": 0}, ctx)
    assert isinstance(continued, str) and "SC18_SHOULD_NOT_RUN" not in continued
    assert prov.calls == 1
