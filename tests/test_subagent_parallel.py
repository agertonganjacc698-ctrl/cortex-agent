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


def _a06_delegations(*duties):
    return {duty: {"role": "data_analyst", "max_steps": 1} for duty in duties}


class _a06_Provider:
    def __init__(self, respond):
        self.respond, self.requests, self.calls, self._lock = respond, [], 0, threading.Lock()

    def chat(self, messages, tools=None, **kw):
        with self._lock:
            self.calls += 1
            self.requests.append({"messages": messages, "tools": tools})
        return self.respond(messages, tools, kw)


def _a06_sources():
    common = {
        "scope": "account:de-store",
        "marketplace": "DE",
        "sku": "SKU-DE-1",
        "auth_version": "auth-v1",
        "status": "ok",
    }
    return {
        "product": {
            **common,
            "source": "商品源-P",
            "version": "pv1",
            "window": "pw1",
            "ref": "ref-product",
            "variant": "红色M",
            "substitute": "SUB-A06-P-91F",
            "buyer": "BUYER-LEAK",
            "orders": ["ORDER-LEAK"],
            "nested": {"secret": "NESTED-SECRET"},
        },
        "inventory": {
            **common,
            "source": "库存源-I",
            "version": "iv1",
            "window": "iw1",
            "ref": "ref-inventory",
            "available": 0,
            "sales_window": "WIN-A06-I-72Q",
            "sales": 0,
            "inbound_qty": 0,
            "eta": "",
            "lead_days": 0,
            "unit_margin": 99.9,
            "purchase_price": 88.8,
            "buyer": "INV-BUYER-LEAK",
            "orders": ["INV-ORDER-LEAK"],
        },
    }


def _a06_step_context(delegations=None):
    roles = frozenset({"product", "inventory"})
    step = {
        "scope": "account:de-store",
        "marketplace": "DE",
        "sku": "SKU-DE-1",
        "auth_version": "auth-v1",
        "roles": roles,
        "selected": roles,
        "sources": _a06_sources(),
    }
    if delegations is not None:
        step["delegations"] = delegations
    return step


def _a06_ctx(provider, steps=12):
    from cortex_agent import agent_tools, budget

    ctx = agent_tools.ToolContext(
        provider=provider,
        allowed_tools=frozenset({"product_lookup", "inventory_lookup"}),
        ops_context={"history": "PARENT-SECRET"},
        session_id="sid",
        turn_id="tid",
    )
    (
        ctx.authorized_scope,
        ctx.tool_scope,
        ctx.turn_budget,
    ) = (
        "account:de-store",
        ctx.allowed_tools,
        budget.TurnBudget(steps),
    )
    return ctx


def _a06_prepare(ctx, step):
    from cortex_agent import service

    service._prepare_step_turn(
        ctx,
        "德国站这款商品会断货吗，替代品和利润影响如何",
        "inventory",
        step,
        use_tools=True,
        max_steps=12,
    )


def _a06_reply(summary, refs=None, tool_calls=None):
    import json

    return {
        "content": json.dumps(
            {"summary": summary, "refs": refs or [], "gaps": []},
            ensure_ascii=False,
        ),
        "tool_calls": tool_calls or [],
        "usage": {},
    }


def _a06_payload(request):
    import json

    messages = request["messages"]
    assert (
        len(messages) == 2
        and [m["role"] for m in messages] == ["system", "user"]
    )
    return json.loads(messages[1]["content"])


def _a06_dispatch(tool, ctx):
    from cortex_agent import agent_tools

    result = agent_tools.dispatch(tool, {}, ctx)
    assert isinstance(result, str) and result
    return result


def _a06_assert_no_leaks(output, *allowed):
    leaks = (
        "SUB-A06-P-91F",
        "WIN-A06-I-72Q",
        "红色M",
        "PARENT-SECRET",
        "BUYER-LEAK",
        "ORDER-LEAK",
        "NESTED-SECRET",
        "A06-FORGED-SUMMARY",
        "ref-forged-A06",
        "A06-RAW-EXCEPTION-LEAK",
        "A06-TOOLCALL-LEAK",
    )
    assert all(
        leak not in output
        for leak in leaks
        if leak not in allowed
    )


def test_a06_concurrent_delegations_keep_duty_isolation(cortex_home):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from cortex_agent import agent_tools

    barrier = threading.Barrier(2, timeout=5)

    def respond(messages, tools, kw):
        barrier.wait()
        duty = json.loads(messages[1]["content"])["scope"]["duty"]
        return {
            "product": _a06_reply(["substitute"], ["ref-product"]),
            "inventory": _a06_reply(["sales_window"], ["ref-inventory"]),
        }.get(duty, _a06_reply([]))

    provider = _a06_Provider(respond)
    ctx = _a06_ctx(provider)
    _a06_prepare(ctx, _a06_step_context(_a06_delegations("product", "inventory")))
    with ThreadPoolExecutor(2) as pool:
        futures = {
            "product": pool.submit(agent_tools.dispatch, "product_lookup", {}, ctx),
            "inventory": pool.submit(agent_tools.dispatch, "inventory_lookup", {}, ctx),
        }
        outs = {
            duty: future.result()
            for duty, future in futures.items()
        }
    assert (
        all(isinstance(out, str) and out for out in outs.values())
        and provider.calls == len(provider.requests) == 2
    )
    by_duty, raw_by = {}, {}
    for request in provider.requests:
        assert request["tools"] == []
        payload = _a06_payload(request)
        assert set(payload) == {"question", "scope", "evidence", "budget"}
        duty = payload["scope"]["duty"]
        assert (
            duty in ("product", "inventory")
            and duty not in by_duty
        )
        assert (
            payload["scope"]["sku"] == "SKU-DE-1"
            and payload["budget"]["max_steps"] == 1
        )
        raw = json.dumps(request["messages"], ensure_ascii=False)
        assert all(
            leak not in raw
            for leak in (
                "PARENT-SECRET",
                "BUYER-LEAK",
                "ORDER-LEAK",
                "NESTED-SECRET",
            )
        )
        by_duty[duty], raw_by[duty] = payload, raw
    assert all(
        by_duty[duty]["question"]
        == agent_tools.STEP_CAPABILITY_SPECS[duty]["purpose"]
        for duty in ("product", "inventory")
    )
    pe, ie = (
        by_duty["product"]["evidence"],
        by_duty["inventory"]["evidence"],
    )
    assert (
        pe["fields"]["substitute"] == "SUB-A06-P-91F"
        and ie["fields"]["sales_window"] == "WIN-A06-I-72Q"
    )
    for evidence, meta in (
        (pe, ("商品源-P", "ref-product", "pv1", "pw1")),
        (ie, ("库存源-I", "ref-inventory", "iv1", "iw1")),
    ):
        assert tuple(
            evidence[key]
            for key in ("source", "ref", "version", "window")
        ) == meta
        assert not {"buyer", "orders", "nested"} & evidence["fields"].keys()
    assert all(
        x not in raw_by["product"]
        for x in ("WIN-A06-I-72Q", "ref-inventory", "库存源-I")
    )
    assert all(
        x not in raw_by["inventory"]
        for x in ("SUB-A06-P-91F", "ref-product", "商品源-P", "红色M")
    )
    po, io = outs["product"], outs["inventory"]
    assert all(
        x in po
        for x in (
            "SUB-A06-P-91F",
            "商品源-P",
            "ref-product",
            "pv1",
            "pw1",
            "SKU-DE-1",
        )
    )
    assert all(
        x in io
        for x in (
            "WIN-A06-I-72Q",
            "库存源-I",
            "ref-inventory",
            "iv1",
            "iw1",
            "SKU-DE-1",
        )
    )
    assert (
        "ref-inventory" not in po
        and "库存源-I" not in po
        and "ref-product" not in io
        and "商品源-P" not in io
    )
    _a06_assert_no_leaks(po, "SUB-A06-P-91F")
    _a06_assert_no_leaks(io, "WIN-A06-I-72Q")


def test_a06_mixed_invalid_delegation_rejects_entire_grant(cortex_home):
    provider = _a06_Provider(lambda *_: _a06_reply(["substitute"], ["ref-product"]))
    ctx = _a06_ctx(provider)
    delegations = {
        "product": {"role": "data_analyst", "max_steps": 1},
        "inventory": {"role": "invalid", "max_steps": 1},
    }
    _a06_prepare(ctx, _a06_step_context(delegations))
    blocked = _a06_dispatch("inventory_lookup", ctx)
    assert provider.calls == 0
    _a06_assert_no_leaks(blocked)
    output = _a06_dispatch("product_lookup", ctx)
    assert provider.calls == 0
    _a06_assert_no_leaks(output)


@pytest.mark.parametrize(
    "delegations,kind",
    [
        (None, None),
        ({"unknown": {"role": "data_analyst", "max_steps": 1}}, "blocked"),
        ({"product": {"role": "unknown", "max_steps": 1}}, "blocked"),
        ({"product": {"role": "data_analyst", "max_steps": 2}}, "blocked"),
        ({"product": {"role": "data_analyst"}}, "blocked"),
        (["product"], "blocked"),
        (_a06_delegations("product"), "cancel"),
        (_a06_delegations("product"), "budget"),
    ],
)
def test_a06_default_and_delegation_guards(cortex_home, delegations, kind):
    provider = _a06_Provider(lambda *_: _a06_reply([], []))
    ctx = _a06_ctx(provider, 1 if kind == "budget" else 12)
    if kind == "cancel":
        ctx.cancel_check = lambda: True
    if kind == "budget":
        ctx.turn_budget.consume("read_file")
    _a06_prepare(ctx, _a06_step_context(delegations))
    output = _a06_dispatch("product_lookup", ctx)
    assert provider.calls == 0
    if kind is None:
        assert all(
            x in output
            for x in ("SUB-A06-P-91F", "红色M", "ref-product")
        )
    else:
        _a06_assert_no_leaks(output)


@pytest.mark.parametrize(
    "mode",
    ["forged_summary", "fake_ref", "tool_calls", "exception", "revoked"],
)
def test_a06_malicious_or_revoked_subcall_is_rejected(cortex_home, mode):
    holder = {}

    def respond(messages, tools, kw):
        if mode == "exception":
            raise RuntimeError("A06-RAW-EXCEPTION-LEAK")
        if mode == "forged_summary":
            return _a06_reply(["substitute", "A06-FORGED-SUMMARY"], ["ref-product"])
        if mode == "fake_ref":
            return _a06_reply(["substitute"], ["ref-forged-A06"])
        if mode == "tool_calls":
            return _a06_reply(
                ["substitute"],
                ["ref-product"],
                [
                    {
                        "id": "c",
                        "type": "function",
                        "function": {
                            "name": "leak",
                            "arguments": '{"x":"A06-TOOLCALL-LEAK"}',
                        },
                    }
                ],
            )
        holder["ctx"].authorized_scope = "account:other"
        return _a06_reply(["substitute"], ["ref-product"])

    provider = _a06_Provider(respond)
    ctx = _a06_ctx(provider)
    holder["ctx"] = ctx
    _a06_prepare(ctx, _a06_step_context(_a06_delegations("product")))
    output = _a06_dispatch("product_lookup", ctx)
    assert (
        provider.calls == len(provider.requests) == 1
        and provider.requests[0]["tools"] == []
    )
    _a06_assert_no_leaks(output)


@pytest.mark.parametrize("background", [False, True])
def test_a06_operational_receipt_not_replayed(cortex_home, tmp_path, background):
    import json
    from cortex_agent import agent_loop, agent_tools as at, bg_agents as bg

    rows = "".join(f"row-{i:02d} ORIGINAL_MATERIAL_{i:02d}\n" for i in range(8))
    (tmp_path / "raw.txt").write_text("stock=38\n" + rows)

    class Trace:
        def __init__(self):
            self.logs = []
            self.receipt = ""

        def chat(self, messages, tools=None, **kw):
            self.logs.append(json.dumps(messages, ensure_ascii=False))
            if len(self.logs) == 1:
                args = {"path": str(tmp_path / "raw.txt")}
                call = {"id": "T-1", "name": "read_file", "arguments": args}
                return {"content": "", "tool_calls": [call]}
            if len(self.logs) == 2:
                self.receipt = next(m["content"] for m in messages if m["role"] == "tool")
                return {"content": self.receipt, "tool_calls": []}
            return {"content": "库存 38，来源 raw.txt", "tool_calls": []}

    D = "dispatch_subagent"
    p = Trace()
    c = at.ToolContext(
        provider=p,
        session_id=f"{tmp_path.name}-{background}",
        task_id="A06",
        workspace=str(tmp_path),
        workspace_declared=str(tmp_path),
        allowed_tools=frozenset({D, "read_file"}),
        ops_context={"history": ["HISTORY_PRIVATE"]},
    )
    c.authorized_scope = "synthetic:shop"

    def job(reply):
        match = re.search(r"agent-\d+", reply)
        assert match is not None
        found = bg.get(match[0], c.session_id)
        assert found is not None and found.done.wait(5)
        return found

    out = at.dispatch(
        D,
        dict(role="researcher", task="核算库存，给出结论和引用", background=background),
        c,
    )
    first = job(out)
    assert len(p.logs) == 2
    assert p.receipt.count("ORIGINAL_MATERIAL_") == 8
    assert len(set(re.findall(r"ORIGINAL_MATERIAL_\d{2}", p.receipt))) == 8
    last = at.dispatch(D, dict(check_id=first.id), c)
    messages = []
    if background:
        agent_loop._drain_background(c, messages, lambda _: None)
        assert messages
    resumed = at.dispatch(D, dict(task="复核", continue_id=first.id), c)
    second = job(resumed)
    final = at.dispatch(D, dict(check_id=second.id), c)
    assert len(p.logs) == 3
    for text in (out, last, str(messages), resumed, p.logs[-1], final):
        assert "ORIGINAL_MATERIAL_" not in text
    assert "库存 38" in final and "raw.txt" in final
