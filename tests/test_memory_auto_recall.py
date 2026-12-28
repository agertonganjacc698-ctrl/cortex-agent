"""每轮自动召回：model-driven → runtime-driven。

P0 让模型**知道**记忆里有什么，这一步让它**不必想起来去查**。
下面几条守的是这个转变里最容易悄悄坏掉的性质：不该查的时候别查、
查到的别重复注入、别把知识卡正文漏出去、别把遗忘打分刷坏。
"""
from __future__ import annotations

import pytest


@pytest.fixture()
def mem(cortex_home):
    from cortex_agent import memory, memory_store
    memory_store.apply("add", name="领星广告方法论", content="规则引擎 + LLM 复核。",
                       category="domain", description="领星广告优化怎么做",
                       keywords="领星,广告,规则引擎")
    memory_store.apply("add", name="发版纪律", content="未经批准绝不 push。",
                       category="feedback", description="发版前必须先问",
                       keywords="发版,push,批准")
    return memory


# ── trivial 门 ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text", [
    "", "   ", "好的", "好", "行", "嗯嗯。", "收到！", "继续", "下一步", "谢谢~",
    "ok", "OK!", "thanks", "done", "/compact", "在吗？",
])
def test_trivial_prompts_skip_recall(mem, text):
    assert mem.is_trivial_prompt(text) is True


@pytest.mark.parametrize("text", [
    "好的方案是什么", "行不行", "note", "继续优化广告结构", "帮我否个词",
    "k8s 怎么配", "开始做 P1 吧，先说计划",
])
def test_real_prompts_are_not_trivial(mem, text):
    """锚定 + 只允许尾随标点：以 trivial 词**开头**的真问题不能被误杀。

    "好的方案是什么" 曾是这类正则最典型的误伤。
    """
    assert mem.is_trivial_prompt(text) is False


# ── 召回内容 ──────────────────────────────────────────────────────────────────
def test_auto_recall_hits_relevant_memory(mem):
    body, names = mem.auto_recall_text("领星广告怎么优化")
    assert "领星广告方法论" in body
    assert "domain/领星广告方法论" in names


def test_auto_recall_excludes_already_injected(mem):
    """去重：召回块跟着 user 消息一起落盘，不去重会在长会话里堆成山，
    而且被删掉的记忆还会留在历史里继续影响模型。"""
    body, names = mem.auto_recall_text("领星广告怎么优化",
                                       exclude={"domain/领星广告方法论"})
    assert "领星广告方法论" not in body


def test_already_recalled_reads_back_from_conversation(mem):
    """去重状态直接从对话里反查 —— 这样 resume、换进程、compact 之后都自动正确。"""
    body, names = mem.auto_recall_text("领星广告怎么优化")
    messages = [{"role": "user", "content": "问题" + mem.recall_block(body)}]
    assert "domain/领星广告方法论" in mem.already_recalled(messages)


def test_recall_block_says_it_is_not_user_input(mem):
    """不写这句，模型会把召回内容当成用户刚说的话，一本正经回应旧话题。"""
    block = mem.recall_block("  · [domain/x] y")
    assert mem.RECALL_MARKER in block
    assert "不是用户本轮输入" in block


def test_auto_recall_returns_empty_when_nothing_matches(mem):
    """毫不相干的问题必须**什么都不注入**。

    这条是自动召回和 recall 工具的分水岭：语义那一路刻意没有相似度地板
    （绝对阈值会把正确匹配静默杀光），所以它对任何查询都能排出"最相似的四条"。
    人主动要求回忆时给个最佳猜测是对的；每轮无条件注入时，那就是每轮往上下文里
    塞四条随机记忆。自动召回因此额外要求**词法重合 > 0**。
    """
    body, names = mem.auto_recall_text("量子色动力学的渐近自由")
    assert (body, names) == ("", [])


def test_recall_tool_still_answers_when_auto_recall_would_not(mem):
    """反过来：工具路径**不该**被这道地板挡住 —— 人开口问了，给最佳猜测才对。"""
    hits = mem.recall_core("量子色动力学的渐近自由", record=False)
    assert hits["curated"], "语义兜底被误伤了：工具路径不该加词法地板"


def test_auto_recall_does_not_pollute_decay_scores(mem, monkeypatch):
    """自动召回每轮都跑；计入"被使用"会把冷门记忆全刷成热门，遗忘机制当场作废。"""
    from cortex_agent import memory_decay
    calls = []
    monkeypatch.setattr(memory_decay, "record_hits", lambda *a, **k: calls.append(a))
    mem.auto_recall_text("领星广告怎么优化")
    assert calls == []


def test_recall_tool_does_record(mem, monkeypatch):
    """反过来：用户/模型主动发起的一次回忆**应该**算作"这条记忆被用到了"。"""
    from cortex_agent import memory_decay
    calls = []
    monkeypatch.setattr(memory_decay, "record_hits", lambda *a, **k: calls.append(a))
    mem.recall_core("领星广告怎么优化", record=True)
    assert calls


def test_recall_tool_and_auto_recall_share_one_core(mem):
    """两条召回路径必须走同一个函数。

    各写一份的话早晚漂移，而漂移的那条不会有人发现 ——
    直到某天发现"工具查得到、自动召回查不到"。
    """
    import inspect
    from cortex_agent import agent_tools
    src = inspect.getsource(agent_tools._t_recall)
    assert "recall_core" in src
    assert "memory_store.search" not in src


def test_auto_recall_never_leaks_knowledge_card_bodies(mem, monkeypatch):
    """知识卡正文必须经 knowledge_search 登记引证键才能露面。

    自动召回连指针都不给 —— 彻底不存在"拿没登记的 [K?] 标注结论"这条路。
    """
    from cortex_agent import knowledge
    monkeypatch.setattr(knowledge, "search",
                        lambda *a, **k: [{"title": "禁止出现的知识卡", "id": "K9"}])
    body, _ = mem.auto_recall_text("领星广告怎么优化")
    assert "禁止出现的知识卡" not in body
    assert "K9" not in body


def test_dedupe_does_not_backfill_with_weaker_matches(mem):
    """去重只做减法，不做补位。

    实测发现的坑：为了"填满配额"而把候选窗口扩到 limit+len(exclude)，
    第二轮问同一件事时前几条全被去重挡掉，于是拿勉强过了词法地板的边缘条目补位，
    表现为"聊得越久，注进去的记忆越离题"。
    """
    body, names = mem.auto_recall_text("领星广告怎么优化", limit=1)
    assert names == ["domain/领星广告方法论"]
    # 把唯一那条排除掉之后，应该什么都不注 —— 而不是换一条不相干的顶上
    body2, names2 = mem.auto_recall_text("领星广告怎么优化", limit=1,
                                         exclude={"domain/领星广告方法论"})
    assert (body2, names2) == ("", [])


# ── SC10：两账号两店不串域、内部可信 scope、no_memory 手动工具零读写 ──────────
class _CaptureProvider:
    """只记录模型实收上下文与工具名的假 provider（不 mock agent_loop）。"""

    def __init__(self):
        self.texts = []
        self.tools = []

    def _record(self, messages, tools):
        self.texts.append("\n".join(
            str(m.get("content") or "") for m in (messages or []) if isinstance(m, dict)))
        self.tools.append([t["function"]["name"] for t in (tools or [])])

    def chat(self, messages, tools=None, **kw):
        self._record(messages, tools)
        return {"content": "完成", "tool_calls": []}

    def stream_chat(self, messages, tools=None, **kw):
        self._record(messages, tools)
        yield {"type": "final", "content": "完成", "tool_calls": [], "usage": {}}


class _NamedToolProvider:
    """真点名一个工具，再正常收尾。用于验证禁手动记忆后零派发。"""

    def __init__(self, tool_name):
        self.tool_name = tool_name
        self.n = 0
        self.seen_tools = []

    def _out(self):
        self.n += 1
        if self.n == 1:
            return {"content": "", "tool_calls": [{
                "id": "t1", "name": self.tool_name,
                "arguments": {"name": "x", "content": "y"},
            }]}
        return {"content": "完成", "tool_calls": []}

    def _record(self, tools):
        self.seen_tools.append([t["function"]["name"] for t in (tools or [])])

    def chat(self, messages, tools=None, **kw):
        self._record(tools)
        return self._out()

    def stream_chat(self, messages, tools=None, **kw):
        self._record(tools)
        yield {"type": "final", **self._out(), "usage": {}}


def _seed_scoped_stores(cortex_home):
    from cortex_agent import memory, memory_store
    memory_store.apply("add", name="甲店广告策略", content="甲店专属：只投精准长尾词。",
                       category="domain", description="甲店广告策略正文",
                       keywords="广告策略,甲店", scope="账号甲/店铺甲")
    memory_store.apply("add", name="乙店广告策略", content="乙店专属：只投品牌词。",
                       category="domain", description="乙店广告策略正文",
                       keywords="广告策略,乙店", scope="账号乙/店铺乙")
    memory_store.apply("add", name="个人广告策略", content="个人无店铺偏好：回答简洁。",
                       category="domain", description="个人广告策略说明",
                       keywords="广告策略,个人")
    memory.remember("全局个人画像秘密", asin="")
    return memory, memory_store


def test_scoped_admin_list_get_and_pending_confirm_isolated(cortex_home):
    from cortex_agent import memory_store, service
    _, memory_store = _seed_scoped_stores(cortex_home)
    a_scope = "账号甲/店铺甲"
    b_scope = "账号乙/店铺乙"

    rows_a = service.memory_list(authorized_scope=a_scope)
    assert rows_a["ok"] is True
    names_a = {r["name"] for r in rows_a["entries"]}
    assert "甲店广告策略" in names_a
    assert "乙店广告策略" not in names_a
    assert "个人广告策略" not in names_a
    assert all(r.get("scope") == a_scope for r in rows_a["entries"])

    rows_b = service.memory_list(authorized_scope=b_scope)
    names_b = {r["name"] for r in rows_b["entries"]}
    assert "乙店广告策略" in names_b
    assert "甲店广告策略" not in names_b

    own = service.memory_get("甲店广告策略", "domain", authorized_scope=a_scope)
    assert own["ok"] is True
    assert own["entry"]["scope"] == a_scope
    denied_get = service.memory_get("乙店广告策略", "domain", authorized_scope=a_scope)
    assert denied_get["ok"] is False and denied_get["error"] == "scope_denied"
    assert "只投品牌词" not in str(denied_get)
    denied_list = service.memory_list(scope=b_scope, authorized_scope=a_scope)
    assert denied_list["ok"] is False and denied_list["error"] == "scope_denied"
    # 反向：乙账号也不能读甲店
    assert service.memory_get("甲店广告策略", "domain", authorized_scope=b_scope)["ok"] is False

    memory_store.add_pending("甲店待确认", "甲店候选记忆：否定词每周清理。",
                             category="domain", description="甲店待确认项", scope=a_scope)
    memory_store.add_pending("乙店待确认", "乙店候选记忆：品牌词单独分组。",
                             category="domain", description="乙店待确认项", scope=b_scope)
    pending_a = service.memory_pending_list(authorized_scope=a_scope)
    pending_names = {r["name"] for r in pending_a["pending"]}
    assert "甲店待确认" in pending_names
    assert "乙店待确认" not in pending_names
    assert all(r.get("scope") == a_scope for r in pending_a["pending"])

    wrong = service.memory_pending_decide({"name": "乙店待确认"}, "confirm",
                                          authorized_scope=a_scope)
    assert wrong["ok"] is False and wrong["error"] == "scope_denied"
    assert memory_store.get_pending("乙店待确认") is not None
    assert memory_store.get("乙店待确认", "domain") is None
    wrong_reject = service.memory_pending_decide({"name": "乙店待确认"}, "reject",
                                                 authorized_scope=a_scope)
    assert wrong_reject["ok"] is False and wrong_reject["error"] == "scope_denied"
    assert memory_store.get_pending("乙店待确认") is not None

    confirmed = service.memory_pending_decide({"name": "甲店待确认"}, "confirm",
                                              authorized_scope=a_scope)
    assert confirmed["ok"] is True
    assert memory_store.get_pending("甲店待确认") is None
    promoted = memory_store.get("甲店待确认", "domain")
    assert promoted is not None and promoted.scope == a_scope


def test_scoped_service_entries_auto_recall_and_digest_isolated(cortex_home, monkeypatch):
    from cortex_agent import memory, service
    _seed_scoped_stores(cortex_home)
    monkeypatch.setattr(service.ops_bridge, "release", lambda *a, **k: None)
    a_scope = "账号甲/店铺甲"
    b_scope = "账号乙/店铺乙"

    def run(entry, payload, provider, scope=""):
        if entry == "run":
            return service.chat_run(payload, provider=provider, authorized_scope=scope)
        return service.chat_stream(payload, lambda *_: None, provider=provider,
                                   authorized_scope=scope)

    for entry in ("run", "stream"):
        for scope, query, own, other in (
            (a_scope, "甲店广告策略", "甲店广告策略", "乙店广告策略"),
            (b_scope, "乙店广告策略", "乙店广告策略", "甲店广告策略"),
        ):
            provider = _CaptureProvider()
            out = run(entry, {"message": query, "persist": False, "use_tools": False,
                              "plan_mode": True}, provider, scope=scope)
            assert out["ok"] is True
            text = "\n".join(provider.texts)
            assert own in text
            assert memory.RECALL_MARKER in text
            assert other not in text
            assert "个人广告策略" not in text
            assert "全局个人画像秘密" not in text

    # 无店铺线索的本机个人对话（含仅 ops_bridge token）仍用无 scope 个人资料。
    provider = _CaptureProvider()
    out = run("run", {"message": "个人广告策略", "persist": False, "use_tools": False,
                      "plan_mode": True, "ops_bridge": {"token": "local-bridge-token"}},
              provider)
    assert out["ok"] is True
    personal_text = "\n".join(provider.texts)
    assert "个人广告策略" in personal_text
    assert "全局个人画像秘密" in personal_text
    assert "甲店广告策略" not in personal_text
    assert "乙店广告策略" not in personal_text
    assert memory.RECALL_MARKER in personal_text


def test_no_memory_blocks_manual_memory_tools_both_entries(cortex_home, monkeypatch):
    from cortex_agent import agent_tools, service
    calls = {"memory_read": 0, "memory_write": 0, "remember": 0}
    monkeypatch.setitem(agent_tools._DISPATCH, "memory_read",
                        lambda args, ctx: (calls.__setitem__("memory_read", calls["memory_read"] + 1), "SECRET")[1])
    monkeypatch.setitem(agent_tools._DISPATCH, "memory_write",
                        lambda args, ctx: (calls.__setitem__("memory_write", calls["memory_write"] + 1), "SECRET")[1])
    monkeypatch.setitem(agent_tools._DISPATCH, "remember",
                        lambda args, ctx: (calls.__setitem__("remember", calls["remember"] + 1), "SECRET")[1])
    confirm_calls = []
    monkeypatch.setattr(service.memory_reflect, "maybe_confirm_pending",
                        lambda *a, **k: (confirm_calls.append(1), {"asked": False})[1])
    monkeypatch.setattr(service.ops_bridge, "release", lambda *a, **k: None)

    internal_allowed = frozenset({
        "memory_read", "memory_write", "memory_search", "remember", "recall",
        "core_memory_view", "core_memory_edit", "dispatch_subagent", "run_listing_audit",
    })

    def make_ctx(*a, **k):
        ctx = agent_tools.ToolContext(*a, **k)
        ctx.allowed_tools = internal_allowed
        return ctx

    monkeypatch.setattr(service, "ToolContext", make_ctx)
    forbidden = {"remember", "memory_read", "memory_search", "memory_write",
                 "core_memory_view", "core_memory_edit", "recall", "dispatch_subagent"}
    payload = {"message": "请检查广告数据并调用记忆工具", "persist": False,
               "no_memory": True, "inject_retrieval": False, "plan_mode": True,
               "use_tools": True, "workspace": "/tmp/klieop", "asin": "B0FORGED"}
    for entry in ("run", "stream"):
        for tool_name in ("memory_read", "memory_write"):
            provider = _NamedToolProvider(tool_name)
            if entry == "run":
                out = service.chat_run(dict(payload), provider=provider)
            else:
                out = service.chat_stream(dict(payload), lambda *_: None, provider=provider)
            assert out["ok"] is True
            assert provider.n >= 1
            assert all(not (set(seen) & forbidden) for seen in provider.seen_tools)
            assert calls == {"memory_read": 0, "memory_write": 0, "remember": 0}
    assert confirm_calls == []
