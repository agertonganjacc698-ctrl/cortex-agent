"""不挂工具的纯文本轮次（KLIEOP 把 agent 当文本引擎用时走这条）。

以前 `tools or TOOL_SCHEMAS` 把 [] 当假值退回全量工具，等于关不掉：模型会花步数
去查工具（plan_mode 下 MCP 调用还会被拒），中间叙述被逐 token 流成"报告"。
"""
from __future__ import annotations

import json

import pytest

from cortex_agent import agent_loop, service, tool_deferral
from cortex_agent.agent_tools import ToolContext
from tests import test_service_routing as _sr
from tests.test_service_routing import (
    G0_BRIDGE,
    G0_BRIDGES,
    G0_ENTRIES,
    G0_PARAMETERS,
    G0_QUESTIONS,
    _EchoProvider,
)

g0_env = _sr.g0_env


class _Prov:
    def __init__(self):
        self.seen = []

    def chat(self, messages, tools=None, **kw):
        self.seen.append(tools)
        return {"content": "报告正文", "tool_calls": []}

    def stream_chat(self, messages, tools=None, **kw):
        self.seen.append(tools)
        yield {"type": "text", "text": "报告正文"}
        yield {"type": "final", "content": "报告正文", "tool_calls": [], "usage": {}}


def test_empty_tools_list_means_no_tools():
    prov = _Prov()
    out = agent_loop.run_turn(prov, ToolContext(), [{"role": "user", "content": "写报告"}], tools=[])
    assert out == "报告正文"
    assert prov.seen == [[]]                      # 空工具集透传给 provider，不回落全量


def test_empty_tools_list_means_no_tools_streaming():
    prov = _Prov()
    out = agent_loop.run_turn_stream(prov, ToolContext(), [{"role": "user", "content": "写报告"}],
                                     tools=[], render=lambda _t: None)
    assert out["text"] == "报告正文"
    assert prov.seen == [[]]


def test_default_still_gets_the_full_tool_set():
    prov = _Prov()
    agent_loop.run_turn(prov, ToolContext(), [{"role": "user", "content": "hi"}])
    assert prov.seen[0] == agent_loop.TOOL_SCHEMAS


def test_service_payload_flag():
    assert service._tools_for({"use_tools": False}) == []
    assert service._tools_for({"use_tools": True}) is None
    assert service._tools_for({}) is None          # 默认不变：带全量工具


def test_defer_citation_text_suppresses_the_superseded_draft():
    """引证门会让模型带 [K#] 重写整篇；只累加 token 的调用方不 defer 会收到两份。"""
    from cortex_agent.agent_tools import ToolContext

    class _TwoPass:
        def __init__(self):
            self.n = 0

        def stream_chat(self, messages, tools=None, **kw):
            self.n += 1
            text = "初稿正文" if self.n == 1 else "终稿正文 [K1]"
            yield {"type": "text", "text": text}
            yield {"type": "final", "content": text, "tool_calls": [], "usage": {}}

    def run(defer):
        ctx = ToolContext()
        ctx.knowledge_citations = [{"id": "K1", "title": "知识卡"}]
        out, seen = [], _TwoPass()
        res = agent_loop.run_turn_stream(seen, ctx, [{"role": "user", "content": "写报告"}],
                                         tools=[], render=out.append,
                                         defer_citation_text=defer)
        return "".join(out), res["text"]

    streamed_defer, final_defer = run(True)
    assert "初稿正文" not in streamed_defer          # 被压住，不外泄
    assert final_defer in streamed_defer            # 终稿只出一次

    streamed_live, _ = run(False)
    assert "初稿正文" in streamed_live               # 默认（Web 以 final 整体替换）行为不变


@pytest.mark.parametrize("entry", G0_ENTRIES)
@pytest.mark.parametrize("bridge", G0_BRIDGES)
def test_g0_tools_off_zero_for_every_frozen_question(cortex_home, monkeypatch, entry, bridge):
    """M01 冻结判据：禁工具组全题零工具（双入口 × 无桥/授权模拟桥）且无实际分派。"""
    dispatches = []
    original = agent_loop.dispatch_result

    def traced(name, args, ctx):
        dispatches.append(str(name))
        return original(name, args, ctx)

    monkeypatch.setattr(agent_loop, "dispatch_result", traced)
    for q in G0_QUESTIONS:
        provider = _EchoProvider()
        payload = {"message": q["message"], **G0_PARAMETERS, "use_tools": False}
        if bridge == "authorized":
            payload["ops_bridge"] = dict(G0_BRIDGE)
        events = []
        result = (service.chat_run(payload, provider=provider) if entry == "chat_run"
                  else service.chat_stream(payload, lambda e, d: events.append((e, d)),
                                           provider=provider))
        assert result.get("ok") is True, (q["id"], entry, bridge)
        assert provider.calls and provider.calls[0][1] == [], (q["id"], entry, bridge)
        assert dispatches == [], (q["id"], entry, bridge)


def test_g0_tools_switch_only_explicit_false_turns_tools_off(cortex_home):
    """冻结工具开关语义：只有显式 use_tools=False 关闭，其他值按默认（带工具）处理。"""
    assert service._tools_for({"use_tools": False}) == []
    assert service._tools_for({"use_tools": False, "ops_bridge": dict(G0_BRIDGE)}) == []
    for raw in (None, True, 0, 1, "false", "0", "off"):
        assert service._tools_for({"use_tools": raw}) is None


class _ScriptedProvider:
    """仅模拟模型输出；所有工具都走真实 service / agent_loop / 处理器。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self._i = 0
        self.calls = []

    def _record(self, messages, tools):
        self.calls.append(([dict(m) for m in messages],
                           None if tools is None else list(tools)))

    def _reply(self):
        reply = self._replies[min(self._i, len(self._replies) - 1)]
        self._i += 1
        return reply

    def chat(self, messages, tools=None, **kw):
        self._record(messages, tools)
        reply = self._reply()
        return {"content": reply.get("content", ""),
                "tool_calls": list(reply.get("tool_calls") or []), "usage": {}}

    def stream_chat(self, messages, tools=None, **kw):
        self._record(messages, tools)
        reply = self._reply()
        if reply.get("content"):
            yield {"type": "text", "text": reply["content"]}
        yield {"type": "final", "content": reply.get("content", ""),
               "tool_calls": list(reply.get("tool_calls") or []), "usage": {}}


def _call(entry, payload, provider, **kwargs):
    events = []
    result = (service.chat_run(payload, provider=provider, **kwargs) if entry == "chat_run"
              else service.chat_stream(payload, lambda e, d: events.append((e, d)),
                                       provider=provider, **kwargs))
    return result, events


def _names(tools):
    return [str((t.get("function") or {}).get("name") or "") for t in (tools or [])]


def _call_tool(name, arguments=None, call_id="sc14-call"):
    return {"id": call_id, "name": name, "arguments": dict(arguments or {})}


def _tool_texts(messages):
    return [str(m.get("content") or "") for m in messages if m.get("role") != "system"]


@pytest.mark.parametrize("entry", G0_ENTRIES)
def test_sc14_greeting_and_tools_off_force_call_zero_dispatch(cortex_home, g0_env, entry):
    cases = [("你好", {}), ("帮我做账户诊断", {"use_tools": False})]
    for message, extra in cases:
        g0_env["dispatch"].clear()
        provider = _ScriptedProvider([
            {"content": "不应调用工具",
             "tool_calls": [_call_tool("run_account_diagnosis", {})]},
            {"content": "不应到第二轮", "tool_calls": []},
        ])
        payload = {"message": message, **G0_PARAMETERS, "ops_bridge": dict(G0_BRIDGE), **extra}
        result, _ = _call(entry, payload, provider,
                          trusted_tools=frozenset({"tool_search", "run_account_diagnosis"}))
        assert result.get("ok") is True
        assert provider.calls and provider.calls[0][1] == []
        assert len(provider.calls) == 1, (entry, message)
        assert g0_env["dispatch"] == []


@pytest.mark.parametrize("entry", G0_ENTRIES)
def test_sc14_concept_stays_public_readonly_even_with_bridge(cortex_home, g0_env, entry):
    message = next((q["message"] for q in G0_QUESTIONS
                    if service._turn_kind(q["message"]) == "concept"), "什么是ACOS")
    assert service._turn_kind(message) == "concept"
    provider = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("code_search", {"query": "x"})]},
        {"content": "ACOS 是广告花费除以广告销售额。", "tool_calls": []},
    ])
    payload = {"message": message, **G0_PARAMETERS, "ops_bridge": dict(G0_BRIDGE)}
    trusted = frozenset({"tool_search", "web_search", "knowledge_search",
                         "run_account_diagnosis", "code_search",
                         "run_command", "write_file", "klieop_ops_call_tool", "run_image_ocr"})
    result, _ = _call(entry, payload, provider, trusted_tools=trusted)
    assert result.get("ok") is True
    for _, tools in provider.calls:
        assert set(_names(tools)) == {"web_search"}
    assert [d["name"] for d in g0_env["dispatch"]] == ["code_search"]
    assert any("不能用 code_search" in text for text in _tool_texts(provider.calls[-1][0]))


@pytest.mark.parametrize("entry", G0_ENTRIES)
@pytest.mark.parametrize("tool", ["run_account_diagnosis", "code_search"])
def test_sc14_trusted_operational_engineering_discovery(cortex_home, g0_env, entry, tool):
    provider = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("tool_search", {"query": tool})]},
        {"content": "完成", "tool_calls": []},
    ])
    payload = {"message": "帮我做账户诊断", **G0_PARAMETERS, "ops_bridge": dict(G0_BRIDGE)}
    trusted = frozenset({"tool_search", "run_account_diagnosis", "code_search"})
    result, _ = _call(entry, payload, provider, trusted_tools=trusted)
    assert result.get("ok") is True
    assert len(provider.calls) == 2
    assert _names(provider.calls[0][1]) == ["tool_search"]
    second = _names(provider.calls[1][1])
    assert tool in second and "tool_search" in second and "run_image_ocr" not in second
    assert [d["name"] for d in g0_env["dispatch"]] == ["tool_search"]
    schema_dump = json.dumps(provider.calls[0][1], ensure_ascii=False)
    assert "MCP" not in schema_dump and "run_image_ocr" not in schema_dump


@pytest.mark.parametrize("entry", G0_ENTRIES)
def test_sc14_trusted_direct_named_call_without_search(cortex_home, g0_env, entry):
    provider = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("run_account_diagnosis", {})]},
        {"content": "完成", "tool_calls": []},
    ])
    payload = {"message": "帮我做账户诊断", **G0_PARAMETERS, "ops_bridge": dict(G0_BRIDGE)}
    result, _ = _call(entry, payload, provider,
                      trusted_tools=frozenset({"run_account_diagnosis"}))
    assert result.get("ok") is True
    assert _names(provider.calls[0][1]) == ["run_account_diagnosis"]
    assert [d["name"] for d in g0_env["dispatch"]] == ["run_account_diagnosis"]
    assert any("需要 source" in text for text in _tool_texts(provider.calls[-1][0]))


@pytest.mark.parametrize("entry", G0_ENTRIES)
def test_sc14_trusted_direct_code_search_named_call(cortex_home, g0_env, entry):
    provider = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("code_search", {})]},
        {"content": "完成", "tool_calls": []},
    ])
    payload = {"message": "帮我做账户诊断", **G0_PARAMETERS, "ops_bridge": dict(G0_BRIDGE)}
    result, _ = _call(entry, payload, provider, trusted_tools=frozenset({"code_search"}))
    assert result.get("ok") is True
    assert _names(provider.calls[0][1]) == ["code_search"]
    assert [d["name"] for d in g0_env["dispatch"]] == ["code_search"]


@pytest.mark.parametrize("entry", G0_ENTRIES)
def test_sc14_unauthorized_search_and_call_rejected(cortex_home, g0_env, entry):
    provider = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("tool_search", {"query": "run_image_ocr"})]},
        {"content": "", "tool_calls": [_call_tool("run_image_ocr", {"image": "x"})]},
        {"content": "完成", "tool_calls": []},
    ])
    payload = {"message": "帮我做账户诊断", **G0_PARAMETERS,
               "ops_bridge": dict(G0_BRIDGE), "max_steps": 3}
    trusted = frozenset({"tool_search", "run_account_diagnosis"})
    result, _ = _call(entry, payload, provider, trusted_tools=trusted)
    assert result.get("ok") is True
    rounds = [_names(tools) for _, tools in provider.calls]
    assert rounds[0] == ["tool_search"]
    assert all("run_image_ocr" not in names for names in rounds)
    assert all("run_account_diagnosis" not in names for names in rounds)
    assert [d["name"] for d in g0_env["dispatch"]] == ["tool_search", "run_image_ocr"]
    texts = _tool_texts(provider.calls[-1][0])
    assert any("没有匹配的已授权工具" in text for text in texts)
    assert any("不能用 run_image_ocr" in text for text in texts)
    assert "run_image_ocr" not in json.dumps(provider.calls[0][1], ensure_ascii=False)


@pytest.mark.parametrize("entry", G0_ENTRIES)
def test_sc14_tool_search_requires_explicit_authorization(cortex_home, g0_env, entry):
    provider = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("tool_search", {"query": "run_account_diagnosis"})]},
        {"content": "完成", "tool_calls": []},
    ])
    payload = {"message": "帮我做账户诊断", **G0_PARAMETERS, "ops_bridge": dict(G0_BRIDGE)}
    result, _ = _call(entry, payload, provider,
                      trusted_tools=frozenset({"run_account_diagnosis"}))
    assert result.get("ok") is True
    assert _names(provider.calls[0][1]) == ["run_account_diagnosis"]
    assert [d["name"] for d in g0_env["dispatch"]] == ["tool_search"]
    assert any("不能用 tool_search" in text or "不能使用 tool_search" in text
               for text in _tool_texts(provider.calls[-1][0]))


@pytest.mark.parametrize("entry", G0_ENTRIES)
def test_sc14_same_session_greeting_and_revocation_isolated(cortex_home, g0_env, entry):
    session = "sc14-session-isolation"
    base = {**G0_PARAMETERS, "session_id": session, "ops_bridge": dict(G0_BRIDGE)}
    trusted = frozenset({"tool_search", "run_account_diagnosis"})
    p1 = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("tool_search", {"query": "run_account_diagnosis"})]},
        {"content": "完成", "tool_calls": []},
    ])
    r1, _ = _call(entry, {"message": "帮我做账户诊断", **base}, p1,
                  trusted_tools=trusted)
    assert r1.get("ok") is True
    assert "run_account_diagnosis" in _names(p1.calls[1][1])
    assert tool_deferral.remembered(session) == []

    g0_env["dispatch"].clear()
    p2 = _ScriptedProvider([
        {"content": "你好", "tool_calls": [_call_tool("run_account_diagnosis", {})]},
        {"content": "不应到第二轮", "tool_calls": []},
    ])
    r2, _ = _call(entry, {"message": "你好", **base}, p2,
                  trusted_tools=trusted)
    assert r2.get("ok") is True
    assert p2.calls[0][1] == [] and len(p2.calls) == 1
    assert g0_env["dispatch"] == []

    g0_env["dispatch"].clear()
    p3 = _ScriptedProvider([
        {"content": "", "tool_calls": [_call_tool("run_account_diagnosis", {})]},
        {"content": "完成", "tool_calls": []},
    ])
    r3, _ = _call(entry, {"message": "帮我做账户诊断", **base, "asin": "B0OTHER0002"}, p3,
                  trusted_tools=frozenset())
    assert r3.get("ok") is True
    assert p3.calls[0][1] == []
    assert [d["name"] for d in g0_env["dispatch"]] == ["run_account_diagnosis"]
    assert any("不能用 run_account_diagnosis" in text for text in _tool_texts(p3.calls[-1][0]))
    assert tool_deferral.remembered(session) == []


@pytest.mark.parametrize("entry", G0_ENTRIES)
@pytest.mark.parametrize("bad", [frozenset(), frozenset({"mcp__srv__tool"}),
                                 ["tool_search"], {"run_account_diagnosis"}])
def test_sc14_empty_or_invalid_trusted_tools_denied(cortex_home, g0_env, entry, bad):
    provider = _ScriptedProvider([{"content": "完成", "tool_calls": []}])
    payload = {"message": "帮我做账户诊断", **G0_PARAMETERS, "ops_bridge": dict(G0_BRIDGE)}
    result, _ = _call(entry, payload, provider, trusted_tools=bad)
    assert result.get("ok") is True
    assert provider.calls[0][1] == []
    assert g0_env["dispatch"] == []


@pytest.mark.parametrize("entry", G0_ENTRIES)
@pytest.mark.parametrize("mode", ["greeting", "disabled"])
def test_sc14_step_greeting_and_disabled_force_call_zero_leak(g0_env, entry, mode):
    from tests import test_task_scope as q
    provider = q._StepProvider("inventory_lookup")
    payload = dict(q._STEP_PAYLOAD, auto_skill=False)
    if mode == "greeting":
        payload["message"] = "你好"
    else:
        payload["use_tools"] = False
    g0_env["dispatch"].clear()
    result, _ = _call(entry, payload, provider,
                      authorized_scope=q._SCOPE,
                      step_context=q._step_context(),
                      trusted_tools=frozenset({"inventory_lookup"}))
    assert result.get("ok") is True
    assert provider.seen
    assert all(not q._tool_names(c) for c in provider.seen), (entry, mode)
    texts = "\n".join(q._message_text(c) for c in provider.seen)
    assert "30D-MARK" not in texts, (entry, mode)
    assert g0_env["dispatch"] == [], (entry, mode)
