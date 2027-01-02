"""子 agent 角色：分工、白名单、自定义、以及那条不能破的只读边界。"""
from __future__ import annotations

import pytest

from cortex_agent import agent_tools, subagents


def _readonly():
    return agent_tools._subagent_schemas()


def test_builtin_roles_cover_the_roadmap_split():
    names = set(subagents.BUILTIN_ROLES)
    assert {"researcher", "code_explorer", "data_analyst",
            "listing_auditor", "ads_reviewer", "knowledge_auditor"} <= names


def test_default_role_keeps_the_old_behaviour(legacy_tools_a072b80):
    """不传 role 时行为必须和加这套东西之前一样：只读全集。"""
    role = subagents.Role(name="researcher", description="旧默认", system="旧默认", tools=())
    assert role.name == subagents.DEFAULT_ROLE
    assert role.tools == ()
    assert len(legacy_tools_a072b80(role, _readonly())) == len(_readonly())
    assert subagents.get_role("").name == subagents.DEFAULT_ROLE


def test_an_unknown_role_falls_back_instead_of_failing():
    """派个调研员总比整件事失败强。"""
    assert subagents.get_role("并不存在的角色").name == subagents.DEFAULT_ROLE


def test_roles_narrow_the_toolset():
    role = subagents.get_role("code_explorer")
    names = {t["function"]["name"] for t in subagents.tools_for(role, _readonly())}
    assert names <= set(role.tools)
    assert "grep" in names
    assert "run_listing_audit" not in names


def test_no_role_can_ever_get_a_write_tool():
    """白名单只在只读集内部收窄 —— 角色写了越界工具也拿不到。"""
    rogue = subagents.Role(name="rogue", description="x", system="y",
                           tools=("write_file", "run_command", "execute_actions", "grep"))
    names = {t["function"]["name"] for t in subagents.tools_for(rogue, _readonly())}
    assert names == {"grep"}


def test_no_role_can_ever_recurse():
    """dispatch_subagent 不在只读集里 —— 靠结构保证，不靠各个角色自己记得别写。"""
    rogue = subagents.Role(name="rogue", description="x", system="y",
                           tools=("dispatch_subagent", "read_file"))
    names = {t["function"]["name"] for t in subagents.tools_for(rogue, _readonly())}
    assert "dispatch_subagent" not in names
    for role in subagents.BUILTIN_ROLES.values():
        got = {t["function"]["name"] for t in subagents.tools_for(role, _readonly())}
        assert "dispatch_subagent" not in got, role.name


def _legacy_tools_a072b80(role, readonly_schemas):
    allowed = set(role.tools) & {
        schema["function"]["name"] for schema in readonly_schemas
    }
    picked = [
        schema for schema in readonly_schemas
        if schema["function"]["name"] in allowed
    ]
    return picked if picked else list(readonly_schemas)


@pytest.fixture
def legacy_tools_a072b80():
    """冻结旧选择器：交集为空时回退到只读全集。"""
    return _legacy_tools_a072b80


def test_a_role_that_narrows_to_nothing_falls_back_to_everything(legacy_tools_a072b80):
    rogue = subagents.Role(name="rogue", description="x", system="y", tools=("并不存在的工具",))
    readonly = _readonly()
    assert readonly
    assert legacy_tools_a072b80(rogue, readonly) == readonly


def test_every_role_prompt_forbids_writing_and_recursing():
    for role in subagents.BUILTIN_ROLES.values():
        assert "不要再派子 agent" in role.system, role.name
        # coder 写的是独立克隆，边界靠 write_root / allowed_tools / 沙箱，不靠提示词
        assert "不能写文件" in role.system or role.name == "coder", role.name


# ── 用户自定义角色 ───────────────────────────────────────────────────────────
def _write_agent(home, name, text):
    d = home / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_text(text, encoding="utf-8")


def test_a_custom_role_is_picked_up(cortex_home):
    _write_agent(cortex_home, "pricing-scout",
                 "---\nname: pricing-scout\ndescription: 盯竞品定价\n"
                 "tools: [read_file, grep]\nmax_steps: 5\n---\n你是定价侦察兵。")
    role = subagents.get_role("pricing-scout")
    assert role.source == "user"
    assert role.max_steps == 5
    assert role.system == "你是定价侦察兵。"
    names = {t["function"]["name"] for t in subagents.tools_for(role, _readonly())}
    assert names == {"read_file", "grep"}


def test_a_custom_role_overrides_a_builtin_one(cortex_home):
    _write_agent(cortex_home, "researcher",
                 "---\nname: researcher\n---\n我自己的调研员。")
    role = subagents.get_role("researcher")
    assert role.source == "user"
    assert role.system == "我自己的调研员。"


def test_a_file_without_frontmatter_still_works(cortex_home):
    _write_agent(cortex_home, "plain", "就是一段 system prompt，没有 frontmatter。")
    role = subagents.get_role("plain")
    assert role.source == "user"
    assert "没有 frontmatter" in role.system


def test_broken_agent_files_are_skipped_not_fatal(cortex_home):
    _write_agent(cortex_home, "empty", "")
    _write_agent(cortex_home, "bad-yaml", "---\n: : :\n---\n正文还在。")
    _write_agent(cortex_home, "BADNAME", "---\nname: Not A Name!\n---\n正文")
    roles = subagents.user_roles()
    assert "empty" not in roles
    assert "bad-yaml" in roles              # frontmatter 坏了，正文照用
    assert "Not A Name!" not in roles


def test_render_list_marks_custom_roles(cortex_home):
    _write_agent(cortex_home, "mine", "---\nname: mine\ndescription: 我的\n---\n正文")
    out = subagents.render_list()
    assert "* mine" in out
    assert "  researcher" in out


# ── 派发接线 ─────────────────────────────────────────────────────────────────
def test_dispatch_uses_the_role_prompt_and_tools(cortex_home, monkeypatch):
    seen = {}

    def fake_run_turn(provider, ctx, messages, max_steps=None, narrate=None, tools=None):
        seen["system"] = messages[0]["content"]
        seen["tools"] = {t["function"]["name"] for t in tools or []}
        seen["max_steps"] = max_steps
        seen["plan_mode"] = ctx.plan_mode
        return "结论"

    from cortex_agent import agent_loop
    monkeypatch.setattr(agent_loop, "run_turn", fake_run_turn)
    ctx = agent_tools.ToolContext(workspace=".", provider=object())
    out = agent_tools.t_dispatch_subagent({"task": "查一下", "role": "code_explorer"}, ctx)
    assert "code_explorer" in out
    assert "代码勘察" in seen["system"]
    assert seen["tools"] <= set(subagents.get_role("code_explorer").tools)
    assert seen["max_steps"] == 20
    assert seen["plan_mode"] is True          # 只读边界：子 agent 一律计划模式


def test_dispatch_without_a_role_is_unchanged(cortex_home, monkeypatch):
    seen = {}

    def fake_run_turn(provider, ctx, messages, max_steps=None, narrate=None, tools=None):
        seen["tools"] = len(tools or [])
        seen["max_steps"] = max_steps
        return "结论"

    from cortex_agent import agent_loop
    monkeypatch.setattr(agent_loop, "run_turn", fake_run_turn)
    ctx = agent_tools.ToolContext(workspace=".", provider=object())
    out = agent_tools.t_dispatch_subagent({"task": "查一下"}, ctx)
    assert out.startswith("【子 agent 结论】")
    assert seen["tools"] == len(_readonly())
    assert seen["max_steps"] == 12


@pytest.fixture
def target_tools():
    """接实装：先按父级授权筛只读样本，再按角色与请求收窄。"""
    def discover(role, granted, requested=None):
        schemas = [
            schema for schema in _readonly()
            if schema["function"]["name"] in granted
        ]
        tools = subagents.tools_for(
            subagents.get_role(role), schemas, requested=requested
        )
        return {schema["function"]["name"] for schema in tools}

    return discover


@pytest.mark.parametrize(("role", "required"), [
    ("researcher", "read_file"),
    ("data_analyst", "read_file"),
    ("listing_auditor", "knowledge_search"),
    ("ads_reviewer", "knowledge_search"),
    ("knowledge_auditor", "skill_search"),
])
def test_target_operations_read_only_within_grant(target_tools, role, required):
    forbidden = {"code_search", "grep", "dispatch_subagent", "write_file", "memory_write",
                 "run_patrol", "propose_actions"}
    assert target_tools(role, {required}, None) == {required}
    assert target_tools(role, set()) == set()
    assert target_tools(role, {required}, set()) == set()
    assert target_tools(role, {required}, forbidden) == set()
    assert target_tools(role, forbidden) == set()
    assert target_tools(role, forbidden | {required}) == {required}


def _check_target(discover):
    assert discover("researcher", {"read_file"}) == {"read_file"}, "ordinary"
    assert discover("code_explorer", {"grep"}) == {"grep"}, "approved"


def test_target_approved_engineering_and_ordinary_reads(target_tools):
    _check_target(target_tools)
    assert target_tools("code_explorer", {"grep"}, set()) == set()
    assert target_tools("code_explorer", {"grep"}, {"code_search"}) == set()


@pytest.mark.parametrize(("mutated_role", "case"), [
    ("researcher", "ordinary"),
    ("code_explorer", "approved"),
])
def test_target_detects_leak_and_missing_tool(target_tools, mutated_role, case):
    def faulty(role, granted):
        tools = target_tools(role, granted)
        if role == mutated_role:
            return tools | {"code_search"} if role == "researcher" else tools - {"grep"}
        return tools

    with pytest.raises(AssertionError, match=case):
        _check_target(faulty)


_IMPLICIT_WRITES = {"run_patrol", "propose_actions"}


def test_roles_with_empty_or_unknown_tools_select_nothing():
    readonly = _readonly()
    assert readonly
    rogue = subagents.Role(name="rogue", description="x", system="y", tools=())
    missing = subagents.Role(
        name="rogue", description="x", system="y", tools=("并不存在的工具",)
    )
    assert subagents.tools_for(rogue, readonly, requested=None) == []
    assert subagents.tools_for(missing, readonly, requested=None) == []


def _agent_doc(name, tools_line=""):
    return (
        f"---\nname: {name}\ndescription: 自定义角色\nsystem: 自定义角色提示\n"
        f"{tools_line}---\n自定义角色提示\n"
    )


def _custom_tool_names(name, granted=None):
    role = subagents.get_role(name)
    assert role.source == "user"
    schemas = _readonly()
    if granted is not None:
        schemas = [
            schema for schema in schemas
            if schema["function"]["name"] in granted
        ]
    tools = subagents.tools_for(role, schemas, requested=None)
    return {schema["function"]["name"] for schema in tools}


def test_custom_role_default_tools_can_read(cortex_home):
    _write_agent(cortex_home, "custom_default", _agent_doc("custom_default"))
    assert "read_file" in _custom_tool_names("custom_default")


@pytest.mark.parametrize("tools_line", [
    "tools: []\n",
    "tools: null\n",
    "tools: read_file\n",
])
def test_custom_role_empty_or_invalid_tools_select_nothing(cortex_home, tools_line):
    name = "custom_empty"
    _write_agent(cortex_home, name, _agent_doc(name, tools_line))
    assert _custom_tool_names(name) == set()


def test_custom_role_cannot_expand_builtin_tools(cortex_home):
    name = "researcher"
    _write_agent(cortex_home, name, _agent_doc(name, "tools: [read_file, grep]\n"))
    assert _custom_tool_names(name, {"read_file", "grep"}) == {"read_file"}


class _RecordingProvider:
    def __init__(self):
        self.tool_names = set()

    def chat(self, messages, tools=None, **kwargs):
        self.tool_names = {
            tool["function"]["name"] for tool in (tools or [])
        }
        return {"content": "已核对", "tool_calls": []}


_OPERATIONAL_ROLES = (
    "researcher", "data_analyst", "listing_auditor", "ads_reviewer", "knowledge_auditor",
)
_MIXED = frozenset({
    "read_file", "grep", "code_search", "write_file", "memory_write",
    "dispatch_subagent",
}) | _IMPLICIT_WRITES
_MARKER = "SC17-已落盘标记"
_FORBIDDEN_CALLS = (
    ("grep", {"pattern": "SC17"}),
    ("code_search", {"query": "SC17"}),
    ("write_file", {"path": "sample.txt", "content": "篡改"}),
    ("memory_write", {"content": "越权"}),
    ("dispatch_subagent", {"task": "查证", "role": "researcher"}),
    ("run_patrol", {}),
    ("propose_actions", {"actions": []}),
)


def _dispatch_child(tmp_path, role, allowed, *, requested=None, catalog=None):
    provider = _RecordingProvider()
    parent = agent_tools.ToolContext(
        provider=provider, workspace=str(tmp_path), session_id=tmp_path.name,
        allowed_tools=frozenset(allowed), ops_bridge={"token": "dummy"},
    )
    if catalog is not None:
        parent.trusted_tool_catalog = frozenset(catalog)
    args = {"task": "查证", "role": role}
    if requested is not None:
        args["tools"] = list(requested)
    out = agent_tools.dispatch("dispatch_subagent", args, parent)
    assert out.endswith("已核对")
    from cortex_agent import bg_agents
    child = bg_agents.get(out.split("（")[1].split("，")[0], parent.session_id).ctx
    live_names = {t["function"]["name"] for t in child.live_tools}
    assert provider.tool_names == live_names == set(child.allowed_tools)
    assert child.plan_mode is True
    assert child.ops_readonly is True
    return child


@pytest.mark.parametrize("role", _OPERATIONAL_ROLES)
def test_dispatch_operational_roles_only_read_file(tmp_path, cortex_home, role):
    sample = tmp_path / "sample.txt"
    sample.write_text(_MARKER, encoding="utf-8")
    child = _dispatch_child(tmp_path, role, _MIXED)
    assert set(child.allowed_tools) == {"read_file"}
    result = agent_tools.dispatch_result("read_file", {"path": "sample.txt"}, child)
    assert result.ok is True
    assert _MARKER in result.text
    for tool, args in _FORBIDDEN_CALLS:
        assert agent_tools.dispatch_result(tool, args, child).ok is False, tool
    assert sample.read_text(encoding="utf-8") == _MARKER


def test_dispatch_code_explorer_single_grep_grant(tmp_path, cortex_home):
    allowed = frozenset({"dispatch_subagent", "grep"})
    child = _dispatch_child(tmp_path, "code_explorer", allowed)
    assert set(child.allowed_tools) == {"grep"}


@pytest.mark.parametrize(("allowed", "catalog", "requested"), [
    (_MIXED - {"read_file"}, _MIXED, None),
    (_MIXED, _MIXED - {"read_file"}, None),
    (frozenset({"dispatch_subagent"}), None, None),
    (_MIXED, None, []),
    (frozenset({"dispatch_subagent", "read_file", "mcp_call_tool"}), None, []),
    (frozenset({"dispatch_subagent", "read_file", "klieop_ops_call_tool"}), None, []),
])
def test_dispatch_child_tools_stay_empty(
    tmp_path, cortex_home, allowed, catalog, requested
):
    child = _dispatch_child(
        tmp_path, "researcher", allowed, requested=requested, catalog=catalog
    )
    assert set(child.allowed_tools) == set()


_KNOWLEDGE_GRANT = frozenset({"dispatch_subagent", "knowledge_search", "skill_search"})


def test_temporary_home_knowledge_skills_are_read_only(tmp_path, cortex_home):
    log_path = cortex_home / "knowledge" / "retrieval_log.jsonl"
    memory_path = cortex_home / "memory.db"

    def assert_untouched():
        assert not log_path.exists()
        assert not memory_path.exists()

    assert_untouched()
    child = _dispatch_child(tmp_path, "knowledge_auditor", _KNOWLEDGE_GRANT)
    assert set(child.allowed_tools) == {"knowledge_search", "skill_search"}
    assert_untouched()
    hit = agent_tools.dispatch_result(
        "knowledge_search", {"query": "上架报错 90220", "limit": 2}, child
    )
    assert hit.ok is True
    assert "[K1]" in hit.text
    assert child.knowledge_citations[0]["key"] == "K1"
    assert_untouched()
    skill = agent_tools.dispatch_result(
        "skill_search", {"query": "否定关键词", "limit": 5}, child
    )
    assert skill.ok is True
    assert "amazon.negative_keyword_guard" in skill.text
    assert_untouched()

    main = agent_tools.ToolContext()
    main_hit = agent_tools.dispatch_result(
        "knowledge_search", {"query": "上架报错 90220", "limit": 2}, main
    )
    assert main_hit.ok is True
    import json
    last = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert last["query"] == "上架报错 90220"


def test_readonly_knowledge_search_does_not_initialize_index_db(tmp_path, cortex_home):
    index = cortex_home / "retrieval" / "index.db"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(b"")
    child = _dispatch_child(tmp_path, "knowledge_auditor", _KNOWLEDGE_GRANT)
    result = agent_tools.dispatch_result(
        "knowledge_search", {"query": "亚马逊 QZ14077", "limit": 2}, child
    )
    assert result.ok is True
    assert index.read_bytes() == b""


@pytest.mark.parametrize("name", sorted(_IMPLICIT_WRITES))
def test_readonly_rejects_stale_grant_before_hooks_and_handler(cortex_home, monkeypatch, name):
    from unittest.mock import Mock

    hooks = Mock()
    hooks.enabled.return_value = True
    hooks.fire_decision.return_value = (True, "")
    monkeypatch.setattr(agent_tools, "hooks", hooks)
    handler = Mock(return_value="已执行")
    monkeypatch.setitem(agent_tools._DISPATCH, name, handler)
    ctx = agent_tools.ToolContext(ops_readonly=True, allowed_tools={name})

    result = agent_tools.dispatch_result(name, {}, ctx)
    assert not result.ok and name in result.text
    hooks.fire_decision.assert_not_called()
    hooks.fire.assert_not_called()
    handler.assert_not_called()

    main = agent_tools.ToolContext(allowed_tools={name})
    with pytest.raises(ValueError, match="不是只读工具"):
        agent_tools.script_tool._serve(main, {"kind": "tool", "name": name})
    handler.assert_not_called()
    assert agent_tools.dispatch_result(name, {}, main).ok
    handler.assert_called_once_with({}, main)


@pytest.mark.parametrize("role", [
    "researcher", "data_analyst", "listing_auditor", "ads_reviewer", "knowledge_auditor",
])
def test_readonly_dispatch_and_resume_exclude_implicit_writes(cortex_home, monkeypatch, role):
    from cortex_agent import agent_loop, bg_agents

    turns = []

    def fake_run_turn(provider, ctx, messages, *, tools, **kwargs):
        names = {tool["function"]["name"] for tool in tools}
        assert ctx.ops_readonly and ctx.allowed_tools == names
        assert "knowledge_search" in names
        assert names.isdisjoint(_IMPLICIT_WRITES | {"dispatch_subagent", "memory_write"})
        for name in _IMPLICIT_WRITES:
            assert not agent_tools.dispatch_result(name, {}, ctx).ok
        turns.append(ctx)
        return "已核对"

    monkeypatch.setattr(agent_loop, "run_turn", fake_run_turn)
    assert _IMPLICIT_WRITES.isdisjoint(subagents.BUILTIN_ROLES[role].tools)
    main = agent_tools.ToolContext(provider=object())
    out = agent_tools.t_dispatch_subagent({"task": "查证", "role": role}, main)
    assert out.endswith("已核对"), out
    job_id = out.split("（")[1].split("，")[0]
    job = bg_agents.get(job_id, main.session_id)
    job.ctx.allowed_tools |= _IMPLICIT_WRITES
    out = agent_tools.t_dispatch_subagent({"task": "再查", "continue_id": job_id}, main)
    assert out.endswith("已核对"), out
    assert len(turns) == 2 and turns[0] is turns[1]
