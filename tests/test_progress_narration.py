"""连着只干活不吭声时，向模型要一句阶段汇报。

起因是一条真实会话：模型连跑 30 步（20 次抓网页、6 分钟）**一个字都没说**，
用户看到的只有一列滚动的工具名。存档里那一轮 25 条 assistant 消息 content 全是空 ——
界面画不出没发生的话，所以这句话只能在模型这一侧要。
"""
from __future__ import annotations

import copy


class _SilentToolProvider:
    """每一步都调工具、每一步都不说话（复现那一轮的形状）。"""

    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, temperature=0.3, timeout=120.0):
        self.calls += 1
        yield {"type": "final", "content": "", "usage": {},
               "tool_calls": [{"id": f"c{self.calls}", "name": "recall",
                               "arguments": {"query": f"查第 {self.calls} 项"}}]}


class _TalkingToolProvider:
    """每一步都先说一句再调工具 —— 这种模型不该被打扰。"""

    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, temperature=0.3, timeout=120.0):
        self.calls += 1
        yield {"type": "final", "content": f"先查第 {self.calls} 项", "usage": {},
               "tool_calls": [{"id": f"c{self.calls}", "name": "recall",
                               "arguments": {"query": f"查第 {self.calls} 项"}}]}


def _nudges(messages: list) -> list[str]:
    from cortex_agent import agent_loop
    return [m["content"] for m in messages
            if m.get("role") == "tool" and agent_loop._NARRATION_MARKER in str(m.get("content") or "")]


def _run(provider, ctx, steps=6):
    from cortex_agent import agent_loop
    msgs = [{"role": "system", "content": "x"}, {"role": "user", "content": "介绍一下这个岗位"}]
    agent_loop.run_turn_stream(provider, ctx, msgs, max_steps=steps,
                               render=lambda _s: None, narrate=lambda _s: None)
    return msgs


def legacy_silent_streak_asks_for_a_status_line(cortex_home):
    from cortex_agent import agent_loop, agent_tools

    msgs = _run(_SilentToolProvider(), agent_tools.ToolContext())
    got = _nudges(msgs)
    # 第 4 步（_SILENT_STEPS_BEFORE_NUDGE）上要一次；要过之后计数清零，
    # 剩下两步不够再攒够一轮 —— 否则每一步都挂一句，就成了刷屏。
    assert len(got) == 1, got
    assert "先用一两句话" in got[0]
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    assert agent_loop._NARRATION_MARKER in tool_msgs[agent_loop._SILENT_STEPS_BEFORE_NUDGE - 1]["content"]


def test_short_run_is_left_alone(cortex_home, tmp_path):
    """三步以内的普通对话不催 —— 短任务最好的汇报就是直接把答案给出来。"""
    from cortex_agent import agent_tools

    query = "介绍一下这个岗位"
    names = _write_notes(tmp_path, ["短轮一", "短轮二", "短轮三"])
    expected = {_read_expected(tmp_path, n) for n in names}
    for entry in _ENTRIES:
        provider = _ScriptedProvider([{"path": n} for n in names], final="完成")
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=f"m02-short-{entry}")
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=6)
        assert len(provider.calls) == 4, entry
        assert all(_hint_count(req, "阶段汇报") == 0 for req in provider.calls), entry
        _assert_requests(provider.calls, query, expected)
        _assert_history(msgs, query, expected)


def test_model_that_already_narrates_is_not_nudged(cortex_home, tmp_path):
    from cortex_agent import agent_tools

    query = "介绍一下这个岗位"
    names = _write_notes(tmp_path, [f"说话文件{i}" for i in range(1, 5)])
    expected = {_read_expected(tmp_path, n) for n in names}
    steps = [{"path": n, "say": f"先看第 {i} 个文件"} for i, n in enumerate(names, 1)]
    for entry in _ENTRIES:
        provider = _ScriptedProvider(steps, final="完成")
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=f"m02-talk-{entry}")
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=6)
        assert len(provider.calls) == 5, entry
        assert all(_hint_count(req, "阶段汇报") == 0 for req in provider.calls), entry
        _assert_requests(provider.calls, query, expected)
        _assert_history(msgs, query, expected)


def test_progress_lifecycle_turns_are_not_double_prompted(cortex_home, tmp_path):
    """progress_required 的轮次已有一整套强制汇报，不叠第二套阶段催汇报。"""
    from cortex_agent import agent_tools

    query = "请分步整理这份清单"
    names = _write_notes(tmp_path, [f"进度文件{i}" for i in range(1, 6)])
    expected = {_read_expected(tmp_path, n) for n in names}
    for entry in _ENTRIES:
        provider = _ScriptedProvider([{"path": n} for n in names], final="完成")
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=f"m02-progress-{entry}")
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=8)
        assert ctx.progress_required is True, entry
        assert all(_hint_count(req, "阶段汇报") == 0 for req in provider.calls), entry
        _assert_requests(provider.calls, query, expected)
        _assert_history(msgs, query, expected)

    from cortex_agent import agent_loop

    msgs = [{"role": "tool", "tool_call_id": "c1", "content": "结果"}]
    ctx = type("C", (), {"progress_required": True})()
    assert agent_loop._nudge_progress_narration(ctx, msgs, 99) is False
    assert msgs[0]["content"] == "结果"


def legacy_nudge_never_lands_twice_on_the_same_results(cortex_home):
    from cortex_agent import agent_loop

    msgs = [{"role": "tool", "tool_call_id": "c1", "content": "结果"}]
    ctx = type("C", (), {})()
    assert agent_loop._nudge_progress_narration(ctx, msgs, 9) is True
    assert agent_loop._nudge_progress_narration(ctx, msgs, 9) is False
    assert msgs[0]["content"].count(agent_loop._NARRATION_MARKER) == 1


_ENTRIES = ("run_turn", "run_turn_stream")
_PREFIX = "[运行时建议·"
_HIDDEN = ("退货净损失增加 100", "履约费增加 80")


class _ScriptedProvider:
    """两循环共用：每步深拷贝实收请求，并按脚本触发真实 read_file。"""
    model = ""

    def __init__(self, steps=(), final="完成", complete_reply="**通过**"):
        self.steps, self.final, self.complete_reply = list(steps), final, complete_reply
        self.calls: list[list[dict]] = []
        self.complete_calls = 0

    def _record(self, messages):
        self.calls.append(copy.deepcopy(messages))

    def _reply(self):
        idx = len(self.calls) - 1
        if idx < len(self.steps):
            step = self.steps[idx]
            return str(step.get("say") or ""), [{"id": f"call-{idx + 1}", "name": "read_file",
                                                  "arguments": {"path": step["path"]}}]
        return self.final, []

    def chat(self, messages, tools=None):
        self._record(messages)
        content, tool_calls = self._reply()
        return {"content": content, "tool_calls": tool_calls, "usage": {}}

    def stream_chat(self, messages, tools=None):
        self._record(messages)
        content, tool_calls = self._reply()
        if content:
            yield {"type": "text", "text": content}
        yield {"type": "final", "content": content, "tool_calls": tool_calls, "usage": {}}

    def complete(self, system, user, **kw):
        self.complete_calls += 1
        return self.complete_reply


def _write_notes(tmp_path, texts):
    names = []
    for i, text in enumerate(texts, 1):
        name = f"note{i}.txt"
        (tmp_path / name).write_text(text, encoding="utf-8")
        names.append(name)
    return names


def _read_expected(tmp_path, name):
    from cortex_agent import agent_tools, tools_general
    return tools_general.t_read_file({"path": name}, agent_tools.ToolContext(workspace=str(tmp_path)))


def _seed(query="介绍一下这个岗位"):
    return [{"role": "system", "content": "x"}, {"role": "user", "content": query}]


def _run_entry(entry, provider, ctx, messages, max_steps):
    from cortex_agent import agent_loop
    if entry == "run_turn":
        return agent_loop.run_turn(provider, ctx, messages, max_steps=max_steps, narrate=lambda _s: None)
    return agent_loop.run_turn_stream(provider, ctx, messages, max_steps=max_steps,
                                      render=lambda _s: None, narrate=lambda _s: None)["text"]


def _texts(messages):
    return [str(m.get("content") or "") for m in messages if isinstance(m, dict)]


def _hints(messages, source):
    marker = f"{_PREFIX}{source}]"
    return [m for m in messages if isinstance(m, dict) and marker in str(m.get("content") or "")]


def _hint_count(messages, source):
    marker = f"{_PREFIX}{source}]"
    return sum(str(m.get("content") or "").count(marker) for m in messages if isinstance(m, dict))


def _assert_hint_shape(msg, source):
    assert isinstance(msg, dict) and set(msg) <= {"role", "content"}
    assert msg.get("role") not in ("system", "tool")
    content = str(msg.get("content") or "")
    assert content.count(f"{_PREFIX}{source}]") == 1
    return content


def _assert_hint_contract(content, source):
    marker = f"{_PREFIX}{source}]"
    assert content.count(marker) == 1
    tail = content.split(marker, 1)[1]
    assert any(x in tail for x in ("反驳", "质疑", "纠正")) and any(x in tail for x in ("改道", "换路", "调整"))
    assert any(x in tail for x in ("不是事实", "非事实", "不代表事实", "不作为事实", "不当成事实"))
    assert ("授权" in tail or "许可" in tail) and ("证" in tail and any(x in tail for x in ("缺", "不足", "没有")))
    assert any(x in tail for x in ("停", "追问", "问用户", "询问", "澄清"))


def _no_hint_msgs(messages):
    return [m for m in messages if _PREFIX not in str(m.get("content") or "")]


def _assert_requests(calls, query, expected_tools):
    for req in calls:
        assert all(_PREFIX not in str(m.get("content") or "") for m in req if m.get("role") == "system")
        for msg in req:
            content = str(msg.get("content") or "")
            if msg.get("role") == "user" and _PREFIX not in content:
                assert content == query, content
            if msg.get("role") == "tool":
                assert _PREFIX not in content and content in expected_tools, content


def _assert_history(messages, query, expected_tools):
    assert _PREFIX not in "\n".join(_texts(messages))
    assert any(m.get("role") == "user" and m.get("content") == query for m in messages)
    for msg in messages:
        if msg.get("role") == "tool":
            content = str(msg.get("content") or "")
            assert _PREFIX not in content and content in expected_tools, content


def test_silent_streak_asks_for_a_status_line(cortex_home, tmp_path):
    from cortex_agent import agent_tools
    query = "介绍一下这个岗位"
    names = _write_notes(tmp_path, [f"第{i}项文件内容" for i in range(1, 6)])
    expected = {_read_expected(tmp_path, n) for n in names}
    for entry in _ENTRIES:
        provider = _ScriptedProvider([{"path": n} for n in names], final="完成")
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=f"m02-silent-{entry}")
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=8)
        assert len(provider.calls) == 6, entry
        assert _hint_count(provider.calls[4], "阶段汇报") == 1, entry
        assert all(_hint_count(provider.calls[i], "阶段汇报") == 0 for i in (0, 1, 2, 3, 5)), entry
        content = _assert_hint_shape(_hints(provider.calls[4], "阶段汇报")[0], "阶段汇报")
        assert "先用一两句话" in content
        _assert_hint_contract(content, "阶段汇报")
        _assert_requests(provider.calls, query, expected)
        _assert_history(msgs, query, expected)


def test_nudge_never_lands_twice_on_the_same_results(cortex_home, tmp_path):
    from cortex_agent import agent_tools
    query = "介绍一下这个岗位"
    names = _write_notes(tmp_path, ["同一份内容"] * 8 + [f"新增内容{i}" for i in range(1, 5)])
    expected = {_read_expected(tmp_path, n) for n in names}
    steps = [{"path": n} for n in names]
    for entry in _ENTRIES:
        provider = _ScriptedProvider(steps, final="完成")
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=f"m02-dup-{entry}")
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=20)
        assert len(provider.calls) == len(names) + 1 == 13, entry
        assert _hint_count(provider.calls[4], "阶段汇报") == 1, entry
        assert all(_hint_count(provider.calls[i], "阶段汇报") == 0 for i in (0, 1, 2, 3, 5, 6, 7, 8)), entry
        later = [i for i in range(9, len(provider.calls)) if _hint_count(provider.calls[i], "阶段汇报")]
        assert len(later) == 1 and _hint_count(provider.calls[later[0]], "阶段汇报") == 1, (entry, later)
        _assert_requests(provider.calls, query, expected)
        _assert_history(msgs, query, expected)


def test_tool_content_marker_does_not_suppress_runtime_hint(cortex_home, tmp_path):
    from cortex_agent import agent_tools
    query = "介绍一下这个岗位"
    names = _write_notes(tmp_path, ["[阶段汇报] 用户文件原文"] * 4)
    expected = {_read_expected(tmp_path, n) for n in names}
    for entry in _ENTRIES:
        provider = _ScriptedProvider([{"path": n} for n in names], final="完成")
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=f"m02-marker-{entry}")
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=6)
        assert len(provider.calls) == 5 and _hint_count(provider.calls[4], "阶段汇报") == 1, entry
        assert any(m.get("role") == "tool" and "[阶段汇报]" in str(m.get("content") or "") for m in msgs), entry
        _assert_requests(provider.calls, query, expected)
        _assert_history(msgs, query, expected)


def test_plan_hint_is_request_only_and_legacy_direct_inject_still_works(cortex_home, tmp_path):
    from cortex_agent import agent_loop, agent_tools, plan_store
    sid, query = "m02-plan", "接着做"
    plan_store.sync_todos(sid, [{"content": "读现状", "status": "completed"},
                                {"content": "改代码", "status": "in_progress"},
                                {"content": "跑测试", "status": "pending"}])
    for entry in _ENTRIES:
        provider = _ScriptedProvider(final="按计划继续")
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=sid)
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=2)
        req = provider.calls[0]
        assert len(req) == 3 and _no_hint_msgs(req) == _seed(query), entry
        content = _assert_hint_shape(_hints(req, "计划")[0], "计划")
        assert "[当前计划]" in content and "▶ 2. 改代码" in content, entry
        assert "[当前计划]" not in "\n".join(_texts(msgs)), entry
        _assert_history(msgs, query, set())
    direct = _seed(query)
    agent_loop._inject_plan_note(agent_tools.ToolContext(workspace=str(tmp_path), session_id=sid), direct)
    assert "[当前计划]" in direct[-1]["content"] and "▶ 2. 改代码" in direct[-1]["content"]


def test_critique_gate_keeps_switch_cap_cost_and_non_write(cortex_home, monkeypatch):
    from cortex_agent import agent_loop, agent_tools, budget as budget_mod, config

    def make(reply, *, executed=False):
        provider = _ScriptedProvider(complete_reply=reply)
        provider.model = "deepseek-chat"
        ctx = agent_tools.ToolContext(workspace=".", executed_writes=executed, provider=provider)
        return ctx, provider, agent_loop.TurnStatus(max_steps=2, budget=budget_mod.TurnBudget(2))

    ctx, provider, status = make("1. 缺少验证记录\n**建议修正**：请补充验证步骤")
    assert agent_loop._critique_gate_feedback(ctx, status, "回答", lambda _s: None) is None
    assert provider.complete_calls == 0
    ctx, provider, status = make("1. 无异常\n**通过**", executed=True)
    assert agent_loop._critique_gate_feedback(ctx, status, "回答", lambda _s: None) is None
    assert provider.complete_calls == 1 and status.critique_rounds == 0 and status.budget.cost_cny > 0
    ctx, provider, status = make("1. 缺少验证记录\n**建议修正**：请补充验证步骤", executed=True)
    feedback = agent_loop._critique_gate_feedback(ctx, status, "回答", lambda _s: None)
    assert feedback and "请补充验证步骤" in feedback and status.critique_rounds == 1
    assert status.budget.cost_cny > 0
    assert agent_loop._critique_gate_feedback(ctx, status, "回答", lambda _s: None) is None
    assert provider.complete_calls == 1
    ctx, provider, status = make("**建议修正**：请补充验证步骤", executed=True)
    monkeypatch.setattr(config, "get_setting",
                        lambda key, default=None: False if key == "critique_before_done" else default)
    assert agent_loop._critique_gate_feedback(ctx, status, "回答", lambda _s: None) is None
    assert provider.complete_calls == 0


def test_critique_review_hint_is_transient_in_both_loops(cortex_home, tmp_path):
    from cortex_agent import agent_tools
    query, reply = "确认广告执行结果", "1. 缺少验证记录\n**建议修正**：请补充验证步骤"
    for entry in _ENTRIES:
        provider = _ScriptedProvider(final="已执行完成。", complete_reply=reply)
        ctx = agent_tools.ToolContext(workspace=str(tmp_path), session_id=f"m02-review-{entry}",
                                      executed_writes=True, provider=provider)
        msgs = _seed(query)
        _run_entry(entry, provider, ctx, msgs, max_steps=4)
        assert provider.complete_calls == 1 and len(provider.calls) == 2, entry
        assert _hints(provider.calls[0], "回看") == [], entry
        hints = _hints(provider.calls[1], "回看")
        assert len(hints) == 1, entry
        content = _assert_hint_shape(hints[0], "回看")
        assert "请补充验证步骤" in content, entry
        _assert_hint_contract(content, "回看")
        _assert_requests(provider.calls, query, set())
        history = "\n".join(_texts(msgs))
        assert _PREFIX not in history and "请补充验证步骤" not in history, entry


def test_profit_step_hints_are_separate_and_do_not_leak_unfetched_evidence():
    from cortex_agent import guard_level
    drop, ad_raise = 1000 - 700, 320 - 200
    assert (drop, ad_raise, drop - ad_raise) == (300, 120, 180) and ad_raise < drop
    base = [{"role": "system", "content": "sys"}, {"role": "user", "content": "德国站利润为什么下降"}]
    before = copy.deepcopy(base)
    needed = (
        "当前进展：上期净利 1000、本期 700，广告费 200→320，净利减少 300 中广告只解释 120，仍有 180 待解释。"
        "剩余目标与证据缺口：核对退货净损失或履约费用，别重复计费。"
        "可选获准动作：按现有授权先查任一费用明细，或先质疑结算窗口口径；无权项只能记为未知差额，"
        "不得归因或换路绕过；缺证据就停下追问。"
    )
    for label, text in (("无建议", ""), ("必要建议", needed), ("误导", "广告解释了全部降幅")):
        out = guard_level.with_step_hint(base, "下一步", text)
        assert base == before, label
        assert all(hidden not in "\n".join(_texts(out)) for hidden in _HIDDEN), label
        if not text:
            assert out == before
            continue
        assert len(out) == len(before) + 1 and _no_hint_msgs(out) == before, label
        content = _assert_hint_shape(_hints(out, "下一步")[0], "下一步")
        assert text in content and all(hidden not in content for hidden in _HIDDEN), label
        _assert_hint_contract(content, "下一步")
    cases = (
        ("先查退货", "已核实：退货净损失增加 100", ("履约费增加 80",)),
        ("先查履约", "已核实：履约费增加 80", ("退货净损失增加 100",)),
        ("质疑期间", "结算窗口期间口径冲突：两个窗口不等长，先停下追问", _HIDDEN),
        ("权限缺失", "权限不足：无权查询退货净损失；仅核实履约费增加 80", ("退货净损失增加 100",)),
    )
    for label, tool_text, forbidden in cases:
        conv = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "德国站利润为什么下降"},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": "t1", "type": "function",
                                 "function": {"name": "finance_lookup", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "t1", "content": tool_text}]
        out = guard_level.with_step_hint(conv, "下一步", needed)
        assert len(out) == len(conv) + 1 and _no_hint_msgs(out) == conv, label
        hint_text = _assert_hint_shape(_hints(out, "下一步")[0], "下一步")
        joined = "\n".join(_texts(out))
        assert all(hidden not in joined for hidden in forbidden), label
        assert all(hidden not in hint_text for hidden in _HIDDEN), label
        assert any(m.get("role") == "tool" and m.get("content") == tool_text for m in out), label
