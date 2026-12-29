"""Mid-turn auto-compaction guard (overflow protection at step boundaries)."""
from __future__ import annotations

from cortex_agent import agent_loop, config, context


class FakeProvider:
    def complete(self, system, user, **kw):
        return "SUMMARY: kept the key facts"


def test_estimate_tokens_rough():
    # CJK/其它分开计：300 英文字符 ≈ 79 tok，300 汉字 ≈ 225 tok（旧 chars//3 对中文低估近半）
    assert 70 <= context.estimate_tokens([{"role": "user", "content": "x" * 300}]) <= 90
    assert 200 <= context.estimate_tokens([{"role": "user", "content": "中" * 300}]) <= 250


def test_hard_ceiling_triggers_even_with_auto_compact_off(monkeypatch):
    monkeypatch.setattr(config, "get_setting",
                        lambda k, d=None: {"compact_hard_ceiling_tokens": 50, "auto_compact": False}.get(k, d))
    assert context.should_compact_midturn(100) is True   # over ceiling -> protect
    assert context.should_compact_midturn(10) is False    # under ceiling, auto off


def test_maybe_compact_replaces_in_place(monkeypatch):
    monkeypatch.setattr(config, "get_setting",
                        lambda k, d=None: {"compact_hard_ceiling_tokens": 10}.get(k, d))
    messages = [
        # 每条 2200 字符（合计 ≈2300 tok）：自动压缩这条路上有 `worth_compacting` 闸，
        # 可压段不足 MIN_COMPACTIBLE_TOKENS 就不跑。别把它缩回去 —— 缩了这个用例测的
        # 就不是压缩，而是那道闸。
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u" * 2200},
        {"role": "assistant", "content": "a" * 2200},
        {"role": "user", "content": "b" * 2200},
        {"role": "assistant", "content": "c" * 2200},
    ]
    agent_loop._maybe_compact(messages, FakeProvider(), step_idx=1, narrate=lambda s: None)
    assert messages[0]["role"] == "system"            # system preserved
    assert len(messages) == 3                          # system + summary + ack
    assert any("摘要" in (m.get("content") or "") for m in messages)
    # no orphaned tool pairing left behind
    assert not any(m.get("tool_calls") for m in messages)


def test_maybe_compact_skips_first_step():
    messages = [{"role": "user", "content": "x" * 999999}]
    before = [dict(m) for m in messages]
    agent_loop._maybe_compact(messages, FakeProvider(), step_idx=0, narrate=lambda s: None)
    assert messages == before


# ── 阈值低于 system 提示词时的"反复空压" ──────────────────────────────────
class CountingProvider:
    def __init__(self):
        self.calls = 0

    def complete(self, system, user, **kw):
        self.calls += 1
        return "SUMMARY"


def _tiny_threshold(monkeypatch):
    """把 compact_at_tokens 调到比 system 提示词还低 —— 小上下文模型上真实会发生。"""
    monkeypatch.setattr(config, "get_setting",
                        lambda k, d=None: {"compact_at_tokens": 100, "auto_compact": True,
                                           "compact_hard_ceiling_tokens": 10_000_000}.get(k, d))


def _msgs():
    # system 一条就 5000 字符（≈1300 tok），历史很短 —— 压缩动不了 system，
    # 于是用量永远在 100 tok 的阈值之上。
    return [{"role": "system", "content": "S" * 5000},
            {"role": "user", "content": "u" * 40},
            {"role": "assistant", "content": "a" * 40},
            {"role": "user", "content": "b" * 40},
            {"role": "assistant", "content": "c" * 40}]


def test_threshold_below_system_prompt_does_not_burn_calls(monkeypatch):
    """回归：阈值压在 system 之下时，每一步都判定"该压"、每一步都白压。"""
    _tiny_threshold(monkeypatch)
    messages = _msgs()
    before = [dict(m) for m in messages]
    provider = CountingProvider()
    assert context.should_compact_midturn(context.estimate_tokens(messages)) is True   # 阈值确实到了
    assert context.worth_compacting(messages) is False                                  # 但压不动
    for step in range(1, 6):
        agent_loop._maybe_compact(messages, provider, step_idx=step, narrate=lambda s: None)
    assert provider.calls == 0        # 一次摘要调用都不该发生
    assert messages == before          # 历史一个字都没动


def test_unsatisfiable_threshold_is_reported_once(monkeypatch):
    """默不作声地忽略用户设的阈值，比压错更难查 —— 但也只说一次。"""
    _tiny_threshold(monkeypatch)
    said = []
    status = agent_loop.TurnStatus(max_steps=10)
    for step in range(1, 5):
        agent_loop._maybe_compact(_msgs(), CountingProvider(), step_idx=step,
                                  narrate=said.append, status=status)
    assert len(said) == 1
    assert "compact_at_tokens" in said[0]


def test_manual_compact_is_not_gated(monkeypatch):
    """闸只管自动压缩。用户手敲 /compact 就是明确要求，短历史也照压。"""
    _tiny_threshold(monkeypatch)
    provider = CountingProvider()
    new, summary = context.compact(_msgs(), provider)
    assert provider.calls == 1 and summary == "SUMMARY"
    assert len(new) == 3               # system + 摘要 + 确认


def test_worth_compacting_says_yes_when_history_is_real(monkeypatch):
    _tiny_threshold(monkeypatch)
    messages = [{"role": "system", "content": "S" * 5000}] + [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 3000} for i in range(4)]
    assert context.worth_compacting(messages) is True


class _A05StepCtx:
    pass


def _a05_schema(name):
    return {"type": "function",
            "function": {"name": name, "description": name, "parameters": {}}}


def _a05_names(tools):
    out = []
    for s in tools:
        fn = s.get("function") if isinstance(s, dict) else None
        out.append((fn or {}).get("name") if isinstance(fn, dict) else s.get("name"))
    return out


def _a05_step_ctx(**overrides):
    ctx = _A05StepCtx()
    ctx.step_mode = True
    ctx.step_authorized = True
    ctx.step_scope = "store"
    ctx.authorized_scope = "store"
    ctx.step_marketplace = "DE"
    ctx.step_sku = "SKU-1"
    ctx.step_auth_version = "v1"
    ctx.step_roles = {"inventory", "product", "finance"}
    ctx.step_selected = {"inventory", "product", "finance"}
    ctx.step_needs = {"inventory", "product", "finance"}
    ctx.step_catalog_duties = {"inventory", "product", "finance"}
    ctx.step_mounted = {"inventory_lookup", "product_lookup", "finance_calculate"}
    ctx.allowed_tools = {"inventory_lookup", "product_lookup", "finance_calculate"}
    ctx.step_use_tools = True
    ctx.step_sources = {
        "inventory": {"source": "inventory", "window": "30d", "version": "v1",
                      "ref": "ref-1", "status": "ok", "fields": ["available"]},
        "product": {"source": "product", "window": "30d", "version": "v1",
                    "ref": "ref-1", "status": "ok", "fields": ["title"]},
        "finance": {"source": "finance", "window": "30d", "version": "v1",
                    "ref": "ref-1", "status": "ok", "fields": ["unit_profit"]},
    }
    ctx.persisted_user_message = "查一下"
    ctx.live_tools = None
    for k, v in overrides.items():
        setattr(ctx, k, v)
    return ctx


def _a05_step_user():
    return ("查一下\n\n[本步状态 / 预算]\nmarketplace: DE\nSKU: SKU-1\n"
            "auth_version: v1\nroles: inventory, product, finance\n"
            "selected: inventory, product, finance\nneeds: inventory, product, finance\n"
            "mounted: inventory_lookup, product_lookup, finance_calculate\n"
            "只读约束: true\n步数上限: 3\n\n"
            "[获准能力与来源用途摘要（目录不是证据）]\n"
            "- 职责 inventory | 能力 inventory_lookup | 用途 查库存 | 来源 inventory\n")


def _a05_result(source="inventory", status="ok", sku="SKU-1", version="v1", ref="ref-1"):
    return (f"source: {source}\nwindow: 30d\nversion: {version}\nref: {ref}\n"
            f"SKU: {sku}\nstatus: {status}\nfield: value=1")


def test_a05_prepare_keeps_three_duties_and_catalog_without_mutating():
    ctx = _a05_step_ctx()
    tools = [_a05_schema(n) for n in ("inventory_lookup", "product_lookup", "finance_calculate",
                                      "tool_search")]
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": _a05_step_user()}]
    before = [dict(m) for m in messages]
    req_messages, req_tools, _ = context.prepare_request(ctx, messages, tools, step_idx=0)
    assert _a05_names(req_tools) == ["inventory_lookup", "product_lookup", "finance_calculate"]
    assert req_tools is not tools
    assert "[获准能力与来源用途摘要（目录不是证据）]" in req_messages[-1]["content"]
    assert "marketplace: DE" in req_messages[-1]["content"]
    assert messages == before and req_messages is not messages


def test_a05_prepare_empty_selection_keeps_catalog_but_no_tools():
    ctx = _a05_step_ctx(step_selected=set(), step_needs=set(), step_mounted=set())
    tools = [_a05_schema(n) for n in ("inventory_lookup", "product_lookup", "finance_calculate")]
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": _a05_step_user()}]
    req_messages, req_tools, _ = context.prepare_request(ctx, messages, tools, step_idx=0)
    assert req_tools == []
    assert "目录不是证据" in req_messages[-1]["content"]
    assert "marketplace: DE" in req_messages[-1]["content"]


def test_a05_prepare_prunes_completed_keeps_failed_and_evidence():
    ctx = _a05_step_ctx()
    tools = [_a05_schema(n) for n in ("inventory_lookup", "product_lookup", "finance_calculate")]
    base = [{"role": "system", "content": "sys"}, {"role": "user", "content": _a05_step_user()}]
    failed_call = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c-fail", "type": "function", "function": {
            "name": "inventory_lookup", "arguments": "{}"}}]}
    failed_msg = {"role": "tool", "tool_call_id": "c-fail",
                  "content": _a05_result(status="failed")}
    req_m, req_t, _ = context.prepare_request(
        ctx, base + [failed_call, failed_msg], tools, step_idx=1)
    assert "inventory_lookup" in _a05_names(req_t)
    assert any(m.get("role") == "tool" and "status: failed" in str(m.get("content"))
               for m in req_m)
    ok_call = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c-ok", "type": "function", "function": {
            "name": "inventory_lookup", "arguments": "{}"}}]}
    ok_msg = {"role": "tool", "tool_call_id": "c-ok", "content": _a05_result(status="empty")}
    req_m2, req_t2, _ = context.prepare_request(
        ctx, base + [ok_call, ok_msg], tools, step_idx=1)
    assert _a05_names(req_t2) == ["product_lookup", "finance_calculate"]
    assert any("status: empty" in str(m.get("content")) for m in req_m2)


def test_a05_prepare_drops_old_domain_and_keeps_pairing():
    ctx = _a05_step_ctx()
    tools = [_a05_schema(n) for n in ("inventory_lookup", "product_lookup", "finance_calculate")]
    old_user = ("旧问题\n[本步状态 / 预算]\nmarketplace: US\nSKU: OLD\nauth_version: v0\n")
    old_call = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "old", "type": "function", "function": {
            "name": "finance_calculate", "arguments": "{}"}}]}
    old_tool = {"role": "tool", "tool_call_id": "old",
                "content": _a05_result(source="finance", sku="OLD", version="v0")}
    cur_call = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "new", "type": "function", "function": {
            "name": "product_lookup", "arguments": "{}"}}]}
    cur_tool = {"role": "tool", "tool_call_id": "new",
                "content": _a05_result(source="product")}
    bad_call = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "sub", "type": "function", "function": {
            "name": "spawn_subagent", "arguments": "{}"}}]}
    bad_tool = {"role": "tool", "tool_call_id": "sub", "content": "old subagent"}
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": old_user}, old_call, old_tool,
                {"role": "user", "content": _a05_step_user()},
                cur_call, cur_tool, bad_call, bad_tool]
    req_m, req_t, _ = context.prepare_request(ctx, messages, tools, step_idx=1)
    blob = "\n".join(str(m.get("content") or "") for m in req_m)
    assert "marketplace: US" not in blob and "OLD" not in blob and "spawn_subagent" not in blob
    kept_call_ids = {tc["id"] for m in req_m if m.get("role") == "assistant"
                     for tc in (m.get("tool_calls") or [])}
    kept_tool_ids = {m.get("tool_call_id") for m in req_m if m.get("role") == "tool"}
    assert kept_call_ids == kept_tool_ids == {"new"}
    assert _a05_names(req_t) == ["inventory_lookup", "finance_calculate"]


def test_a05_guard_blocks_stale_identity_and_unoffered_tool():
    from cortex_agent import providers
    ctx = _a05_step_ctx()
    tools = [_a05_schema(n) for n in ("inventory_lookup", "product_lookup", "finance_calculate")]
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": _a05_step_user()}]
    _, _, state = context.prepare_request(ctx, messages, tools, step_idx=0)
    ctx.step_auth_version = "v2"
    try:
        context.guard_step_dispatch(ctx, state, [
            {"id": "1", "name": "inventory_lookup", "arguments": {}}])
        raise AssertionError("stale identity dispatched")
    except providers.LLMError:
        pass
    ctx2 = _a05_step_ctx()
    _, _, state2 = context.prepare_request(ctx2, messages, tools, step_idx=0)
    try:
        context.guard_step_dispatch(ctx2, state2, [
            {"id": "2", "name": "spawn_subagent", "arguments": {}}])
        raise AssertionError("unoffered tool dispatched")
    except providers.LLMError:
        pass


def test_a05_normal_prepare_copy_and_tool_search_append_visible_next_step():
    ctx = _A05StepCtx()
    ctx.step_mode = False
    ctx.live_tools = [_a05_schema("tool_search")]
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "你好"}]
    before = [dict(m) for m in messages]
    req_m1, req_t1, _ = context.prepare_request(ctx, messages, ctx.live_tools, step_idx=0)
    assert _a05_names(req_t1) == ["tool_search"] and req_t1 is not ctx.live_tools
    ctx.live_tools.append(_a05_schema("found_tool"))
    req_m2, req_t2, _ = context.prepare_request(ctx, messages, ctx.live_tools, step_idx=1)
    assert _a05_names(req_t2) == ["tool_search", "found_tool"]
    assert "found_tool" not in _a05_names(req_t1)
    assert messages == before and req_m1 is not messages


def test_a05_hard_limit_trims_secondary_keeps_pending_and_stops_when_impossible():
    from cortex_agent import providers
    ctx = _A05StepCtx()
    ctx.step_mode = False
    limit = context.hard_request_limit()
    pending = ('{"write_state":"unknown","intent_id":"intent-123",'
               '"idempotency_key":"idem-9","requires_recheck":true,"note":"禁止重发"}')
    huge = "x" * int(limit * 3.8 * 2)
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "原话"},
                {"role": "assistant", "content": pending},
                {"role": "assistant", "content": huge}]
    req_m, _, _ = context.prepare_request(ctx, messages, [], step_idx=0)
    blob = "\n".join(str(m.get("content") or "") for m in req_m)
    assert "intent-123" in blob and "idem-9" in blob and "禁止重发" in blob
    assert "原话" in blob
    assert len(huge) not in [len(str(m.get("content") or "")) for m in req_m]
    too_big = [{"role": "system", "content": "x" * int(limit * 3.8 * 3)}]
    try:
        context.prepare_request(ctx, too_big, [], step_idx=0)
        raise AssertionError("over hard limit reached model")
    except providers.LLMError:
        pass


def test_a05_group_trim_keeps_protected_and_current():
    limit = context.hard_request_limit()
    big = "x" * int(limit * 3.8 * 3)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "旧约束：只读，待授权回查"},
        {"role": "assistant", "content": "受保护旧答复"},
        {"role": "user", "content": big},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "f", "arguments": "{}"}}
        ]},
        {"role": "tool", "content": "旧工具结果"},
        {"role": "user", "content": "当前原话保留"},
    ]
    before = [dict(m) for m in messages]
    out, _, _ = context.prepare_request(_A05StepCtx(), messages, [], step_idx=0)
    assert messages == before
    assert [m["role"] for m in out] == ["system", "user", "assistant", "user"]
    assert out[1]["content"] == "旧约束：只读，待授权回查"
    assert out[-1]["content"] == "当前原话保留"


def test_a05_pending_tail_keeps_first_and_all_states():
    rec1 = (
        '{"write_state":"unknown","intent_id":"id-1","idempotency_key":"k-1",'
        '"detail":"第一单待授权回查，禁止重发","source":"src-1"}'
    )
    rec2 = (
        "第二单 intent_id=id-2 idempotency_key=k-2 requires_recheck "
        "detail：待授权回查，禁止重发"
    )
    raw = "无关前缀长文" * 60 + "\n" + rec1 + "\n" + rec2
    tail = context._pending_tail(raw)
    assert tail == raw.index(rec1)
    kept = raw[tail:]
    assert "id-1" in kept and "id-2" in kept and "k-2" in kept
    assert "src-1" in kept and "无关前缀长文" not in kept
    zh = "无关长文" * 80 + "\n第一单：待授权回查，禁止重发\n第二单：intent_id=id-2，禁止重发"
    t2 = context._pending_tail(zh)
    assert 0 < t2 <= zh.index("第一单")
    assert "第一单" in zh[t2:] and "intent_id=id-2" in zh[t2:]
    assert "无关长文" not in zh[t2:]


def test_a05_real_dual_entry_keeps_two_pending_orders(cortex_home, tmp_path):
    from tests.test_task_scope import _StepProvider

    config.set_setting("compact_at_tokens", 700)
    config.set_setting("auto_compact", True)
    path = tmp_path / "orders.txt"
    body = ("大正文" + "测" * 96 + "\n") * 60
    rec1 = "第一单 write_state=unknown intent_id=INT-A1 idempotency_key=KEY-A1 detail：待授权回查，禁止重发\n"
    rec2 = (
        '第二单 {"write_state":"written_unsettled","intent_id":"INT-B2",'
        '"idempotency_key":"KEY-B2","detail":"待授权回查","requires_recheck":true,'
        '"note":"禁止重发"}\n'
    )
    path.write_text(body + rec1 + rec2, encoding="utf-8")

    class _PathProvider(_StepProvider):
        def _out(self):
            out = super()._out()
            tcs = out.get("tool_calls") or []
            if tcs:
                tcs[0]["arguments"] = {"path": str(path)}
            return out

    tools = [s for s in agent_loop.TOOL_SCHEMAS if (s.get("function") or {}).get("name") == "read_file"]
    for entry in (agent_loop.run_turn, agent_loop.run_turn_stream):
        provider = _PathProvider("read_file")
        ctx = agent_loop.ToolContext(workspace=str(tmp_path), allowed_tools=frozenset({"read_file"}))
        messages = [
            {"role": "system", "content": "安全约束：只读。"},
            {"role": "user", "content": "读取文件并核对两单待回查记录。"},
        ]
        entry(provider, ctx, messages, max_steps=3, narrate=lambda *_: None, tools=tools)
        assert len(provider.seen) >= 2
        req2 = provider.seen[1]["messages"]
        tool_text = "\n".join(context._msg_text(m) for m in req2 if m.get("role") == "tool")
        for key in ("INT-A1", "KEY-A1", "INT-B2", "KEY-B2", "待授权回查", "禁止重发"):
            assert key in tool_text
        assert "大正文" not in tool_text
        full = "\n".join(context._msg_text(m) for m in messages if m.get("role") == "tool")
        assert "大正文" in full and "INT-A1" in full and "INT-B2" in full
