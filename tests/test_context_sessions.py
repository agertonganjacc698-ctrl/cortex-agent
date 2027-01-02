"""上下文压缩 + 会话持久化。"""
from __future__ import annotations

import copy
import json


class _FakeProvider:
    def __init__(self, summary="要点：ASIN B0X 否词3个；用户偏好保守。"):
        self.summary = summary
        self.seen = None
    def complete(self, system, user, **k):
        self.seen = (system, user)
        return self.summary


def test_should_compact_threshold(cortex_home):
    from cortex_agent import config, context
    assert context.DEFAULT_AUTO_COMPACT is True           # 默认主动压缩（对标 Claude）
    config.set_setting("auto_compact", False)
    assert context.should_compact(120000) is False        # 关时不自动压
    assert context.should_warn_compact(120000) is True    # 但仍会提示手动 /compact
    config.set_setting("auto_compact", True)
    assert context.should_compact(120000) is True         # 开时越过阈值即压
    assert context.should_compact(100) is False           # 未过阈值不压


def test_compact_replaces_history_no_tool_pairs(cortex_home):
    from cortex_agent import context
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "看下 B0X"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "1", "type": "function", "function": {"name": "run_patrol", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "1", "content": "巡检完成"},
        {"role": "assistant", "content": "有3个否词候选"},
        {"role": "user", "content": "执行吧"},
    ]
    prov = _FakeProvider()
    new, summary = context.compact(messages, prov, keep_recent=0)   # 0=全量摘要（旧行为）
    assert summary
    assert new[0]["role"] == "system"
    assert "摘要" in new[1]["content"]
    # 关键：压缩后不再含 tool 消息 / tool_calls（避免 OpenAI 配对错误）
    assert not any(m.get("role") == "tool" for m in new)
    assert not any(m.get("tool_calls") for m in new)


def test_compact_too_short_noop(cortex_home):
    from cortex_agent import context
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]
    new, summary = context.compact(messages, _FakeProvider())
    assert new == messages and summary == ""


def _tool_call_msg(cid: str) -> dict:
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]}


def test_compact_keeps_recent_verbatim_and_pair_safe(cortex_home):
    """保留最近 N 条原文；naive 切点落在 tool 上时回退到其 assistant(tool_calls)。"""
    from cortex_agent import context
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "旧1"},
        {"role": "assistant", "content": "旧2"},
        {"role": "user", "content": "旧3"},
        {"role": "assistant", "content": "旧4"},
        _tool_call_msg("t1"),                                   # ← 回退应停在这
        {"role": "tool", "tool_call_id": "t1", "content": "结果A"},
        {"role": "tool", "tool_call_id": "t1", "content": "结果B"},
        {"role": "assistant", "content": "近1"},
        {"role": "user", "content": "近2"},
    ]
    prov = _FakeProvider()
    # history 共 9 条，keep_recent=3 的 naive 切点是第二个 tool → 必须回退到 tool_calls
    new, summary = context.compact(messages, prov, keep_recent=3)
    assert summary
    # 保留段以 assistant(tool_calls) 开头，配对完整
    kept = new[3:]                       # [system, 摘要user, 确认assistant] 之后
    assert kept[0].get("tool_calls")
    assert [m.get("role") for m in kept] == ["assistant", "tool", "tool", "assistant", "user"]
    assert kept == messages[5:]          # 逐字保留原文
    # 摘要段（旧1..旧4）不含 tool 残留：每条 tool 前都有它的 assistant.tool_calls
    for i, m in enumerate(new):
        if m.get("role") == "tool":
            prev = new[i - 1]
            assert prev.get("tool_calls") or prev.get("role") == "tool"


def test_compact_keep_recent_from_config(cortex_home):
    """默认参数读 compact_keep_recent 配置键。"""
    from cortex_agent import config, context
    config.set_setting("compact_keep_recent", 2)
    messages = [{"role": "system", "content": "s"}] + \
        [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(8)]
    new, summary = context.compact(messages, _FakeProvider())
    assert summary
    assert new[-2:] == messages[-2:]     # 保留最近 2 条原文


def test_compact_short_history_falls_back_to_full_summary(cortex_home):
    """扣掉保留段后可压部分不足 4 条、但历史本身够长（防溢出场景）→ 退回全量摘要。"""
    from cortex_agent import context
    messages = [{"role": "system", "content": "s"}] + \
        [{"role": "user", "content": f"m{i}"} for i in range(5)]
    new, summary = context.compact(messages, _FakeProvider(), keep_recent=3)
    assert summary
    assert len(new) == 3                 # system + 摘要 + 确认（无保留段）


def test_compact_provider_failure_returns_original(cortex_home):
    from cortex_agent import context

    class _Boom:
        def complete(self, *a, **k):
            raise RuntimeError("llm down")

    messages = [{"role": "system", "content": "s"}] + \
        [{"role": "user", "content": f"m{i}"} for i in range(10)]
    new, summary = context.compact(messages, _Boom(), keep_recent=2)
    assert new == messages and summary == ""


def test_sessions_save_load_latest(cortex_home):
    from cortex_agent import sessions
    sid = sessions.new_id()
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "看广告"}]
    sessions.save(sid, msgs, model="deepseek-chat", usage={"cost": 0.01, "turns": 1})
    loaded = sessions.load(sid)
    assert loaded["messages"] == msgs and loaded["model"] == "deepseek-chat"
    assert sessions.latest_id() == sid
    lst = sessions.listing()
    assert lst and lst[0]["id"] == sid and "看广告" in lst[0]["preview"]


def test_sessions_new_id_is_unique(cortex_home):
    from cortex_agent import sessions

    ids = {sessions.new_id() for _ in range(20)}
    assert len(ids) == 20


def test_sessions_load_missing(cortex_home):
    from cortex_agent import sessions
    assert sessions.load("nope-does-not-exist") is None


# ── 会话 id 是不可信输入 ────────────────────────────────────────────────────
# session_id 直接拼进文件名，而它是**调用方给的**（serve 的 payload.session_id、
# 导入接口的 id）。曾实测可打通：往 /v1/chat/sessions POST 一个
# id="../../../tmp/PWNED"，daemon（常以 root 跑）就在会话目录之外写出了文件。

def test_path_for_rejects_traversal(tmp_path, monkeypatch):
    import pytest

    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    for bad in ["../../../../tmp/PWNED", "/tmp/PWNED", "..", "a/b", "a\\b", "", "x" * 200]:
        with pytest.raises(ValueError):
            sessions.path_for(bad)


def test_path_for_accepts_real_ids(tmp_path, monkeypatch):
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    # new_id() 的产物、以及更老的不带随机后缀的历史 id，都必须继续可用
    assert sessions.path_for(sessions.new_id()).parent == tmp_path
    assert sessions.path_for("20260617-120252").name == "20260617-120252.json"
    assert sessions.path_for("imp-assistant-1743001").name == "imp-assistant-1743001.json"


def test_save_refuses_to_write_outside_the_sessions_dir(tmp_path, monkeypatch):
    import pytest

    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    with pytest.raises(ValueError):
        sessions.save("../escaped", [{"role": "user", "content": "x"}])
    assert not (tmp_path.parent / "escaped.json").exists()


def test_load_and_delete_treat_bad_ids_as_missing(tmp_path, monkeypatch):
    """查询语义：非法 id 等同"查无此会话"，不该把异常甩给调用方。"""
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    assert sessions.load("../../etc/passwd") is None
    assert sessions.delete("../../etc/passwd") is False


# ── 并发落盘 ────────────────────────────────────────────────────────────────
# 一轮的流程是"开始读全部历史 → 跑 → 结束写回全部"。两个标签页同时在一条会话里
# 发消息，各自读到那一刻的历史，结束时各自写回自己那份 —— 后写的赢，先写的整轮
# （连问带答）就没了，而且**没有任何报错**。实测复现过。

def test_append_turn_keeps_both_concurrent_turns(tmp_path, monkeypatch):
    import threading

    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    sid = "20260808-000000-000-abcd"
    sessions.save(sid, [{"role": "system", "content": "sys"},
                        {"role": "user", "content": "第一轮"},
                        {"role": "assistant", "content": "答一"}])

    start = threading.Barrier(2)

    def turn(tag):
        # 模拟真实流程：先读历史，再（并发地）写回自己这一轮
        base = sessions.load(sid)["messages"]
        start.wait()
        sessions.append_turn(sid, "sys", [
            {"role": "user", "content": f"问-{tag}"},
            {"role": "assistant", "content": f"答-{tag}"},
        ])
        return len(base)

    threads = [threading.Thread(target=turn, args=(t,)) for t in ("甲", "乙")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    msgs = sessions.load(sid)["messages"]
    users = [m["content"] for m in msgs if m["role"] == "user"]
    # 顺序按落盘先后交错，但**一条都不能少**
    assert sorted(users) == sorted(["第一轮", "问-甲", "问-乙"]), users
    assert len([m for m in msgs if m["role"] == "assistant"]) == 3
    assert msgs[0]["role"] == "system" and len(msgs) == 7


def test_append_turn_refreshes_the_system_prompt(tmp_path, monkeypatch):
    """system 是这一轮的运行时上下文（带着当前技能/知识注入），要用新的那份。"""
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    sid = "20260808-000000-000-abce"
    sessions.save(sid, [{"role": "system", "content": "旧"},
                        {"role": "user", "content": "上一轮"}])
    sessions.append_turn(sid, "新", [{"role": "user", "content": "这一轮"}])
    msgs = sessions.load(sid)["messages"]
    assert msgs[0] == {"role": "system", "content": "新"}
    assert [m["content"] for m in msgs if m["role"] == "user"] == ["上一轮", "这一轮"]


def test_append_turn_creates_the_session_when_absent(tmp_path, monkeypatch):
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    sid = "20260808-000000-000-abcf"
    sessions.append_turn(sid, "sys", [{"role": "user", "content": "第一句"}])
    msgs = sessions.load(sid)["messages"]
    assert msgs[0]["role"] == "system" and msgs[1]["content"] == "第一句"


def test_append_turn_preserves_the_original_created_time(tmp_path, monkeypatch):
    """创建时间是会话的身份之一，后续轮次不该把它刷成"刚刚"。"""
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    sid = "20260808-000000-000-abd0"
    sessions.save(sid, [{"role": "user", "content": "x"}], created=1000.0)
    sessions.append_turn(sid, "sys", [{"role": "user", "content": "y"}], created=9999.0)
    assert sessions.load(sid)["created"] == 1000.0


def test_windows_reserved_device_names_are_rejected(tmp_path, monkeypatch):
    """`NUL.json` 在 Windows 上**就是空设备**：会话写进去内容直接消失，还不报错。
    `CON` 会去开控制台。这些全是合法字符，字符集守卫拦不住。

    无论当前跑在哪个系统都要拒 —— 会话文件会跟着备份/同步挪到 Windows 机器上，
    daemon 本身也支持 Windows。只在 nt 上拦，等于放任生成一批到了 Windows 才炸的 id。
    """
    import pytest

    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    for name in ["NUL", "CON", "PRN", "AUX", "COM1", "LPT9", "nul", "Con", "com1"]:
        assert sessions.is_safe_id(name) is False, name
        with pytest.raises(ValueError):
            sessions.path_for(name)


def test_only_exact_device_names_are_reserved(tmp_path, monkeypatch):
    """别误伤：只有**整个 id 等于**设备名才算，前缀像的不算。"""
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    for name in ["CONSOLE", "NULL", "com10", "COM", "LPT", "nul-1", "imp-brain-con"]:
        assert sessions.is_safe_id(name) is True, name


def test_temp_file_name_is_unique_per_writer(tmp_path, monkeypatch):
    """临时文件名不能是固定的 `<id>.json.tmp`。

    两个**进程**同时写同一条会话（工作台的 serve + 一个 `cortex chat`）会写进同一个
    临时文件，互相踩出半截 JSON —— 进程内的会话锁管不到跨进程。
    """
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    seen = []
    real_write = sessions.Path.write_text

    def spy(self, *a, **k):
        if self.suffix == ".tmp":
            seen.append(self.name)
        return real_write(self, *a, **k)

    monkeypatch.setattr(sessions.Path, "write_text", spy)
    for _ in range(3):
        sessions.save("20260808-000000-000-aaaa", [{"role": "user", "content": "x"}])
    assert len(set(seen)) == 3, seen                       # 每次都不同
    assert not list(tmp_path.glob("*.tmp"))                # 也没留下垃圾


def test_save_retries_when_windows_holds_the_target_open(tmp_path, monkeypatch):
    """Windows 上 os.replace 会在别的进程正开着目标文件时抛 PermissionError
    （POSIX 从不会）。目标恰恰是会被并发读的会话文件，而 Windows 是主要用户环境
    —— 不重试的话，赶上一次就是这一轮的回答没落盘。"""
    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions.time, "sleep", lambda _s: None)
    calls = {"n": 0}
    real_replace = sessions.Path.replace

    def flaky(self, target):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError(13, "被占用")
        return real_replace(self, target)

    monkeypatch.setattr(sessions.Path, "replace", flaky)
    sessions.save("20260808-000000-000-aaaa", [{"role": "user", "content": "撑过去了"}])
    assert calls["n"] == 3
    assert sessions.load("20260808-000000-000-aaaa")["messages"][0]["content"] == "撑过去了"


def test_save_gives_up_cleanly_if_the_file_stays_locked(tmp_path, monkeypatch):
    """一直占着就得抛，但别把半截临时文件留在会话目录里。"""
    import pytest

    from cortex_agent import sessions

    monkeypatch.setattr(sessions, "_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sessions.Path, "replace",
                        lambda self, t: (_ for _ in ()).throw(PermissionError(13, "一直被占用")))
    with pytest.raises(PermissionError):
        sessions.save("20260808-000000-000-aaaa", [{"role": "user", "content": "x"}])
    assert not list(tmp_path.glob("*.tmp"))


def test_sessions_id_survives_burst_generation(cortex_home):
    """同一毫秒内连开会话不能撞 id —— id 直接当文件名，撞了就是互相覆盖。

    随机段曾是 2 字节（65536 个取值），取 20 个约 0.3% 概率碰撞，
    表现为全量测试偶发变红。
    """
    from cortex_agent import sessions

    ids = {sessions.new_id() for _ in range(2000)}
    assert len(ids) == 2000
    assert all(sessions.is_safe_id(i) for i in ids)


class _CaptureProvider:
    def __init__(self):
        self.calls = []

    def _save(self, messages):
        self.calls.append(copy.deepcopy(messages))

    def chat(self, messages, tools=None, **kw):
        self._save(messages)
        return {"content": "完毕 [K1]", "tool_calls": []}

    def stream_chat(self, messages, tools=None, **kw):
        self._save(messages)
        yield {"type": "final", "content": "完毕 [K1]", "tool_calls": [], "usage": {}}


def _stub_service(monkeypatch):
    from cortex_agent import service as svc

    monkeypatch.setattr(svc.ops_bridge, "release", lambda *_a, **_k: None)
    monkeypatch.setattr(svc.memory_reflect, "maybe_reflect_async", lambda *_a, **_k: None)
    return svc


def _all_text(messages):
    out = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            out.extend(str(p.get("text") or "") for p in content
                       if isinstance(p, dict) and p.get("type") == "text")
    return "\n".join(out)


def _source():
    return [{"key": "K1", "id": "k-11", "title": "SC11来源"}]


def test_three_turns_keep_one_injection_per_turn_and_rewind(cortex_home, monkeypatch):
    from cortex_agent import checkpoints, sessions

    svc = _stub_service(monkeypatch)
    provider = _CaptureProvider()
    sid = sessions.new_id()
    msg = "请核对亚马逊广告活动 AC-1 的否词和预算建议"
    state = {"ev": "EVID_V1", "skill": "SKILL_V1", "page": "PAGE_1"}
    skill_calls = []

    class _Skill:
        def __init__(self, title):
            self.id = "sc11-demo"
            self.title = title
            self.domain = "ops"
            self.body = "自动技能正文"

    def fake_skill(query, limit=2, max_chars=1800):
        skill_calls.append((query, limit, max_chars))
        return (f"[skill:sc11-demo score=0.9] {state['skill']} 标题", ["sc11-demo"])

    monkeypatch.setattr(svc.skills, "context_for_query", fake_skill)
    monkeypatch.setattr(svc.skills, "get_skill",
                        lambda sid: _Skill(f"{state['skill']} 标题") if sid == "sc11-demo" else None)
    monkeypatch.setattr(svc.skills, "search",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("search")))

    def no_retrieval(*a, **k):
        raise AssertionError("provided evidence must not be re-retrieved")

    monkeypatch.setattr(svc.knowledge, "evidence_context", no_retrieval)

    def make_payload():
        return {"message": msg, "session_id": sid, "persist": True, "auto_skill": True,
                "ops_bridge": {"kind": "sc11-test"},
                "ops_context": {"board": "schedules", "marker": state["page"]},
                "inject_retrieval": True}

    assert svc._ops_unattended(make_payload()) is True

    def evidence():
        return {"text": f"{state['ev']} 证据正文", "citations": _source(),
                "should_retrieve": True, "risk": "low", "hits": [{"id": "h1"}]}

    for turn in range(1, 4):
        events = []
        res = svc.chat_stream(make_payload(), lambda ev, data: events.append((ev, data)),
                              provider=provider, evidence_result=evidence())
        assert res["ok"] and res["session_id"] == sid
        assert "[K1]" in res["text"]
        seen = provider.calls[-1]
        text = _all_text(seen)
        assert text.count("EVID_V1") == 1
        assert text.count("SKILL_V1") == 1
        assert text.count("PAGE_1") == 1
        assert len([m for m in seen if m.get("role") == "user"]) == turn
        assert all("message_format" not in m and "persisted_user_message" not in m
                   for m in seen)
        skill_events = [data for ev, data in events if ev == "skill_match"]
        assert len(skill_events) == 1
        skill_blob = json.dumps(skill_events[0], ensure_ascii=False)
        assert "sc11-demo" in skill_blob and state["skill"] in skill_blob
        public_blob = json.dumps(res["messages"], ensure_ascii=False)
        assert "EVID_V1" not in public_blob and "SKILL_V1" not in public_blob
        assert "PAGE_1" not in public_blob
        assert [m["content"] for m in res["messages"]
                if m.get("role") == "user"] == [msg] * turn
    assert len(skill_calls) == 3 and all(c[1] == 2 and c[2] == 1800
                                         for c in skill_calls)

    data = sessions.load(sid)
    assert sessions.is_separated_format(data)
    assert [m["content"] for m in data["messages"] if m.get("role") == "user"] == [msg] * 3
    blob = json.dumps(data["messages"], ensure_ascii=False)
    assert "EVID_V1" not in blob and "SKILL_V1" not in blob and "PAGE_1" not in blob

    state.update(ev="EVID_V2", skill="SKILL_V2", page="PAGE_2")
    events = []
    res = svc.chat_stream(make_payload(), lambda ev, data: events.append((ev, data)),
                          provider=provider, evidence_result=evidence())
    assert res["ok"] and res["session_id"] == sid
    assert "[K1]" in res["text"]
    text = _all_text(provider.calls[-1])
    assert text.count("EVID_V2") == 1 and text.count("SKILL_V2") == 1
    assert text.count("PAGE_2") == 1
    assert "EVID_V1" not in text and "SKILL_V1" not in text and "PAGE_1" not in text
    skill_events = [data for ev, data in events if ev == "skill_match"]
    assert len(skill_events) == 1
    assert "SKILL_V2" in json.dumps(skill_events[0], ensure_ascii=False)
    assert len(skill_calls) == 4
    public_blob = json.dumps(res["messages"], ensure_ascii=False)
    assert "EVID_V2" not in public_blob and "SKILL_V2" not in public_blob
    assert "PAGE_2" not in public_blob
    assert [m["content"] for m in sessions.load(sid)["messages"]
            if m.get("role") == "user"] == [msg] * 4

    rewound = checkpoints.rewind(sid, 1, files=False)
    assert rewound.get("prompt") == msg


def test_chat_run_evidence_result_gate_retry_and_failures(cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    provider = _CaptureProvider()
    msg = "请核对亚马逊广告活动 AC-1 的否词和预算建议"
    calls = {"n": 0}

    def fake_evidence(message, limit=4):
        calls["n"] += 1
        return {"text": "RETRIEVED_V1", "citations": _source(),
                "should_retrieve": True, "risk": "low", "hits": [{"id": "r1"}]}

    monkeypatch.setattr(svc.knowledge, "evidence_context", fake_evidence)
    monkeypatch.setattr(svc.skills, "context_for_query",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("auto skill")))

    class _Skill:
        title = "显式技能"
        domain = "ops"

    monkeypatch.setattr(svc.skills, "get_skill",
                        lambda sid: _Skill() if sid == "sc11-explicit" else None)
    monkeypatch.setattr(svc.skills, "render_skill", lambda _sk: "EXPLICIT_SKILL_BODY")

    sid = sessions.new_id()
    given = {"text": "GIVEN_V1", "citations": _source(),
             "should_retrieve": True, "risk": "medium", "hits": [{"id": "h1"}]}
    payload = {"message": msg, "session_id": sid, "persist": True,
               "evidence_result": {"text": "PAYLOAD_ONLY"}}
    res = svc.chat_run(payload, provider=provider, evidence_result=given)
    assert res["ok"] and res["session_id"] == sid
    assert "[K1]" in res["text"]
    assert calls["n"] == 0
    text = _all_text(provider.calls[-1])
    assert text.count("GIVEN_V1") == 1
    assert "RETRIEVED_V1" not in text and "PAYLOAD_ONLY" not in text
    assert [m["content"] for m in res["messages"]
            if m.get("role") == "user"] == [msg]
    assert "GIVEN_V1" not in json.dumps(res["messages"], ensure_ascii=False)
    assert [m["content"] for m in sessions.load(sid)["messages"]
            if m.get("role") == "user"] == [msg]

    res = svc.chat_run({"message": msg, "session_id": sid, "persist": True,
                        "skill": "sc11-explicit"}, provider=provider)
    assert res["ok"] and "[K1]" in res["text"]
    assert calls["n"] == 1
    text = _all_text(provider.calls[-1])
    assert "EXPLICIT_SKILL_BODY" in text and text.count("RETRIEVED_V1") == 1
    assert "GIVEN_V1" not in text

    res = svc.chat_run({"message": msg, "session_id": sid, "persist": True,
                        "inject_retrieval": False}, provider=provider,
                       evidence_result={"text": "BLOCKED_V2", "citations": []})
    assert res["ok"] and calls["n"] == 1
    text = _all_text(provider.calls[-1])
    assert "BLOCKED_V2" not in text and "RETRIEVED_V1" not in text

    res = svc.chat_run({"message": msg, "session_id": sessions.new_id(), "persist": True},
                       provider=provider,
                       evidence_result={"text": "", "citations": [], "hits": [],
                                        "should_retrieve": True, "risk": "none"})
    assert res["ok"] and calls["n"] == 1
    assert "Cortex 本地知识检索" not in _all_text(provider.calls[-1])

    res = svc.chat_run({"message": msg, "session_id": sessions.new_id(), "persist": True},
                       provider=provider,
                       evidence_result={"text": "NOT_QUERIED", "citations": _source(),
                                        "hits": [], "should_retrieve": False, "risk": "none"})
    assert res["ok"] and calls["n"] == 1
    assert "NOT_QUERIED" not in _all_text(provider.calls[-1])

    res = svc.chat_run({"message": msg, "session_id": sessions.new_id(), "persist": True},
                       provider=provider,
                       evidence_result={"error": "search_failed", "text": "STALE_TEXT",
                                        "citations": _source(), "hits": [{"id": "stale"}],
                                        "should_retrieve": True, "risk": "high"})
    assert res["ok"] and calls["n"] == 1
    text = _all_text(provider.calls[-1])
    assert "STALE_TEXT" not in text and "Cortex 本地知识检索" not in text

    def broken_evidence(*a, **k):
        calls["n"] += 1
        raise RuntimeError("retrieval down")

    monkeypatch.setattr(svc.knowledge, "evidence_context", broken_evidence)
    res = svc.chat_run({"message": msg, "session_id": sessions.new_id(), "persist": True},
                       provider=provider)
    assert res["ok"] and calls["n"] == 2
    assert "Cortex 本地知识检索" not in _all_text(provider.calls[-1])


def test_legacy_injected_session_is_isolated_and_archive_unchanged(cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    provider = _CaptureProvider()
    new_message = "请核对亚马逊广告活动 AC-1 的否词和预算建议"
    headers = (
        "[Cortex 本地知识检索 / 亚马逊知识证据]",
        "[Cortex Skill：本轮相关可复用流程]",
        "[Cortex 内置亚马逊知识库：本轮相关摘录]",
    )
    for idx, header in enumerate(headers):
        sid = f"legacy-injected-sc11-{idx}"
        text_part = f"旧问题\n\n{header}\nOLD_EVIDENCE"
        content = ([{"type": "text", "text": text_part},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
                   if idx == len(headers) - 1 else text_part)
        raw = {"id": sid, "created": 100.0, "updated": 200.0, "model": "old",
               "messages": [
                   {"role": "system", "content": "旧系统"},
                   {"role": "user", "content": content},
                   {"role": "assistant", "content": "旧回答"}],
               "usage": {}, "stats": {}, "steps": [], "skill_matches": [],
               "turn_times": [], "origin": "", "cwd": ""}
        path = sessions.path_for(sid)
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        before = path.read_bytes()
        events = []
        res = svc.chat_stream(
            {"message": new_message, "session_id": sid,
             "persist": True, "inject_retrieval": True,
             "history": [{"role": "user", "content": "HISTORY_OLD"}]},
            lambda ev, data: events.append((ev, data)), provider=provider,
            evidence_result={"text": "NEW_EVID", "citations": _source(),
                             "should_retrieve": True, "risk": "none", "hits": [{"id": "h1"}]})
        assert res["ok"] and res["session_id"] and res["session_id"] != sid
        assert path.read_bytes() == before
        text = _all_text(provider.calls[-1])
        assert "OLD_EVIDENCE" not in text and "旧问题" not in text
        assert "HISTORY_OLD" not in text and "NEW_EVID" in text
        start = next(data for ev, data in events if ev == "start")
        assert start["session_id"] == res["session_id"]
        new_data = sessions.load(res["session_id"])
        assert sessions.is_separated_format(new_data)
        assert [m["content"] for m in new_data["messages"] if m.get("role") == "user"] == [
            new_message]


def test_plain_legacy_history_and_tool_pairs_survive_and_literal_marker_roundtrip(
        cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    provider = _CaptureProvider()
    sid = "legacy-plain-sc11"
    old_messages = [
        {"role": "user", "content": "旧普通问题"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "工具回执原样"},
        {"role": "assistant", "content": "旧普通回答"},
    ]
    sessions.save(sid, old_messages)
    res = svc.chat_run(
        {"message": "继续问", "session_id": sid, "persist": True},
        provider=provider,
        evidence_result={"text": "", "citations": [], "should_retrieve": False,
                         "risk": "none", "hits": []})
    assert res["ok"] and res["session_id"] == sid
    seen = provider.calls[-1]
    assert any(m.get("role") == "user" and m.get("content") == "旧普通问题" for m in seen)
    call_msg = next(m for m in seen if m.get("tool_calls"))
    tool_msg = next(m for m in seen if m.get("role") == "tool")
    assert call_msg["tool_calls"] == old_messages[1]["tool_calls"]
    assert tool_msg["tool_call_id"] == "call_1" and tool_msg["content"] == "工具回执原样"
    data = sessions.load(sid)
    assert sessions.is_separated_format(data)
    assert [m["content"] for m in data["messages"] if m.get("role") == "user"] == [
        "旧普通问题", "继续问"]
    assert any(m.get("role") == "tool" and m.get("content") == "工具回执原样"
               for m in data["messages"])
    assert sessions.current_turn_index(sid) == 1
    listing = {row["id"]: row for row in sessions.listing()}
    assert listing[sid]["turns"] == 2 and listing[sid]["preview"].startswith("旧普通")

    literal_sid = sessions.new_id()
    literal = "原话保留：\n\n[工程上下文] 现在是 LITERAL_MARK"
    res = svc.chat_run({"message": literal, "session_id": literal_sid, "persist": True},
                       provider=provider,
                       evidence_result={"text": "EVID_LITERAL_ONE", "citations": _source(),
                                        "should_retrieve": True, "risk": "none", "hits": [{"id": "l1"}]})
    assert res["ok"] and res["session_id"] == literal_sid
    assert [m["content"] for m in res["messages"]
            if m.get("role") == "user"] == [literal]
    res = svc.chat_run({"message": "第二轮", "session_id": literal_sid, "persist": True},
                       provider=provider,
                       evidence_result={"text": "EVID_LITERAL_TWO", "citations": _source(),
                                        "should_retrieve": True, "risk": "none", "hits": [{"id": "l2"}]})
    assert res["ok"] and res["session_id"] == literal_sid
    assert [m["content"] for m in res["messages"]
            if m.get("role") == "user"] == [literal, "第二轮"]
    text = _all_text(provider.calls[-1])
    assert text.count("LITERAL_MARK") == 1
    assert "EVID_LITERAL_ONE" not in text and "EVID_LITERAL_TWO" in text
    data = sessions.load(literal_sid)
    assert [m["content"] for m in data["messages"] if m.get("role") == "user"] == [
        literal, "第二轮"]
    detail = svc._public_session_detail(data)
    assert any("LITERAL_MARK" in m["content"] for m in detail["messages"])
    rewound = svc.chat_rewind({"session_id": literal_sid, "turn": 0,
                               "expect": literal, "files": False})
    assert rewound.get("ok") and rewound.get("prompt") == literal


def test_attachments_and_multimodal_persist_without_reprocessing_images(
        cortex_home, monkeypatch):
    from cortex_agent import sessions, vision

    svc = _stub_service(monkeypatch)
    provider = _CaptureProvider()
    calls = {"n": 0}

    def fake_route(content, uris, _cfg, _note):
        calls["n"] += 1
        return content, list(uris), {"tier": "T1"}

    monkeypatch.setattr(vision, "route_images", fake_route)
    sid = sessions.new_id()
    payload = {
        "message": "看图说话",
        "session_id": sid,
        "persist": True,
        "images": ["data:image/png;base64,AAAA"],
        "attachments": [{"kind": "document", "name": "brief.txt",
                         "ref": "cortex-ref://doc-1", "text": "文档正文 REF_TEXT"}],
    }
    res = svc.chat_run(payload, provider=provider,
                       evidence_result={"text": "", "citations": [],
                                        "should_retrieve": False, "risk": "none", "hits": []})
    assert res["ok"] and calls["n"] == 1
    data = sessions.load(sid)
    user = next(m for m in data["messages"] if m.get("role") == "user")
    assert isinstance(user["content"], list)
    text = _all_text([user])
    assert "看图说话" in text and "REF_TEXT" in text and "cortex-ref://doc-1" in text
    assert any(p.get("type") == "image_url" for p in user["content"])
    res = svc.chat_run({"message": "继续", "session_id": sid, "persist": True},
                       provider=provider,
                       evidence_result={"text": "", "citations": [],
                                        "should_retrieve": False, "risk": "none", "hits": []})
    assert res["ok"] and calls["n"] == 1
    prior_user = next(m for m in provider.calls[-1] if m.get("role") == "user")
    assert isinstance(prior_user["content"], list) and "REF_TEXT" in _all_text([prior_user])


# ── A03 公开入口本轮材料策略 ────────────────────────────────────────────────
class _A03Provider:
    def __init__(self):
        self.calls = []

    def _record(self, messages, tools):
        names = []
        for item in tools or []:
            fn = item.get("function") if isinstance(item, dict) else None
            names.append(str((fn or {}).get("name") or ""))
        self.calls.append({
            "messages": copy.deepcopy(messages),
            "tool_names": names,
            "tool_count": len(tools or []),
            "tools_chars": len(json.dumps(tools or [], ensure_ascii=False)),
        })

    def _reply(self, messages):
        return {"content": "完成", "tool_calls": []}

    def chat(self, messages, tools=None, **kw):
        self._record(messages, tools)
        return self._reply(messages)

    def stream_chat(self, messages, tools=None, **kw):
        self._record(messages, tools)
        yield {"type": "final", **self._reply(messages), "usage": {}}


class _A03ToolProvider(_A03Provider):
    def _reply(self, messages):
        if not any(m.get("role") == "tool" for m in messages):
            return {"content": "", "tool_calls": [{
                "id": "call_a03",
                "name": "run_listing_audit",
                "arguments": {"title": "A03 标题", "bullets": "卖点一；卖点二"},
            }]}
        return {"content": "完成", "tool_calls": []}


def _a03_run(svc, entry, payload, provider, **kw):
    if entry == "run":
        return svc.chat_run(payload, provider=provider, **kw)
    events = []
    return svc.chat_stream(payload, lambda ev, data: events.append((ev, data)),
                           provider=provider, **kw)


def _a03_g0(message, sid, **extra):
    payload = {"message": message, "session_id": sid, "persist": False,
               "no_memory": True, "inject_retrieval": False,
               "auto_skill": False, "max_steps": 2}
    payload.update(extra)
    return payload


def _a03_watch_private(svc, monkeypatch):
    seen = {}

    def hook(obj, attr, value):
        def fn(*_a, **_k):
            seen[attr] = seen.get(attr, 0) + 1
            return value
        monkeypatch.setattr(obj, attr, fn)

    hook(svc.memory, "load_instructions", "PRIV_PROFILE")
    hook(svc.memory, "load_memory_digest", "PRIV_DIGEST")
    hook(svc.memory, "auto_recall_text", ("PRIV_RECALL", ["n1"]))
    hook(svc.memory, "index_turn", None)
    hook(svc.memory_store, "list_pending", [])
    hook(svc.memory_reflect, "maybe_reflect_async", None)
    hook(svc.knowledge, "evidence_context", {
        "text": "PRIV_EVIDENCE", "citations": [{"key": "K1"}],
        "should_retrieve": True, "risk": "low", "hits": [{"id": "h1"}]})
    hook(svc.skills, "context_for_query", ("PRIV_SKILL", ["sc1"]))
    hook(svc.skills, "get_skill", None)
    return seen


def test_a03_greeting_and_concept_strip_private_materials(cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    seen = _a03_watch_private(svc, monkeypatch)
    sid = sessions.new_id()
    saved_msgs = [
        {"role": "system", "content": "OLD_SYSTEM"},
        {"role": "user", "content": "请叫我小林"},
        {"role": "assistant", "content": "OLD_DIAG_ASSIST"},
        {"role": "user", "content": "帮我诊断店铺 B0SECRET 的广告"},
        {"role": "user", "content": "记住我的偏好"},
        {"role": "user", "content": "我是做什么的"},
        {"role": "tool", "content": "TOOL_SECRET"},
    ]
    sessions.save(sid, saved_msgs)
    for entry in ("run", "stream"):
        provider = _A03Provider()
        res = _a03_run(svc, entry, _a03_g0("在吗", sid), provider)
        assert res["ok"] and res["text"] == "完成"
        call = provider.calls[-1]
        text = _all_text(call["messages"])
        assert "请叫我小林" in text and "在吗" in text
        for bad in ("OLD_SYSTEM", "OLD_DIAG_ASSIST", "B0SECRET", "TOOL_SECRET",
                    "记住我的偏好", "我是做什么的",
                    "PRIV_PROFILE", "PRIV_DIGEST", "PRIV_EVIDENCE", "PRIV_SKILL"):
            assert bad not in text
        assert call["tool_names"] == [] and call["tool_count"] == 0
        assert "只读" in text and "批准" in text
        for bad in ("run_patrol", "code_search", "dispatch_subagent",
                    "KLIEOP 工作台 — 必须遵守"):
            assert bad not in text

    hid = sessions.new_id()
    for entry in ("run", "stream"):
        provider = _A03Provider()
        payload = _a03_g0("hello", hid, history=[
            {"role": "user", "content": "请叫我小林"},
            {"role": "assistant", "content": "OLD_HIST_ASSIST"},
            {"role": "user", "content": "诊断店铺 SECRET_HIST"},
            {"role": "tool", "content": "OLD_TOOL_HIST"},
        ])
        res = _a03_run(svc, entry, payload, provider)
        assert res["ok"]
        text = _all_text(provider.calls[-1]["messages"])
        assert "请叫我小林" in text and "hello" in text
        assert "OLD_HIST_ASSIST" not in text and "SECRET_HIST" not in text
        assert "OLD_TOOL_HIST" not in text

    for entry in ("run", "stream"):
        provider = _A03Provider()
        payload = _a03_g0("在吗", sid, ops_context={"page": "PAGE_SECRET"})
        _a03_run(svc, entry, payload, provider)
        text = _all_text(provider.calls[-1]["messages"])
        assert "请叫我小林" not in text and "PAGE_SECRET" not in text

    for entry in ("run", "stream"):
        for msg in ("库存周转率怎么定义", "什么是库存周转率", "ACOS 是什么意思"):
            provider = _A03Provider()
            payload = _a03_g0(
                msg, sessions.new_id(), auto_skill=True,
                system="CALLER_FREE_PAGE", skill="sc11-demo",
                ops_context={"page": "PAGE_SECRET", "board": "ops"},
                ops_bridge={"kind": "a03-test"},
                history=[{"role": "user", "content": "OLD_HISTORY_SECRET"}])
            res = _a03_run(svc, entry, payload, provider)
            assert res["ok"] and res["text"] == "完成"
            call = provider.calls[-1]
            text = _all_text(call["messages"])
            assert msg in text and "只读" in text
            for bad in ("CALLER_FREE_PAGE", "sc11-demo", "PAGE_SECRET",
                        "OLD_HISTORY_SECRET", "PRIV_PROFILE", "PRIV_DIGEST",
                        "PRIV_RECALL", "PRIV_EVIDENCE", "PRIV_SKILL",
                        "KLIEOP 工作台 — 必须遵守"):
                assert bad not in text
            assert "请叫我小林" not in text
    assert not seen, seen


def test_a03_default_private_reads_zero_and_normal_kept(cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    seen = _a03_watch_private(svc, monkeypatch)
    sid = sessions.new_id()
    sessions.save(sid, [{"role": "system", "content": "OLD_SYSTEM"},
                        {"role": "user", "content": "OLD_SHOP_SECRET"},
                        {"role": "assistant", "content": "OLD_ASSIST"}])
    for entry in ("run", "stream"):
        provider = _A03Provider()
        payload = {"message": "库存周转率怎么定义", "session_id": sid,
                   "auto_skill": True, "interactive": True}
        res = _a03_run(svc, entry, payload, provider)
        assert res["ok"]
        text = _all_text(provider.calls[-1]["messages"])
        assert "库存周转率怎么定义" in text
        for bad in ("OLD_SHOP_SECRET", "OLD_ASSIST", "PRIV_PROFILE", "PRIV_DIGEST",
                    "PRIV_RECALL", "PRIV_EVIDENCE", "PRIV_SKILL"):
            assert bad not in text
    assert not seen, seen
    assert sessions.load(sid) is not None

    seen.clear()
    for entry in ("run", "stream"):
        provider = _A03Provider()
        payload = {"message": "帮我诊断店铺库存和广告 ACOS 表现",
                   "session_id": sessions.new_id()}
        res = _a03_run(svc, entry, payload, provider)
        assert res["ok"]
        text = _all_text(provider.calls[-1]["messages"])
        assert "PRIV_DIGEST" in text
    assert seen.get("load_instructions", 0) >= 2
    assert seen.get("load_memory_digest", 0) >= 2

    seen.clear()
    for entry in ("run", "stream"):
        for msg in ("你好", "库存周转率怎么定义"):
            provider = _A03Provider()
            payload = {"message": msg, "session_id": sessions.new_id(),
                       "references": ["cortex-ref://doc-1"]}
            res = _a03_run(svc, entry, payload, provider)
            assert res["ok"]
            blob = _all_text(provider.calls[-1]["messages"])
            for bad in ("PRIV_PROFILE", "PRIV_DIGEST", "PRIV_RECALL",
                        "PRIV_EVIDENCE", "PRIV_SKILL"):
                assert bad not in blob
    assert not seen, seen

    for entry in ("run", "stream"):
        provider = _A03Provider()
        payload = _a03_g0(
            "请结合所附文档分析我的广告活动", sessions.new_id(),
            attachments=[{"kind": "document", "name": "doc.pdf",
                          "text": "SHARED_DOCUMENT", "ref": "cortex-ref://doc-1"}])
        res = _a03_run(svc, entry, payload, provider)
        assert res["ok"]
        text = _all_text(provider.calls[-1]["messages"])
        assert "SHARED_DOCUMENT" in text
        assert "请结合所附文档分析我的广告活动" in text

    seen.clear()
    for entry in ("run", "stream"):
        for msg in ("我是谁", "我是做什么的"):
            provider = _A03Provider()
            res = _a03_run(svc, entry, {"message": msg,
                                        "session_id": sessions.new_id()}, provider)
            assert res["ok"]
    assert seen.get("load_instructions", 0) >= 4


def test_a03_inventory_authorized_missing_and_denied(cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    seen = _a03_watch_private(svc, monkeypatch)
    ictx = {"scope": "scope-de-1", "marketplace": "DE", "sku": "DE-SKU-A03",
            "available": 0, "sales_window": "7d", "sales": 12,
            "inbound_qty": 0, "eta": None, "lead_days": 7,
            "source": "host", "version": 3,
            "profit": "FIN_SECRET", "nested": {"secret": "NESTED_SECRET"}}
    for entry in ("run", "stream"):
        for msg in ("德国站这款商品会断货吗", "德国站这款会断货吗",
                    "德国站这款商品会断货吗，替代品和利润影响如何"):
            provider = _A03Provider()
            payload = _a03_g0(
                msg, sessions.new_id(), system="PAGE_FREE_SECRET",
                skill="sc11-demo", ops_context={"page": "PAGE_SECRET"},
                history=[{"role": "user", "content": "HISTORY_SECRET"}])
            res = _a03_run(svc, entry, payload, provider,
                           authorized_scope="scope-de-1", inventory_context=ictx)
            assert res["ok"]
            text = _all_text(provider.calls[-1]["messages"])
            assert "SKU：DE-SKU-A03" in text
            assert "可用库存(available)：0" in text
            assert "在途数量(inbound_qty)：0" in text
            assert "窗口销量(sales)：12" in text
            assert "销售窗口(sales_window)：7d" in text
            assert "备货天数(lead_days)：7" in text
            assert "到货日期(eta)：未知（到货日期未知）" in text
            assert "FIN_SECRET" not in text and "NESTED_SECRET" not in text
            for bad in ("PAGE_FREE_SECRET", "PAGE_SECRET", "HISTORY_SECRET",
                        "sc11-demo", "PRIV_PROFILE", "PRIV_DIGEST",
                        "PRIV_EVIDENCE", "PRIV_SKILL", "KLIEOP 工作台 — 必须遵守"):
                assert bad not in text
            assert "DE-SKU-A03" not in json.dumps(res["messages"], ensure_ascii=False)

        provider = _A03Provider()
        res = _a03_run(
            svc, entry, _a03_g0("德国站这款会断货吗", sessions.new_id()),
            provider, authorized_scope="scope-de-1",
            inventory_context={**ictx, "eta": "2027-04-15"})
        assert res["ok"]
        eta_text = _all_text(provider.calls[-1]["messages"])
        assert "到货日期(eta)：2027-04-15" in eta_text
        assert "到货日期(eta)：未知" not in eta_text
        assert "到货日期未知" not in eta_text

        bool_ctx = {**ictx, "sku": "DE-SKU-BOOL", "available": True,
                    "sales": False, "inbound_qty": True}
        provider = _A03Provider()
        res = _a03_run(svc, entry, _a03_g0("德国站这款会断货吗", sessions.new_id()),
                       provider, authorized_scope="scope-de-1",
                       inventory_context=bool_ctx)
        assert res["ok"]
        bool_text = _all_text(provider.calls[-1]["messages"])
        assert "可用库存(available)：未知" in bool_text
        assert "窗口销量(sales)：未知" in bool_text
        assert "在途数量(inbound_qty)：未知" in bool_text
        assert "true" not in bool_text and "false" not in bool_text

        provider = _A03Provider()
        res = _a03_run(
            svc, entry,
            {"message": "德国站这款商品会断货吗", "session_id": sessions.new_id(),
             "persist": True, "inject_retrieval": False, "auto_skill": False,
             "max_steps": 2},
            provider, authorized_scope="scope-de-1", inventory_context=ictx)
        assert res["ok"] and "DE-SKU-A03" in _all_text(provider.calls[-1]["messages"])

        nested = {**ictx, "sku": "DE-SKU-NEST",
                  "available": {"secret": "NESTED_VALUE"}, "sales": ["x"]}
        provider = _A03Provider()
        res = _a03_run(svc, entry, _a03_g0("德国站这款会断货吗", sessions.new_id()),
                       provider, authorized_scope="scope-de-1", inventory_context=nested)
        assert res["ok"]
        text = _all_text(provider.calls[-1]["messages"])
        assert "可用库存(available)：未知" in text and "窗口销量(sales)：未知" in text
        assert "NESTED_VALUE" not in text

    deny = {**ictx, "sku": "DE-SKU-DENY", "available": 77,
            "eta": "2099-01-01", "source": "DENY_SOURCE"}
    deny_cases = [
        ("", deny, {}),
        ("scope-other", deny, {}),
        ("scope-de-1", {**deny, "marketplace": "US"}, {}),
        ("scope-de-1", {k: v for k, v in deny.items() if k != "sku"}, {}),
        ("scope-de-1", {**deny, "sku": True}, {}),
        ("", deny, {"scope": "scope-de-1", "authorized_scope": "scope-de-1",
                    "ops_context": {"scope": "scope-de-1", "marketplace": "DE"},
                    "ops_bridge": {"token": "scope-de-1", "store": "scope-de-1"},
                    "message": "德国站这款商品会断货吗 scope-de-1"}),
    ]
    for entry in ("run", "stream"):
        for auth, ctx_item, extra in deny_cases:
            provider = _A03Provider()
            payload = _a03_g0("德国站这款商品会断货吗", sessions.new_id())
            if extra:
                payload.update({k: v for k, v in extra.items() if k != "message"})
                payload["message"] = extra["message"]
            res = _a03_run(svc, entry, payload, provider,
                           authorized_scope=auth, inventory_context=ctx_item)
            assert res["ok"]
            text = _all_text(provider.calls[-1]["messages"])
            assert "资料不足" in text
            for bad in ("DE-SKU-DENY", "DENY_SOURCE", "2099-01-01", "77"):
                assert bad not in text
    assert not seen, seen


def test_a03_two_step_dispatch_keeps_tool_receipt(cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    orig = svc.agent_loop.dispatch_result
    log = []

    def dispatch(name, args, ctx, *a, **k):
        out = orig(name, args, ctx, *a, **k)
        log.append({"name": name, "args": copy.deepcopy(args), "result": out})
        return out

    monkeypatch.setattr(svc.agent_loop, "dispatch_result", dispatch)
    for entry in ("run", "stream"):
        log.clear()
        provider = _A03ToolProvider()
        payload = _a03_g0("请审计亚马逊 listing 标题和五点描述并给出合规修改建议",
                          sessions.new_id())
        res = _a03_run(svc, entry, payload, provider)
        assert res["ok"] and res["text"] == "完成"
        assert len(log) == 1 and log[0]["name"] == "run_listing_audit"
        args = log[0]["args"]
        assert isinstance(args, dict)
        assert args.get("title") == "A03 标题"
        assert args.get("bullets") == "卖点一；卖点二"
        result = log[0]["result"]
        assert result.ok is True
        assert len(provider.calls) == 2
        first, second = provider.calls
        assert "run_listing_audit" in first["tool_names"]
        assert first["tool_count"] > 0 and first["tools_chars"] > 0
        assert not any(m.get("role") == "tool" for m in first["messages"])
        tool_msgs = [m for m in second["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].get("tool_call_id") == "call_a03"
        assert tool_msgs[0].get("content") == result.text
        assert len(second["messages"]) > len(first["messages"])


def test_a03_restricted_short_system_and_page_schema_independent(cortex_home, monkeypatch):
    from cortex_agent import sessions

    svc = _stub_service(monkeypatch)
    seen = _a03_watch_private(svc, monkeypatch)
    seen_instructions = []
    orig_instruction = svc.structured.instruction
    monkeypatch.setattr(
        svc.structured, "instruction",
        lambda schema: (seen_instructions.append(schema), orig_instruction(schema))[1])
    monkeypatch.setattr(svc.structured, "coerce",
                        lambda text, schema, provider: {"answer": text})
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    for entry in ("run", "stream"):
        for msg in ("你好", "库存周转率怎么定义"):
            provider = _A03Provider()
            payload = {
                "message": msg, "session_id": sessions.new_id(), "persist": True,
                "auto_skill": True, "skill": "manual", "system": "SECRET",
                "task_id": "task-a03", "response_schema": schema,
                "ops_bridge": {"kind": "a03-test"},
                "ops_context": {"board": "schedules", "alias": "PAGE_SECRET"},
            }
            res = _a03_run(svc, entry, payload, provider)
            assert res.get("ok") is True
            assert res.get("structured") == {"answer": "完成"}
            call = provider.calls[-1]
            text = _all_text(call["messages"])
            assert msg in text and "只读" in text and "批准" in text
            assert "无人值守" in text and "只读取和出报告，要改的列成建议" in text
            for bad in ("PAGE_SECRET", "SECRET", "manual",
                        "KLIEOP 工作台 — 必须遵守", "run_patrol",
                        "code_search", "dispatch_subagent"):
                assert bad not in text
    assert len(seen_instructions) == 4
    assert not seen, seen

    for entry in ("run", "stream"):
        provider = _A03Provider()
        payload = _a03_g0(
            "每日广告巡检：检查 ACOS 和预算", sessions.new_id(),
            ops_bridge={"kind": "a03-test"},
            ops_context={"board": "schedules", "alias": "SCHED_PAGE"},
            system="CALLER_SCHED")
        res = _a03_run(svc, entry, payload, provider)
        assert res["ok"]
        text = _all_text(provider.calls[-1]["messages"])
        assert "KLIEOP 工作台 — 必须遵守" in text
        assert "无人值守" in text and "CALLER_SCHED" in text
