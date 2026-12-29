"""Structured tool dispatch result (ok / text / traceback)."""
from __future__ import annotations

from cortex_agent import agent_tools
from cortex_agent.agent_tools import ToolContext, dispatch, dispatch_result


def test_success_is_ok_without_traceback():
    res = dispatch_result("list_dir", {"path": "."}, ToolContext())
    assert res.ok is True
    assert res.error == ""
    assert isinstance(res.text, str)


def test_unknown_tool_is_not_ok():
    res = dispatch_result("does_not_exist", {}, ToolContext())
    assert res.ok is False
    assert "未知工具" in res.text


def test_exception_captures_traceback_but_hides_it_from_text(monkeypatch):
    def boom(args, ctx):
        raise RuntimeError("kaboom")

    monkeypatch.setitem(agent_tools._DISPATCH, "boom", boom)
    res = dispatch_result("boom", {}, ToolContext())
    assert res.ok is False
    assert "kaboom" in res.text and "执行出错" in res.text
    assert "Traceback" in res.error          # full traceback retained for debugging
    assert "Traceback" not in res.text       # but not surfaced to the model


def test_dispatch_string_wrapper_is_backward_compatible():
    out = dispatch("list_dir", {"path": "."}, ToolContext())
    assert isinstance(out, str)


def _deferral():
    from cortex_agent import tool_deferral
    return tool_deferral


def _live_names(ctx):
    live = getattr(ctx, "live_tools", None)
    if not isinstance(live, list):
        return []
    out = []
    for item in live:
        if isinstance(item, dict):
            fn = item.get("function") or {}
            out.append(str(fn.get("name") or ""))
    return out


def _restricted_ctx(allowed, *, session="s1", scope="shop-1", task="", workspace=""):
    ctx = ToolContext()
    ctx.session_id = session
    ctx.workspace = workspace
    ctx.task_id = task
    ctx.allowed_tools = frozenset(allowed)
    ctx.trusted_tool_catalog = frozenset(allowed)
    ctx.authorized_scope = scope
    ctx.live_tools = _deferral().restricted_initial(
        agent_tools.TOOL_SCHEMAS, ctx.allowed_tools, ctx)
    ctx.tool_search_mounted = "tool_search" in _live_names(ctx)
    return ctx


def _legacy_mounted_ctx(allowed, session="s1", scope="shop-1"):
    scoped = _deferral().restricted_initial(agent_tools.TOOL_SCHEMAS, allowed)
    ctx = ToolContext()
    ctx.session_id = session
    ctx.authorized_scope = scope
    ctx.trusted_tool_catalog = allowed
    ctx.allowed_tools = allowed
    ctx.live_tools = scoped
    ctx.tool_search_mounted = "tool_search" in _live_names(ctx)
    return ctx


def test_restricted_search_caches_and_restores_each_tool_once(cortex_home):
    allowed = frozenset({"tool_search", "code_search", "run_account_diagnosis"})
    ctx = _restricted_ctx(allowed, session="sc16-cache", scope="shop-a")
    res = dispatch_result("tool_search", {"query": "code_search"}, ctx)
    assert res.ok is True
    assert "code_search" in res.text
    res = dispatch_result("tool_search", {"query": "run_account_diagnosis"}, ctx)
    assert res.ok is True
    assert "run_account_diagnosis" in res.text
    res = dispatch_result("tool_search", {"query": "code_search"}, ctx)
    assert res.ok is True
    names = _live_names(ctx)
    assert names.count("code_search") == 1
    assert names.count("run_account_diagnosis") == 1
    assert names.count("tool_search") == 1
    res = dispatch_result("tool_search", {"query": "list_dir"}, ctx)
    assert res.ok is True
    assert "list_dir" not in _live_names(ctx)
    nxt = _restricted_ctx(allowed, session="sc16-cache", scope="shop-a")
    names2 = _live_names(nxt)
    assert names2.count("code_search") == 1
    assert names2.count("run_account_diagnosis") == 1
    assert names2.count("tool_search") == 1
    assert _deferral().remembered("sc16-cache") == []


def test_restricted_empty_intersection_and_legacy_subtask_stay_closed(cortex_home):
    ctx = ToolContext()
    ctx.session_id = "sc16-empty"
    ctx.allowed_tools = frozenset({"tool_search", "code_search"})
    ctx.trusted_tool_catalog = frozenset()
    ctx.authorized_scope = "shop-a"
    ctx.live_tools = []
    ctx.tool_search_mounted = False
    assert dispatch_result("tool_search", {"query": "code_search"}, ctx).ok is False
    assert dispatch_result("code_search", {"query": "x"}, ctx).ok is False

    legacy = ToolContext()
    legacy.session_id = "sc16-legacy"
    legacy.allowed_tools = frozenset({"tool_search", "code_search"})
    legacy.live_tools = [{"type": "function", "function": {"name": "tool_search"}}]
    legacy.tool_search_mounted = True
    res = dispatch_result("tool_search", {"query": "code_search"}, legacy)
    assert res.ok is False
    assert "tool_search" in res.text


def test_restricted_invalidate_stale_context_and_regrant_cold_start(cortex_home):
    allowed = frozenset({"tool_search", "code_search"})
    old = _restricted_ctx(allowed, session="sc16-inv", scope="shop-a")
    assert dispatch_result("tool_search", {"query": "code_search"}, old).ok is True
    _deferral().invalidate_restricted("sc16-inv")
    assert dispatch_result("tool_search", {"query": "code_search"}, old).ok is False
    assert dispatch_result("code_search", {"query": "x"}, old).ok is False
    old.allowed_tools = frozenset({"tool_search", "code_search", "run_account_diagnosis"})
    old.trusted_tool_catalog = old.allowed_tools
    old.authorized_scope = "shop-b"
    assert dispatch_result("code_search", {"query": "x"}, old).ok is False
    fresh = _restricted_ctx(allowed, session="sc16-inv", scope="shop-a")
    assert "code_search" not in _live_names(fresh)


def test_restricted_active_ctx_cannot_widen_authorization(cortex_home):
    ctx = _restricted_ctx(frozenset({"tool_search"}), session="sc16-widen", scope="shop-a")
    ctx.allowed_tools = frozenset({"tool_search", "code_search"})
    ctx.trusted_tool_catalog = frozenset({"tool_search", "code_search"})
    assert dispatch_result("code_search", {"query": "x"}, ctx).ok is False


def test_restricted_identity_changes_cold_start_and_empty_task_caches(cortex_home):
    allowed = frozenset({"tool_search", "code_search"})
    a = _restricted_ctx(allowed, session="sc16-id", scope="shop-a", task="t1", workspace="/w1")
    assert dispatch_result("tool_search", {"query": "code_search"}, a).ok is True
    for kwargs in (
        {"scope": "shop-b", "task": "t1", "workspace": "/w1"},
        {"scope": "shop-a", "task": "t2", "workspace": "/w1"},
        {"scope": "shop-a", "task": "t1", "workspace": "/w2"},
        {"scope": "shop-a", "task": "", "workspace": "/w1"},
    ):
        other = _restricted_ctx(allowed, session="sc16-id", **kwargs)
        assert "code_search" not in _live_names(other)
    b = _restricted_ctx(allowed, session="sc16-id", scope="shop-b", task="t1", workspace="/w1")
    assert dispatch_result("tool_search", {"query": "code_search"}, b).ok is True
    back = _restricted_ctx(allowed, session="sc16-id", scope="shop-a", task="t1", workspace="/w1")
    assert "code_search" not in _live_names(back)

    empty_a = _restricted_ctx(allowed, session="sc16-empty-task", scope="shop-a", task="")
    assert dispatch_result("tool_search", {"query": "code_search"}, empty_a).ok is True
    empty_b = _restricted_ctx(allowed, session="sc16-empty-task", scope="shop-a", task="")
    assert _live_names(empty_b).count("code_search") == 1


def test_restricted_mcp_alias_requires_pair_and_real_binding(cortex_home):
    alias = "mcp__ghost__tool"
    pair = _restricted_ctx(frozenset({"mcp_call_tool", alias}),
                           session="sc16-mcp", scope="shop-a")
    assert dispatch_result(alias, {}, pair).ok is False
    assert dispatch_result(
        "mcp_call_tool", {"server": "ghost", "tool": "tool", "arguments": {}}, pair
    ).ok is False
    assert dispatch_result(
        "mcp_call_tool", {"server": " ghost ", "tool": "tool", "arguments": {}}, pair
    ).ok is False
    only_alias = _restricted_ctx(frozenset({alias}),
                                 session="sc16-mcp-a", scope="shop-a")
    assert dispatch_result(alias, {}, only_alias).ok is False
    only_generic = _restricted_ctx(frozenset({"mcp_call_tool"}),
                                   session="sc16-mcp-g", scope="shop-a")
    assert dispatch_result(
        "mcp_call_tool", {"server": "ghost", "tool": "tool", "arguments": {}}, only_generic
    ).ok is False


def test_restricted_legacy_mounted_search_succeeds_without_cache(cortex_home):
    allowed = frozenset({"tool_search", "code_search"})
    ctx = _legacy_mounted_ctx(allowed, "sc16-mounted")
    res = dispatch_result("tool_search", {"query": "code_search"}, ctx)
    assert res.ok is True
    assert "code_search" in res.text
    assert _deferral().remembered("sc16-mounted") == []
    nxt = _legacy_mounted_ctx(allowed, "sc16-mounted")
    assert "code_search" not in _live_names(nxt)


def test_restricted_parallel_same_identity_and_domain_change_invalidates_all(cortex_home):
    allowed = frozenset({"tool_search", "code_search"})
    ctx1 = _restricted_ctx(allowed, session="sc16-par", scope="shop-a")
    ctx2 = _restricted_ctx(allowed, session="sc16-par", scope="shop-a")
    res1 = dispatch_result("tool_search", {"query": "code_search"}, ctx1)
    assert res1.ok is True and "code_search" in res1.text
    res2 = dispatch_result("tool_search", {"query": "code_search"}, ctx2)
    assert res2.ok is True and "code_search" in res2.text
    assert dispatch_result("tool_search", {"query": "code_search"}, ctx1).ok is True
    _restricted_ctx(allowed, session="sc16-par", scope="shop-b")
    assert dispatch_result("tool_search", {"query": "code_search"}, ctx1).ok is False
    assert dispatch_result("tool_search", {"query": "code_search"}, ctx2).ok is False


def test_restricted_no_scope_keeps_session_bound_without_name_reuse(cortex_home):
    allowed = frozenset({"tool_search", "code_search"})
    ctx = _restricted_ctx(allowed, session="sc16-noscope", scope="")
    res = dispatch_result("tool_search", {"query": "code_search"}, ctx)
    assert res.ok is True and "code_search" in res.text
    nxt = _restricted_ctx(allowed, session="sc16-noscope", scope="")
    assert "code_search" not in _live_names(nxt)
    assert dispatch_result("tool_search", {"query": "code_search"}, ctx).ok is False


def test_restricted_ctx_missing_or_bad_catalog_is_fail_closed(cortex_home):
    perms = frozenset({"list_dir", "tool_search"})
    missing = ToolContext(session_id="sc16-r1", allowed_tools=frozenset())
    bad_type = ToolContext(session_id="sc16-r1", allowed_tools=None)
    bad_type.trusted_tool_catalog = {"list_dir", "tool_search"}
    none_allowed = ToolContext(session_id="sc16-r1", allowed_tools=None)
    for ctx in (missing, bad_type, none_allowed):
        ctx.live_tools = _deferral().restricted_initial(agent_tools.TOOL_SCHEMAS, perms, ctx)
        assert ctx.live_tools == []
        assert ctx.allowed_tools == frozenset()
        assert dispatch_result("list_dir", {"path": "."}, ctx).ok is False

    legacy_ctx = ToolContext(session_id="sc16-legacy", allowed_tools=frozenset())
    legacy_ctx.live_tools = _deferral().restricted_initial(agent_tools.TOOL_SCHEMAS, perms)
    assert set(_live_names(legacy_ctx)) == {"list_dir", "tool_search"}


def _sc16_ctx(session_id, *, scope="store-a", task_id="t1", allowed_tools=None):
    ctx = ToolContext(session_id=session_id, task_id=task_id)
    ctx.authorized_scope = scope
    if allowed_tools is not None:
        ctx.allowed_tools = allowed_tools
    return ctx


def test_sc16_scope_discovery_restore_and_revocation(cortex_home):
    from cortex_agent import service

    trusted = frozenset({"tool_search", "code_search", "run_account_diagnosis"})

    def seed(session_id):
        first = _sc16_ctx(session_id)
        service._select_turn_tools(first, {}, None, "work", trusted)
        assert _live_names(first) == ["tool_search"]
        assert dispatch_result("tool_search", {"query": "code_search"}, first).ok
        assert dispatch_result("tool_search", {"query": "run_account_diagnosis"}, first).ok
        second = _sc16_ctx(session_id)
        service._select_turn_tools(second, {}, None, "work", trusted)
        assert sorted(_live_names(second)) == [
            "code_search", "run_account_diagnosis", "tool_search"]
        return second

    restored = seed("sc16-disabled")
    disabled = _sc16_ctx("sc16-disabled")
    tools, no_tools = service._select_turn_tools(
        disabled, {"use_tools": False}, None, "work", trusted)
    assert tools == [] and no_tools is True
    assert _live_names(disabled) == []
    assert dispatch_result("code_search", {}, restored).ok is False

    restored = seed("sc16-greeting")
    greeting = _sc16_ctx("sc16-greeting")
    tools, no_tools = service._select_turn_tools(
        greeting, {}, None, "greeting", trusted)
    assert tools == [] and no_tools is True
    assert dispatch_result("run_account_diagnosis", {}, restored).ok is False

    restored = seed("sc16-empty")
    empty = _sc16_ctx("sc16-empty")
    tools, no_tools = service._select_turn_tools(
        empty, {}, None, "work", frozenset())
    assert tools == [] and no_tools is False
    assert _live_names(empty) == []
    assert dispatch_result("code_search", {}, restored).ok is False
    reauth = _sc16_ctx("sc16-empty")
    service._select_turn_tools(reauth, {}, None, "work", trusted)
    assert _live_names(reauth) == ["tool_search"]


def test_sc16_store_and_task_switch_reject_old_context(cortex_home):
    from cortex_agent import service

    trusted = frozenset({"tool_search", "code_search", "run_account_diagnosis"})
    first = _sc16_ctx("sc16-switch", scope="store-a", task_id="t1")
    service._select_turn_tools(first, {}, None, "work", trusted)
    assert dispatch_result("tool_search", {"query": "code_search"}, first).ok
    restored = _sc16_ctx("sc16-switch", scope="store-a", task_id="t1")
    service._select_turn_tools(restored, {}, None, "work", trusted)
    assert "code_search" in _live_names(restored)

    other_store = _sc16_ctx("sc16-switch", scope="store-b", task_id="t1")
    service._select_turn_tools(other_store, {}, None, "work", trusted)
    assert _live_names(other_store) == ["tool_search"]
    assert dispatch_result("code_search", {}, restored).ok is False

    first = _sc16_ctx("sc16-switch-task", scope="store-a", task_id="t1")
    service._select_turn_tools(first, {}, None, "work", trusted)
    assert dispatch_result("tool_search", {"query": "run_account_diagnosis"}, first).ok
    restored = _sc16_ctx("sc16-switch-task", scope="store-a", task_id="t1")
    service._select_turn_tools(restored, {}, None, "work", trusted)
    assert "run_account_diagnosis" in _live_names(restored)

    other_task = _sc16_ctx("sc16-switch-task", scope="store-a", task_id="t2")
    service._select_turn_tools(other_task, {}, None, "work", trusted)
    assert _live_names(other_task) == ["tool_search"]
    assert dispatch_result("run_account_diagnosis", {}, restored).ok is False


def test_sc16_no_search_direct_auth_and_revocation(cortex_home):
    from cortex_agent import service

    trusted = frozenset({"code_search", "run_account_diagnosis"})
    direct = _sc16_ctx("sc16-direct")
    tools, no_tools = service._select_turn_tools(direct, {}, None, "work", trusted)
    assert no_tools is False
    assert sorted(_live_names(direct)) == ["code_search", "run_account_diagnosis"]
    assert direct.allowed_tools == trusted
    assert direct.trusted_tool_catalog == trusted

    revoked = _sc16_ctx("sc16-direct")
    tools, _ = service._select_turn_tools(revoked, {}, None, "work", frozenset())
    assert tools == []
    assert dispatch_result("code_search", {}, direct).ok is False
    assert dispatch_result("run_account_diagnosis", {}, direct).ok is False


def test_sc16_mcp_alias_requires_dual_intersection_without_preload(cortex_home):
    from cortex_agent import service

    alias = "mcp__sc16_fake__echo"

    only_alias = _sc16_ctx("sc16-mcp-only")
    service._select_turn_tools(only_alias, {}, None, "work", frozenset({alias}))
    assert _live_names(only_alias) == []
    assert only_alias.allowed_tools == frozenset()
    assert dispatch_result(alias, {}, only_alias).ok is False

    alias_with_search = _sc16_ctx("sc16-mcp-search")
    service._select_turn_tools(
        alias_with_search, {}, None, "work", frozenset({"tool_search", alias}))
    assert _live_names(alias_with_search) == ["tool_search"]
    assert alias not in alias_with_search.allowed_tools

    one_side = _sc16_ctx(
        "sc16-mcp-one", allowed_tools=frozenset({"tool_search", "mcp_call_tool"}))
    service._select_turn_tools(
        one_side, {}, None, "work",
        frozenset({"tool_search", "mcp_call_tool", alias}))
    assert alias not in one_side.allowed_tools
    assert alias not in _live_names(one_side)

    other_side = _sc16_ctx(
        "sc16-mcp-other", allowed_tools=frozenset({"tool_search", alias}))
    service._select_turn_tools(
        other_side, {}, None, "work",
        frozenset({"tool_search", "mcp_call_tool", alias}))
    assert other_side.allowed_tools == frozenset({"tool_search"})
    assert alias not in _live_names(other_side)
    assert dispatch_result(alias, {}, other_side).ok is False

    both = _sc16_ctx(
        "sc16-mcp-both",
        allowed_tools=frozenset({"tool_search", "mcp_call_tool", alias}))
    service._select_turn_tools(
        both, {}, None, "work",
        frozenset({"tool_search", "mcp_call_tool", alias}))
    assert alias in both.trusted_tool_catalog
    assert alias in both.allowed_tools
    assert alias not in _live_names(both)
    assert "tool_search" in _live_names(both)
    assert dispatch_result(alias, {}, both).ok is False
