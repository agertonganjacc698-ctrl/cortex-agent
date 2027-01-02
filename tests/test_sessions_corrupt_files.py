"""坏会话文件：改名保留、拒绝覆盖、不把读取路径带崩。

背景：`load()` 原先把「不存在 / JSON 坏 / 读失败」都压成 None，`append_turn` 再用
`load(sid) or {}` 当空会话整份覆盖 —— 一次断电留下的半截文件，下一轮就把整条历史
静默吃掉。这里钉住新的约定：

  · 坏文件改名成 `<id>.corrupt-<ts>.json` 保留，绝不删除、绝不覆盖；
  · load 明确区分「没有」（None）与「坏了」（CorruptSession）；
  · append_turn 在坏文件上拒绝写入；
  · 内容不是 dict 时也不抛 AttributeError；
  · 合法会话的行为完全不变。
"""
from __future__ import annotations

from pathlib import Path

import pytest


def _sessions_dir(cortex_home: Path) -> Path:
    return cortex_home / "sessions"


def _write_broken(sessions, sid: str, text: str = '{"id": "x", "messages": [{"role": "user"') -> Path:
    p = sessions.path_for(sid)
    p.write_text(text, encoding="utf-8")
    return p


# ── 坏文件：保留 + 拒绝覆盖 ─────────────────────────────────────────────────

def test_append_turn_refuses_to_overwrite_a_corrupt_session(cortex_home):
    from cortex_agent import sessions

    sid = "20261223-000000-000-corrupt"
    broken = '{"id": "' + sid + '", "messages": [{"role": "user", "content": "半截'
    p = _write_broken(sessions, sid, broken)

    with pytest.raises(sessions.SessionCorrupt):
        sessions.append_turn(sid, "sys", [{"role": "user", "content": "这一轮"}])

    # 原名不再留着：留着的话下一轮又会被当成空会话整份覆盖。
    assert not p.exists()
    kept = list(_sessions_dir(cortex_home).glob(f"{sid}.corrupt-*.json"))
    assert len(kept) == 1
    # 一个字都没丢，也没被新一轮的内容覆盖。
    assert kept[0].read_text(encoding="utf-8") == broken


def test_load_distinguishes_missing_from_corrupt(cortex_home):
    from cortex_agent import sessions

    assert sessions.load("no-such-session") is None          # 没有

    sid = "20261223-000000-001-corrupt"
    _write_broken(sessions, sid)
    got = sessions.load(sid)                                  # 坏了
    assert isinstance(got, sessions.CorruptSession)
    assert not got                                           # 老调用方的真值判断不变
    assert got["messages"] == [] and got["error"] == "session_corrupt"
    assert got["corrupt_path"] and Path(got["corrupt_path"]).exists()
    assert sessions.load(sid) is None                         # 已隔离，第二次就是真的没有


def test_quarantine_never_overwrites_an_existing_file(cortex_home, monkeypatch):
    from cortex_agent import sessions

    # 固定时间戳，先放一个同名的旧备份。
    monkeypatch.setattr(sessions.time, "time", lambda: 1_700_000_000.0)
    monkeypatch.setattr(sessions.time, "strftime", lambda fmt, tm: "20231114-221320")
    sid = "20261223-000000-005-dup"
    p = sessions.path_for(sid)
    taken = p.with_name(f"{sid}.corrupt-20231114-221320-000.json")
    taken.write_text("先到的备份", encoding="utf-8")
    p.write_text("{ 半截", encoding="utf-8")

    got = sessions.load(sid)
    assert isinstance(got, sessions.CorruptSession)
    assert taken.read_text(encoding="utf-8") == "先到的备份"       # 绝不覆盖
    assert Path(got["corrupt_path"]) != taken
    assert Path(got["corrupt_path"]).read_text(encoding="utf-8") == "{ 半截"


def test_quarantined_files_do_not_show_up_as_sessions(cortex_home):
    """隔离出来的 .corrupt-*.json 不能变成幽灵会话，更不能被 --continue 挑中。"""
    from cortex_agent import sessions

    sid = "20261223-000000-004-hidden"
    _write_broken(sessions, sid)
    assert isinstance(sessions.load(sid), sessions.CorruptSession)
    assert list(_sessions_dir(cortex_home).glob(f"{sid}.corrupt-*.json"))
    assert sessions.latest_id() is None
    assert sessions.listing() == []


# ── 不是 dict 的合法 JSON：不抛 AttributeError ──────────────────────────────

def test_non_dict_json_is_corrupt_and_never_attribute_errors(cortex_home):
    from cortex_agent import sessions

    # load：返回错误对象，而不是把 list 交给调用方去 .get。
    sid = "20261223-000000-002-list"
    _write_broken(sessions, sid, "[]")
    got = sessions.load(sid)
    assert isinstance(got, sessions.CorruptSession)
    assert got["messages"] == []

    # 内部只读入口（load(...) or {} → .get）也不能炸。
    sid_internal = "20261223-000000-007-list"
    _write_broken(sessions, sid_internal, "[]")
    assert sessions.current_turn_index(sid_internal) == -1
    assert sessions.turn_times(sid_internal) == []

    # append_turn：拒绝，而不是 AttributeError，也不是覆盖。
    sid2 = "20261223-000000-003-list"
    p = _write_broken(sessions, sid2, "[]")
    with pytest.raises(sessions.SessionCorrupt):
        sessions.append_turn(sid2, "sys", [{"role": "user", "content": "x"}])
    assert not p.exists()
    assert list(_sessions_dir(cortex_home).glob(f"{sid2}.corrupt-*.json"))


def test_an_unreadable_file_is_never_treated_as_empty(cortex_home, monkeypatch):
    from cortex_agent import sessions

    sid = "20261223-000000-006-locked"
    p = sessions.path_for(sid)
    p.write_text('{"messages": []}', encoding="utf-8")
    real_read = sessions.Path.read_text

    def locked(self, *a, **k):
        if self == p:
            raise PermissionError(13, "被占用")
        return real_read(self, *a, **k)

    monkeypatch.setattr(sessions.Path, "read_text", locked)
    got = sessions.load(sid)
    assert isinstance(got, sessions.CorruptSession) and not got
    with pytest.raises(sessions.SessionCorrupt):
        sessions.append_turn(sid, "sys", [{"role": "user", "content": "x"}])
    # 读失败不一定怪文件本身（可能只是被占用）：原文件原样不动。
    assert real_read(p, encoding="utf-8") == '{"messages": []}'


# ── 合法会话：行为完全不变 ─────────────────────────────────────────────────

def test_a_valid_session_still_saves_loads_and_appends(cortex_home):
    from cortex_agent import sessions

    sid = sessions.new_id()
    first = [{"role": "system", "content": "s"}, {"role": "user", "content": "第一问"}]
    sessions.save(sid, first, model="m")
    assert sessions.load(sid)["messages"] == first

    sessions.append_turn(sid, "sys", [{"role": "user", "content": "第二问"}])
    got = sessions.load(sid)
    assert isinstance(got, dict) and not isinstance(got, sessions.CorruptSession)
    assert [m["content"] for m in got["messages"]] == ["sys", "第一问", "第二问"]


# ── 非法 UTF-8 与 save/truncate 的写入保护 ──────────────────────────────────

def test_truncated_utf8_is_quarantined_like_broken_json(cortex_home):
    """断电截断多字节 UTF-8 与坏 JSON 同等处理：改名保留，原字节不丢。"""
    from cortex_agent import sessions

    sid = "20261223-000000-008-utf8"
    p = sessions.path_for(sid)
    raw = b'{"messages": [{"role": "user", "content": "\xe6\x97'
    p.write_bytes(raw)

    got = sessions.load(sid)
    assert isinstance(got, sessions.CorruptSession)
    assert got["corrupt_path"] and Path(got["corrupt_path"]).read_bytes() == raw
    assert not p.exists()


@pytest.mark.parametrize("op", ["save", "truncate"])
def test_save_and_truncate_refuse_corrupt_session(cortex_home, op):
    """save/truncate 与 append_turn 同口径：坏会话拒绝写入，原内容完整保留。"""
    from cortex_agent import sessions

    sid = f"20261223-000000-009-{op}"
    _write_broken(sessions, sid, "{ 半截")
    with pytest.raises(sessions.SessionCorrupt):
        if op == "save":
            sessions.save(sid, [{"role": "user", "content": "覆盖"}])
        else:
            sessions.truncate(sid, 0, 0)
    kept = list(_sessions_dir(cortex_home).glob(f"{sid}.corrupt-*.json"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{ 半截"


@pytest.mark.parametrize("op", ["save", "truncate"])
def test_save_and_truncate_refuse_unreadable_session(cortex_home, monkeypatch, op):
    """读被占用（PermissionError）时原文件不动，save/truncate 也不得覆盖它。"""
    from cortex_agent import sessions

    sid = f"20261223-000000-010-{op}"
    p = sessions.path_for(sid)
    original = '{"messages": [{"role": "user", "content": "重要历史"}]}'
    p.write_text(original, encoding="utf-8")
    real_read = sessions.Path.read_text

    def locked(self, *a, **k):
        if self == p:
            raise PermissionError(13, "被占用")
        return real_read(self, *a, **k)

    monkeypatch.setattr(sessions.Path, "read_text", locked)
    with pytest.raises(sessions.SessionCorrupt):
        if op == "save":
            sessions.save(sid, [{"role": "user", "content": "覆盖"}])
        else:
            sessions.truncate(sid, 0, 0)
    assert real_read(p, encoding="utf-8") == original
    assert not list(_sessions_dir(cortex_home).glob(f"{sid}.corrupt-*.json"))
