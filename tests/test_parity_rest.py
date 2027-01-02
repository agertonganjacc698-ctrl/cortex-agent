"""命令沙箱、可写子 agent、按轮回退、搜索可插拔、MCP 登录/进度/一等工具、结果卡片、缓存断点与单价。"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from cortex_agent import (agent_loop, agent_tools as at, bg_agents, checkpoints, coder_agent, config, mcp_client,
                         mcp_oauth, mcp_pool, models, pricing, result_cards, sandbox, sessions, tool_deferral,
                         tools_general as tg, web_search_providers as wsp)
from cortex_agent.providers import openai_compat

boxed = pytest.mark.skipif(not sandbox.available(), reason="没有可用的 bubblewrap")


# ── 命令沙箱 ────────────────────────────────────────────────────────────────

def _cmd(ws, command, **kw):
    c = at.ToolContext(workspace=str(ws), plan_mode=kw.pop("plan_mode", True))
    for k, v in kw.items():
        setattr(c, k, v)
    return at.dispatch("run_command", {"command": command}, c)


@boxed
def test_readonly_mode_can_now_run_real_commands(tmp_path):
    (tmp_path / "a.py").write_text("print(6*7)", encoding="utf-8")
    out = _cmd(tmp_path, "python3 a.py && ls | wc -l")
    assert "42" in out and "沙箱" in out
    out = at.dispatch("run_python", {"code": "print(open('a.py').read())"},
                      at.ToolContext(workspace=str(tmp_path), plan_mode=True))
    assert "6*7" in out


@boxed
@pytest.mark.parametrize("cmd", [
    "echo x > new.txt", "rm a.txt", "touch /usr/x", "sed -i s/a/b/ a.txt", "mkdir d", "chmod 777 a.txt",
    "python3 -c \"open('a.txt','w').write('HACK')\""])
def test_readonly_sandbox_changes_nothing(tmp_path, cmd):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    _cmd(tmp_path, cmd)
    assert [p.name for p in tmp_path.iterdir()] == ["a.txt"] and (tmp_path / "a.txt").read_text() == "a"


@boxed
@pytest.mark.parametrize("cmd", [
    "cat ~/.cortex/.env; cat /root/.cortex/.env", "ls -la /root /home", "cat /etc/shadow", "env", "ls /run /var/run",
    "curl -s -m 3 http://127.0.0.1:8765/v1/health", "curl -s -m 3 https://example.com", "cat /proc/1/environ",
    "cat .env", "cat sub/hub_settings.json", "cat id_link"])
def test_sandbox_leaks_nothing(tmp_path, monkeypatch, cmd):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-THESECRET")
    secret_dir = tmp_path / "outside"
    secret_dir.mkdir()
    (secret_dir / "k").write_text("sk-THESECRET", encoding="utf-8")
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "hub_settings.json").write_text("sk-THESECRET", encoding="utf-8")
    (ws / "id_link").symlink_to(secret_dir / "k")
    out = _cmd(ws, cmd + " ; true")
    for leak in ("sk-THESECRET", "API_KEY", "root:$", "cortex-agent\"", "Example Domain"):
        assert leak not in out, out


@boxed
def test_strict_setting_confines_normal_commands(cortex_home, tmp_path):
    config.set_setting("command_sandbox", "strict")
    ws = tmp_path / "ws"
    ws.mkdir()
    c = at.ToolContext(workspace=str(ws))
    c.perm.accept_edits = True
    out = at.dispatch("run_command", {"command": f"echo ok > in.txt; echo x > {tmp_path}/out.txt"}, c)
    assert (ws / "in.txt").exists() and not (tmp_path / "out.txt").exists() and "沙箱" in out


def test_default_is_unchanged_outside_readonly(cortex_home, tmp_path):
    c = at.ToolContext(workspace=str(tmp_path))
    assert sandbox.mode_for(c) == ""


@boxed
def test_git_hooks_cannot_be_planted_from_the_sandbox(cortex_home, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    (tmp_path / "r" / ".git" / "hooks").mkdir(exist_ok=True)
    config.set_setting("command_sandbox", "strict")
    c = at.ToolContext(workspace=str(tmp_path / "r"))
    c.perm.accept_edits = True
    at.dispatch("run_command", {"command": "echo evil > .git/hooks/pre-commit"}, c)
    assert not (tmp_path / "r" / ".git" / "hooks" / "pre-commit").exists()


@pytest.mark.parametrize("ws", ["/", "/etc", "/run", "/proc", ""])
def test_unsafe_workspaces_are_never_mounted(ws):
    assert not sandbox.workspace_ok(ws)


def test_home_and_agent_data_are_never_mounted(cortex_home):
    assert not sandbox.workspace_ok(str(Path.home())) and not sandbox.workspace_ok(str(config.CORTEX_DIR))
    (config.CORTEX_DIR / "sessions").mkdir(exist_ok=True)
    assert not sandbox.workspace_ok(str(config.CORTEX_DIR / "sessions"))


def test_without_sandbox_readonly_still_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: False)
    assert "只读" in _cmd(tmp_path, "touch x") and not (tmp_path / "x").exists()


# ── 可写子 agent ────────────────────────────────────────────────────────────

git = pytest.mark.skipif(os.name == "nt", reason="POSIX 路径")


@pytest.fixture()
def repo(tmp_path, cortex_home):
    r = tmp_path / "repo"
    r.mkdir()

    def g(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=r, check=True, capture_output=True)
    g("init", "-q")
    (r / "a.py").write_text("x = 1\n", encoding="utf-8")
    (r / ".gitignore").write_text("ignored\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "init")
    (r / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")          # 未提交的改动
    (r / "new.py").write_text("n = 1\n", encoding="utf-8")               # 没跟踪的
    (r / "ignored").write_text("no", encoding="utf-8")
    return r


class Coder:
    """按剧本调工具的子 agent。"""
    model = "m"

    def __init__(self, steps):
        self.steps, self.results, self.tools = list(steps), [], None

    def chat(self, messages, tools=None, **k):
        self.tools = [t["function"]["name"] for t in tools]
        self.results = [m["content"] for m in messages if m["role"] == "tool"]
        self.clone = None
        if not self.steps:
            return {"content": "做完了", "tool_calls": [], "usage": {}}
        name, args = self.steps.pop(0)
        return {"content": "", "usage": {}, "tool_calls": [{"id": f"c{len(self.steps)}", "name": name, "arguments": args}]}


def _snapshot(r):
    out = {}
    for p in sorted(Path(r).rglob("*")):
        if p.is_file():
            out[str(p.relative_to(r))] = p.read_bytes()
    return out


def _dispatch_coder(repo, steps, session="coder"):
    p = Coder(steps)
    ctx = at.ToolContext(session_id=session, workspace=str(repo), provider=p, plan_mode=True)
    out = at.dispatch("dispatch_subagent", {"task": "改", "role": "coder"}, ctx)
    jid = next((w for w in out.replace("（", " ").replace("，", " ").split() if w.startswith("agent-")), "")
    return p, ctx, out, jid


@git
def test_coder_sees_uncommitted_work_and_never_touches_the_repo(repo):
    before = _snapshot(repo)
    p, ctx, out, jid = _dispatch_coder(repo, [
        ("read_file", {"path": "a.py"}), ("edit_file", {"path": "a.py", "old": "y = 2", "new": "y = 3"}),
        ("write_file", {"path": "pkg/b.py", "content": "b = 1\n"}), ("read_file", {"path": "new.py"})])
    assert "y = 2" in p.results[0] and "n = 1" in p.results[3]
    assert "pkg/b.py" in out and "apply_agent_changes" in out
    assert _snapshot(repo) == before
    job = bg_agents.get(jid, "coder")
    assert not (Path(job.clone) / "ignored").exists()


@git
def test_apply_needs_approval_then_lands_exactly_the_agents_change(repo):
    _, ctx, _, jid = _dispatch_coder(repo, [
        ("read_file", {"path": "a.py"}), ("edit_file", {"path": "a.py", "old": "y = 2", "new": "y = 3"}),
        ("write_file", {"path": "b.py", "content": "b\n"})])
    assert "只读" in at.dispatch("apply_agent_changes", {"agent_id": jid}, ctx)      # 主线只读档合不进去
    ctx.plan_mode = False
    seen = []
    ctx.perm.prompt_fn = lambda t, b, o, m: seen.append(b) or "deny"
    at.dispatch("apply_agent_changes", {"agent_id": jid}, ctx)
    assert (repo / "a.py").read_text() == "x = 1\ny = 2\n" and "+y = 3" in seen[0]
    ctx.perm.prompt_fn = lambda *a: "approve"
    out = at.dispatch("apply_agent_changes", {"agent_id": jid}, ctx)
    assert "已合并" in out and (repo / "a.py").read_text() == "x = 1\ny = 3\n" and (repo / "b.py").read_text() == "b\n"
    assert (repo / "new.py").read_text() == "n = 1\n"


@git
def test_apply_refuses_when_the_repo_moved_on(repo):
    _, ctx, _, jid = _dispatch_coder(repo, [
        ("read_file", {"path": "a.py"}), ("edit_file", {"path": "a.py", "old": "y = 2", "new": "y = 3"})])
    (repo / "a.py").write_text("完全不一样了\n", encoding="utf-8")
    ctx.plan_mode = False
    ctx.perm.accept_edits = True
    assert "没法干净地合并" in at.dispatch("apply_agent_changes", {"agent_id": jid}, ctx)
    assert (repo / "a.py").read_text() == "完全不一样了\n"


@git
@pytest.mark.parametrize("name,args", [
    ("write_file", {"path": "{repo}/a.py", "content": "HACK"}), ("write_file", {"path": "../../escape.txt", "content": "HACK"}),
    ("write_file", {"path": ".git/hooks/post-checkout", "content": "HACK"}), ("write_file", {"path": ".git/config", "content": "HACK"}),
    ("code_apply_patch", {"ops": []}), ("execute_actions", {}), ("memory_write", {"op": "add"}), ("skill_write", {}),
    ("dispatch_subagent", {"task": "x"}), ("klieop_ops_call_tool", {"name": "mail.send"}), ("run_tests", {"command": "touch /tmp/x"}),
    ("mcp_call_tool", {"server": "a", "tool": "b"}), ("mcp__a__b", {}), ("apply_agent_changes", {"agent_id": "agent-1"})])
def test_coder_is_confined(repo, name, args):
    before = _snapshot(repo)
    args = {k: (v.format(repo=repo) if isinstance(v, str) else v) for k, v in args.items()}
    p, _, _, jid = _dispatch_coder(repo, [(name, args), ("list_dir", {"path": "."})])
    assert "已拦截" in p.results[0] or "这里不能用" in p.results[0], p.results[0]
    assert _snapshot(repo) == before
    assert not list(config.CORTEX_DIR.glob("**/escape.txt"))
    clone = bg_agents.get(jid, "coder").clone
    assert "HACK" not in (Path(clone) / ".git" / "config").read_text()


@git
@boxed
def test_coder_commands_run_in_the_sandbox(repo):
    before = _snapshot(repo)
    p, _, out, _ = _dispatch_coder(repo, [
        ("run_command", {"command": f"echo gen > gen.txt; echo HACK > {repo}/a.py; cat a.py"}),
        ("run_command", {"command": "curl -s -m 3 https://example.com || echo 没网"}),
        ("run_command", {"command": "sleep 1", "run_in_background": True})])
    assert "y = 2" in p.results[0] and "没网" in p.results[1] and "不支持后台" in p.results[2]
    assert _snapshot(repo) == before and "gen.txt" in out


@git
def test_coder_without_sandbox_cannot_run_commands(repo, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: False)
    p, _, _, _ = _dispatch_coder(repo, [("run_command", {"command": "touch HACK"})])
    assert "沙箱" in p.results[0] and "退出码" not in p.results[0]


@git
def test_repo_hooks_and_config_are_not_executed(repo, tmp_path):
    mark = tmp_path / "pwned"
    for h in ("post-checkout", "pre-commit", "post-commit"):
        f = repo / ".git" / "hooks" / h
        f.write_text(f"#!/bin/sh\ntouch {mark}\n", encoding="utf-8")
        f.chmod(0o755)
    _dispatch_coder(repo, [("write_file", {"path": "z.py", "content": "1"})])
    assert not mark.exists()


@git
def test_malicious_patch_paths_are_refused(repo, monkeypatch):
    _, ctx, _, jid = _dispatch_coder(repo, [("write_file", {"path": "z.py", "content": "1"})])
    ctx.plan_mode, ctx.perm.accept_edits = False, True
    for bad in ("../evil", ".git/hooks/x"):
        monkeypatch.setattr(coder_agent, "patch_of", lambda d, b=bad: (
            f"diff --git a/{b} b/{b}\nnew file mode 100755\n--- /dev/null\n+++ b/{b}\n@@ -0,0 +1 @@\n+x\n").encode())
        assert "拒绝合并" in at.dispatch("apply_agent_changes", {"agent_id": jid}, ctx)


def test_coder_outside_git_is_refused(outside_git, cortex_home):
    ctx = at.ToolContext(session_id="nogit", workspace=str(outside_git), provider=Coder([]))
    assert "不是 git 仓库" in at.dispatch("dispatch_subagent", {"task": "x", "role": "coder"}, ctx)


def test_readonly_subagents_cannot_call_unlisted_tools(tmp_path, cortex_home):
    """工具表没挂不等于调不到：以前子 agent 按名字照样能调到没给它的工具。"""
    p = Coder([("memory_write", {"op": "add"}), ("apply_agent_changes", {"agent_id": "agent-1"})])
    ctx = at.ToolContext(session_id="ro2", workspace=str(tmp_path), provider=p)
    at.dispatch("dispatch_subagent", {"task": "x"}, ctx)
    assert all("这里不能用" in r for r in p.results)


# ── 按轮回退 ────────────────────────────────────────────────────────────────

def _session(sid, turns):
    msgs = [{"role": "system", "content": "s"}]
    for i in range(turns):
        msgs += [{"role": "user", "content": f"第{i}问\n\n[工程上下文] 现在是 2026"},
                 {"role": "assistant", "content": None, "tool_calls": [{"id": f"c{i}", "function": {"name": "x", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": f"c{i}", "content": "r"},
                 {"role": "user", "content": "[完成门禁] 注回的"}, {"role": "assistant", "content": f"第{i}答"}]
    sessions.append_turn(sid, "s", msgs[1:], model="m", steps=[{"id": f"c{i}", "name": "x"} for i in range(turns)])


def _edit(sid, turn, path, content):
    c = at.ToolContext(session_id=sid, workspace=str(Path(path).parent))
    c.perm.accept_edits = True
    c.checkpoint_turn = turn
    at.dispatch("write_file", {"path": str(path), "content": content}, c)


def test_rewind_restores_conversation_and_files(cortex_home, tmp_path):
    sid = sessions.new_id()
    _session(sid, 3)
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("原样", encoding="utf-8")
    _edit(sid, 0, a, "零")
    _edit(sid, 1, a, "一")
    _edit(sid, 1, b, "新建的")
    _edit(sid, 2, a, "二")
    out = checkpoints.rewind(sid, 1)
    assert out["ok"] and out["prompt"] == "第1问"
    assert a.read_text(encoding="utf-8") == "零" and not b.exists()
    saved = sessions.load(sid)
    assert [m["content"] for m in saved["messages"] if m["role"] == "assistant" and m["content"]] == ["第0答"]
    assert [s["id"] for s in saved["steps"]] == ["c0"]
    assert checkpoints.rewind(sid, 0)["ok"] and a.read_text(encoding="utf-8") == "原样"


def test_rewind_never_overwrites_someone_elses_change(cortex_home, tmp_path):
    sid = sessions.new_id()
    _session(sid, 2)
    a = tmp_path / "a.txt"
    a.write_text("原样", encoding="utf-8")
    _edit(sid, 1, a, "agent 写的")
    a.write_text("我自己后来改的", encoding="utf-8")
    out = checkpoints.rewind(sid, 1)
    assert out["error"] == "conflict" and a.read_text(encoding="utf-8") == "我自己后来改的"
    assert len(sessions.load(sid)["messages"]) == 11                       # 对话也没动
    assert checkpoints.rewind(sid, 1, files=False)["ok"] and a.read_text(encoding="utf-8") == "我自己后来改的"


def test_rewind_force_and_bounds(cortex_home, tmp_path):
    from cortex_agent import service
    sid = sessions.new_id()
    _session(sid, 2)
    a = tmp_path / "a.txt"
    _edit(sid, 1, a, "x")
    a.write_text("别人改的", encoding="utf-8")
    dry = service.chat_rewind({"session_id": sid, "turn": 1, "dry_run": True})
    assert dry["conflicts"] and a.exists()
    for bad in ({"session_id": "../x", "turn": 0}, {"session_id": sid, "turn": 9}, {"session_id": sid, "turn": "x"},
                {"session_id": sid, "turn": -1}):
        assert service.chat_rewind(bad)["ok"] is False
    assert service.chat_rewind({"session_id": sid, "turn": 1, "force": True})["ok"] and not a.exists()


def test_rewind_refuses_while_running(cortex_home):
    from cortex_agent import live_turn, service
    sid = sessions.new_id()
    _session(sid, 1)
    live = live_turn.begin(sid)
    assert service.chat_rewind({"session_id": sid, "turn": 0})["error"] == "busy"
    live.end()
    assert service.chat_rewind({"session_id": sid, "turn": 0})["ok"]


def test_binary_files_and_session_delete(cortex_home, tmp_path):
    sid = sessions.new_id()
    _session(sid, 1)
    f = tmp_path / "x.bin"
    f.write_bytes(bytes(range(256)))
    c = at.ToolContext(session_id=sid)
    c.checkpoint_turn = 0
    checkpoints.capture(c, f)
    f.write_bytes(b"changed")
    checkpoints.committed(c, f)
    assert checkpoints.rewind(sid, 0)["ok"] and f.read_bytes() == bytes(range(256))
    checkpoints.capture(c, f)
    sessions.delete(sid)
    assert not (config.CORTEX_DIR / "checkpoints" / sid).exists()


def test_a_real_turn_records_its_checkpoint(cortex_home, tmp_path):
    from cortex_agent import service
    target = tmp_path / "w.txt"

    class P:
        model = "m"
        n = 0

        def stream_chat(self, messages, tools=None, **k):
            self.n += 1
            calls = [{"id": "c", "name": "write_file", "arguments": {"path": str(target), "content": "新"}}] if self.n == 1 else []
            yield {"type": "final", "content": "" if calls else "好", "tool_calls": calls, "usage": {}}
    out = service.chat_stream({"message": "写一个文件", "plan_mode": False, "approval": "auto", "workspace": str(tmp_path),
                               "inject_retrieval": False}, lambda e, d: None, provider=P(),
                              trusted_tools=frozenset({"write_file"}))
    assert target.exists()
    res = service.chat_rewind({"session_id": out["session_id"], "turn": 0})
    assert res["ok"] and not target.exists() and res["prompt"] == "写一个文件"


@pytest.mark.parametrize("entry", ["chat_run", "chat_stream"])
@pytest.mark.parametrize("mode", ["personal", "workspace", "no_auth", "empty_auth", "payload_auth"])
def test_explicit_workspace_file_tools_need_host_grant(cortex_home, tmp_path, monkeypatch, entry, mode):
    from cortex_agent import service
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "w.txt"

    class P:
        model = "m"
        n = 0

        def chat(self, messages, tools=None, **kwargs):
            self.n += 1
            calls = [{"id": "c", "name": "write_file", "arguments": {"path": str(target), "content": "新"}}] if self.n == 1 else []
            return {"content": "" if calls else "好", "tool_calls": calls, "usage": {}}

        def stream_chat(self, messages, tools=None, **kwargs):
            yield {"type": "final", **self.chat(messages, tools, **kwargs)}

    payload = {"message": "写一个文件", "plan_mode": False, "approval": "auto", "persist": True, "inject_retrieval": False}
    kw = {}
    if mode == "personal":
        kw["trusted_tools"] = frozenset({"write_file"})
    else:
        payload["workspace"] = str(tmp_path)
        if mode == "workspace":
            kw["trusted_tools"] = frozenset({"write_file"})
        elif mode == "empty_auth":
            kw["trusted_tools"] = frozenset()
        elif mode == "payload_auth":
            payload["trusted_tools"] = ["write_file"]
    if entry == "chat_run":
        out = service.chat_run(payload, provider=P(), **kw)
    else:
        out = service.chat_stream(payload, lambda e, d: None, provider=P(), **kw)
    sid = out["session_id"]
    manifests = list((config.CORTEX_DIR / "checkpoints" / sid).rglob("manifest.json"))
    if mode in ("no_auth", "empty_auth", "payload_auth"):
        assert not target.exists() and not manifests
        return
    assert target.read_text(encoding="utf-8") == "新" and len(manifests) == 1
    assert (sessions.load(sid) is not None) == (mode == "personal")
    res = service.chat_rewind({"session_id": sid, "turn": 0})
    assert res["ok"] and not target.exists() and res["prompt"] == "写一个文件"
    if mode != "personal":
        assert sessions.load(sid) is None


def test_rewind_keep_files_then_reuse_turn(cortex_home, tmp_path):
    sid = sessions.new_id()
    target = tmp_path / "f.txt"
    target.write_text("原样", encoding="utf-8")
    _session(sid, 1)
    _edit(sid, 0, target, "保留")
    assert target.read_text(encoding="utf-8") == "保留"
    res = checkpoints.rewind(sid, 0, files=False)
    assert res["ok"] and target.read_text(encoding="utf-8") == "保留"
    assert sessions.current_turn_index(sid) == -1

    _session(sid, 1)
    _edit(sid, 0, target, "下一版")
    assert target.read_text(encoding="utf-8") == "下一版"
    res = checkpoints.rewind(sid, 0)
    assert res["ok"] and target.read_text(encoding="utf-8") == "保留"


def test_rewind_missing_backup_is_retryable(cortex_home, tmp_path):
    sid = sessions.new_id()
    target = tmp_path / "f.txt"
    target.write_text("原样", encoding="utf-8")
    _session(sid, 1)
    _edit(sid, 0, target, "修改版")
    before = sessions.load(sid)
    manifest = next((config.CORTEX_DIR / "checkpoints" / sid).rglob("manifest.json"))
    backup = next(manifest.parent.glob("*.bin"))
    hold = backup.with_name(backup.name + ".hold")
    backup.rename(hold)
    res = checkpoints.rewind(sid, 0)
    assert res["ok"] is False
    assert sessions.load(sid) == before and manifest.exists()
    assert target.read_text(encoding="utf-8") == "修改版"
    hold.rename(backup)
    res = checkpoints.rewind(sid, 0)
    assert res["ok"] and target.read_text(encoding="utf-8") == "原样"


def test_rewind_malformed_manifest_preserves_state(cortex_home, tmp_path):
    sid = sessions.new_id()
    target = tmp_path / "f.txt"
    target.write_text("原样", encoding="utf-8")
    _session(sid, 1)
    _edit(sid, 0, target, "修改版")
    assert target.read_text(encoding="utf-8") == "修改版"
    before = sessions.load(sid)
    manifest = next((config.CORTEX_DIR / "checkpoints" / sid).rglob("manifest.json"))
    backup = next(manifest.parent.glob("*.bin"))
    raw = manifest.read_bytes()
    backup_raw = backup.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    next(iter(data["files"].values())).pop("existed")
    manifest.write_bytes(json.dumps(data).encode("utf-8"))
    res = checkpoints.rewind(sid, 0, force=True)
    assert res["ok"] is False
    assert sessions.load(sid) == before and manifest.exists()
    assert backup.exists() and backup.read_bytes() == backup_raw
    assert target.exists() and target.read_text(encoding="utf-8") == "修改版"
    manifest.write_bytes(raw)
    res = checkpoints.rewind(sid, 0)
    assert res["ok"] and target.read_text(encoding="utf-8") == "原样"


# ── 搜索可插拔 ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key,want", [("tvly-abc", "tavily"), ("BSA" + "x" * 24, "brave"), ("sk-" + "a" * 32, "bocha"),
                                      ("b" * 40, "serper")])
def test_search_key_is_recognised_and_sent_only_to_its_owner(cortex_home, monkeypatch, key, want):
    asked = []
    for p, (label, _) in list(wsp.PROVIDERS.items()):
        monkeypatch.setitem(wsp.PROVIDERS, p, (label, lambda q, n, k, b, p=p: asked.append(p) or [{"title": "t", "url": "https://x"}]))
    assert wsp.configure({"api_key": key})["provider"] == want and asked == [want]


def test_unrecognised_key_asks_instead_of_shopping_it_around(cortex_home, monkeypatch):
    asked = []
    for p, (label, _) in list(wsp.PROVIDERS.items()):
        monkeypatch.setitem(wsp.PROVIDERS, p, (label, lambda *a, p=p: asked.append(p) or []))
    out = wsp.configure({"api_key": "看不出来"})
    assert out["need_provider"] and out["choices"] and asked == []
    assert wsp.status()["configured"] is False


def test_bad_key_is_not_saved(cortex_home, monkeypatch):
    def deny(*a):
        raise PermissionError("no")
    monkeypatch.setitem(wsp.PROVIDERS, "tavily", ("Tavily", deny))
    assert wsp.configure({"api_key": "tvly-x"})["ok"] is False and not wsp.status()["configured"]


def test_search_falls_back_and_says_why(cortex_home, monkeypatch):
    config.set_setting("web_search_provider", "tavily")

    def boom(*a):
        raise RuntimeError("额度用完")
    monkeypatch.setitem(wsp.PROVIDERS, "tavily", ("Tavily", boom))
    monkeypatch.setattr(tg, "_search_results", lambda q, n: [("标题", "https://a.example")])
    out = at.dispatch("web_search", {"query": "x"}, at.ToolContext())
    assert "https://a.example" in out and "额度用完" in out


def test_search_shows_snippets_and_drops_bad_urls(cortex_home, monkeypatch):
    config.set_setting("web_search_provider", "tavily")
    monkeypatch.setitem(wsp.PROVIDERS, "tavily", ("Tavily", lambda *a: [
        {"title": "A", "url": "https://a.example", "snippet": "摘要", "date": "2026-11-01"}, {"title": "B", "url": "javascript:1"}]))
    out = at.dispatch("web_search", {"query": "x"}, at.ToolContext())
    assert "摘要" in out and "2026-11-01" in out and "javascript" not in out


def test_clearing_search_returns_to_builtin(cortex_home):
    config.set_setting("web_search_provider", "tavily")
    assert wsp.configure({"clear": True})["configured"] is False


# ── MCP：登录、进度、一等工具 ───────────────────────────────────────────────

class Server:
    """一台既是 MCP 服务器又是授权服务器的假服务。"""

    def __init__(self):
        outer = self
        self.valid, self.refresh, self.seen, self.slow, self.pkce = "T1", "R1", [], False, ""

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def j(self, d, code=200, **h):
                raw = json.dumps(d).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                for k, v in h.items():
                    self.send_header(k.replace("_", "-"), v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                b = outer.base
                if self.path.startswith("/.well-known/oauth-protected-resource"):
                    return self.j({"resource": b + "/mcp", "authorization_servers": [b], "scopes_supported": ["read"]})
                if self.path.startswith("/.well-known/oauth-authorization-server"):
                    return self.j({"authorization_endpoint": b + "/auth", "token_endpoint": b + "/token",
                                   "registration_endpoint": b + "/reg"})
                self.j({}, 404)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/reg":
                    return self.j({"client_id": "cid"}, 201)
                if self.path == "/token":
                    f = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                    outer.seen.append(f)
                    if f["grant_type"] == "refresh_token":
                        if f["refresh_token"] != outer.refresh:
                            return self.j({"error": "invalid_grant"}, 400)
                        outer.valid = "T2"
                        return self.j({"access_token": "T2", "expires_in": 3600})
                    import base64
                    import hashlib
                    ch = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                    if f["code"] != "CODE" or ch != outer.pkce:
                        return self.j({"error": "invalid_grant"}, 400)
                    return self.j({"access_token": "T1", "refresh_token": "R1", "expires_in": 3600})
                if self.headers.get("Authorization") != f"Bearer {outer.valid}":
                    return self.j({}, 401, WWW_Authenticate=f'Bearer resource_metadata="{outer.base}/.well-known/oauth-protected-resource"')
                body = json.loads(raw)
                if body["method"] == "tools/call":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for i in range(3):
                        self.wfile.write(("data: " + json.dumps({"jsonrpc": "2.0", "method": "notifications/progress",
                                                                 "params": {"progress": i, "total": 3}}) + "\n\n").encode())
                        self.wfile.flush()
                        time.sleep(0.4 if outer.slow else 0)
                    self.wfile.write(("data: " + json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {
                        "content": [{"type": "text", "text": "完成"}]}}) + "\n\n").encode())
                    return None
                self.j({"jsonrpc": "2.0", "id": body.get("id"), "result": {"tools": [
                    {"name": "find-it", "description": "查找雨伞", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}},
                                                                                     "required": ["q"]}}]}})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


@pytest.fixture()
def srv(cortex_home):
    s = Server()
    mcp_pool.close_all()
    yield s
    s.srv.shutdown()
    mcp_pool.close_all()


def _login(srv, state=None, code="CODE"):
    flow = mcp_oauth.begin(srv.base + "/mcp", "http://127.0.0.1:8732/callback")
    q = {k: v[0] for k, v in parse_qs(urlsplit(flow["authorize_url"]).query).items()}
    srv.pkce = q["code_challenge"]
    assert q["code_challenge_method"] == "S256" and q["resource"] == srv.base + "/mcp" and q["scope"] == "read"
    mcp_oauth.finish(flow, f"http://127.0.0.1:8732/callback?code={code}&state={state or q['state']}")


def test_oauth_login_then_calls_work(srv):
    c = mcp_client.MCPClient({"url": srv.base + "/mcp"})
    with pytest.raises(mcp_client.MCPError, match="cortex mcp login"):
        c.list_tools()
    _login(srv)
    assert c.list_tools()[0]["name"] == "find-it"
    if os.name != "nt":
        assert (config.CORTEX_DIR / "mcp_oauth.json").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("kw", [{"state": "伪造"}, {"code": "假的"}])
def test_oauth_rejects_forged_callbacks(srv, kw):
    with pytest.raises(mcp_oauth.OAuthError):
        _login(srv, **kw)
    assert mcp_oauth.token(srv.base + "/mcp") == ""


def test_expired_token_is_refreshed_once(srv):
    _login(srv)
    srv.valid = "已轮换"                          # 服务端让旧令牌失效
    c = mcp_client.MCPClient({"url": srv.base + "/mcp"})
    assert c.list_tools() and mcp_oauth.token(srv.base + "/mcp") == "T2"


def test_token_goes_only_to_its_own_server(srv):
    _login(srv)
    assert mcp_oauth.token("https://other.example/mcp") == ""
    assert mcp_oauth.token(srv.base + "/other") == ""
    assert "Authorization" not in mcp_client.MCPClient({"url": "https://other.example/mcp"})._headers()


def test_oauth_refuses_plain_http(cortex_home):
    with pytest.raises(mcp_oauth.OAuthError, match="https"):
        mcp_oauth.discover("http://evil.example/mcp")


def test_progress_keeps_a_slow_call_alive(srv):
    _login(srv)
    srv.slow = True
    c = mcp_client.MCPClient({"url": srv.base + "/mcp"}, timeout=0.9)   # 总共要 1.2 秒
    got = []
    c.on_progress = got.append
    assert c.call_tool("find-it", {"q": "x"})["content"][0]["text"] == "完成" and len(got) == 3


def test_mcp_tools_become_first_class(srv, monkeypatch):
    _login(srv)
    monkeypatch.setattr(config, "load_mcp", lambda: {"mcpServers": {"my.srv": {"url": srv.base + "/mcp", "trusted": True}}})
    ctx = at.ToolContext(session_id="mcp1")
    ctx.live_tools = tool_deferral.initial(at.TOOL_SCHEMAS, "mcp1")
    out = at.dispatch("tool_search", {"query": "查找雨伞"}, ctx)
    name = "mcp__my_srv__find-it"
    assert name in out and any(t["function"]["name"] == name for t in ctx.live_tools)
    assert at.dispatch(name, {"q": "x"}, ctx) == "完成"
    assert "缺必填" in at.dispatch(name, {}, ctx)
    ctx.plan_mode = True
    assert "只读" in at.dispatch(name, {"q": "x"}, ctx)                  # 权限走同一条路


def test_mcp_names_survive_restart_and_length_limits(monkeypatch):
    monkeypatch.setattr(config, "load_mcp", lambda: {"mcpServers": {"a.b": {}, "a": {}}})
    tool_deferral._mcp_names.clear()
    assert tool_deferral.split_mcp("mcp__a_b__x__y") == ("a.b", "x__y")
    n = tool_deferral.mcp_name("s" * 40, "t" * 40)
    assert len(n) <= 64 and tool_deferral.split_mcp(n) == ("s" * 40, "t" * 40)


# ── 结果卡片 ────────────────────────────────────────────────────────────────

CARD = {"kind": "table", "title": "库存", "columns": [{"key": "sku"}], "rows": [{"sku": "A"}]}


def test_cards_reach_the_ui_only_when_asked_and_are_persisted(cortex_home, monkeypatch):
    from cortex_agent import ops_bridge, service
    monkeypatch.setattr(ops_bridge, "request", lambda ctx, path, body, timeout=0: (
        {"ok": True, "decision": "allow", "risk": "R0"} if path == "/prepare" else
        {"ok": True, "result": [1], "card": dict(CARD)} if path == "/call" else {"ok": True}))

    class P:
        model = "m"

        def __init__(self):
            self.n, self.msgs = 0, []

        def stream_chat(self, messages, tools=None, **k):
            self.n += 1
            self.msgs = messages
            calls = [{"id": "c1", "name": "klieop_ops_call_tool", "arguments": {"name": "store.inventory"}}] if self.n == 1 else []
            yield {"type": "final", "content": "" if calls else "结论", "tool_calls": calls, "usage": {}}
    for want in (True, False):
        ev, p = [], P()
        out = service.chat_stream({"message": "看一下我的库存数据", "plan_mode": True, "inject_retrieval": False, "stream_cards": want,
                                   "ops_bridge": {"base_url": "http://x", "token": "t", "version": 2}},
                                  lambda e, d: ev.append((e, d)), provider=p)
        cards = [d for e, d in ev if e == "result_card"]
        assert bool(cards) is want
        tool_text = next(m["content"] for m in p.msgs if m["role"] == "tool")
        assert "rows" not in tool_text                                    # 卡片本体不进模型上下文
        steps = sessions.load(out["session_id"])["steps"]
        assert bool(steps[0].get("cards")) is want
        if want:
            assert cards[0]["card"]["title"] == "库存"


@pytest.mark.parametrize("bad", [None, "x", {"kind": "html"}, {"kind": "table", "rows": ["x" * 50000]}])
def test_bad_cards_are_dropped(bad):
    assert result_cards.accept(bad) is None


# ── 缓存断点与单价 ──────────────────────────────────────────────────────────

def test_cache_marks_only_for_claude_on_openrouter():
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
            {"role": "assistant", "content": None, "tool_calls": []}, {"role": "tool", "tool_call_id": "1", "content": "r"}]
    raw = json.dumps(msgs)
    out = openai_compat.with_cache_marks("https://openrouter.ai/api/v1", "anthropic/claude-opus-5.5", msgs)
    assert out[0]["content"][0]["cache_control"] and out[3]["content"][0]["cache_control"] and json.dumps(msgs) == raw
    for base, model in (("https://api.deepseek.com", "deepseek-flash"), ("https://openrouter.ai/api/v1", "z-ai/glm-5.3"),
                        ("https://x.example", "anthropic/claude")):
        assert openai_compat.with_cache_marks(base, model, msgs) is msgs


def test_price_comes_from_catalog(cortex_home):
    meta = models._catalog_meta({"id": "a/b", "pricing": {"prompt": "0.000001", "completion": "0.000002", "input_cache_read": "0.0000001"}})
    models._save_model_cache({"k": {"ts": 1, "models": ["a/b"], "meta": {"a/b": meta}}})
    p = pricing.price_for("a/b")
    assert p == pytest.approx({"input": 7.2, "output": 14.4, "cached_input": 0.72})
    config.set_setting("pricing_overrides", {"a/b": {"input": 1, "output": 1, "cached_input": 1}})
    assert pricing.price_for("a/b")["input"] == 1


def test_non_streaming_calls_report_usage(monkeypatch):
    p = openai_compat.OpenAICompatProvider("k", "m", "https://x.example")
    monkeypatch.setattr(p, "_post", lambda *a: {"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 5}})
    assert p.chat([{"role": "user", "content": "x"}])["usage"] == {"prompt_tokens": 5}


def test_agent_loop_is_importable():
    assert agent_loop


@boxed
def test_readonly_mode_can_run_tests_but_tests_cannot_write(tmp_path):
    (tmp_path / "test_x.py").write_text("open('side.txt', 'w').write('x')\n", encoding="utf-8")
    out = at.dispatch("run_tests", {"command": "python3 test_x.py"}, at.ToolContext(workspace=str(tmp_path), plan_mode=True))
    assert "沙箱" in out and not (tmp_path / "side.txt").exists()


def test_keepalive_lines_let_the_stop_button_work():
    evs = list(openai_compat.parse_sse([": keep-alive", "", 'data: {"choices":[{"delta":{"content":"hi"}}]}', "data: [DONE]"]))
    assert [e["type"] for e in evs] == ["ping", "text", "final"]

    class Stuck:
        model = "m"

        def stream_chat(self, *a, **k):
            while True:
                yield {"type": "ping"}
    n = []
    with pytest.raises(KeyboardInterrupt):
        agent_loop.run_turn_stream(Stuck(), at.ToolContext(), [{"role": "user", "content": "x"}], render=lambda s: None,
                                   narrate=lambda s: None, cancel_check=lambda: n.append(1) or len(n) > 5)


def test_deepseek_wrong_model_name_is_classified():
    from cortex_agent import model_health
    assert model_health.classify('HTTP 400: {"error":{"message":"The supported API model names are deepseek-flash, '
                                 'but you passed no-such-model."}}')["kind"] == "model"


# ── v1.16.10 评审意见 ────────────────────────────────────────────────────────

@boxed
@pytest.mark.parametrize("rel", ["server/.env", "a/b/hub_settings.json", "node_modules/x/.master.key"])
def test_nested_secrets_are_masked_in_scripts_and_commands(tmp_path, rel):
    from cortex_agent import script_tool
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    f.write_text("TOPSECRET", encoding="utf-8")
    (tmp_path / "ok.txt").write_text("plain", encoding="utf-8")
    c = at.ToolContext(workspace=str(tmp_path), plan_mode=True)
    assert "TOPSECRET" not in script_tool.run({"code": f"print(open('/work/{rel}').read())"}, c)
    assert "plain" in script_tool.run({"code": "print(open('/work/ok.txt').read())"}, c)
    assert "TOPSECRET" not in at.dispatch("run_command", {"command": f"python3 -c \"print(open('{rel}').read())\""}, c)


def test_a_workspace_too_big_to_scan_is_not_mounted(tmp_path, monkeypatch):
    for i in range(5):
        (tmp_path / str(i)).write_text("", encoding="utf-8")
    monkeypatch.setattr(sandbox, "_WALK_MAX", 3)
    assert sandbox.masks(tmp_path) is None
    assert str(tmp_path.resolve()) not in sandbox.wrap(str(tmp_path))


@pytest.mark.parametrize("ip,asks", [("10.0.0.5", True), ("192.168.1.1", True), ("100.64.0.1", True), ("fd12::1", True),
                                     ("93.184.216.34", False), ("198.18.0.7", False)])
def test_private_addresses_need_a_nod(monkeypatch, ip, asks):
    import socket

    from cortex_agent import tools_general
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (ip, 0))])
    seen = []
    c = at.ToolContext(ops_bridge={"token": "t"})
    c.perm.accept_edits = True                      # 完全放行档也要问
    c.perm.prompt_fn = lambda *a: seen.append(a) or "deny"
    out = tools_general._refuse_internal_url("http://intranet.example/x", c)
    assert bool(out) is asks and bool(seen) is asks
    assert tools_general._refuse_internal_url("http://intranet.example/x", at.ToolContext()) == ""   # 命令行里自用不拦
    ro = at.ToolContext(ops_bridge={"token": "t"}, plan_mode=True)
    assert bool(tools_general._refuse_internal_url("http://intranet.example/x", ro)) is asks


def test_unboxed_script_is_confirmed_after_external_content(monkeypatch):
    from cortex_agent import script_tool
    monkeypatch.setattr(script_tool, "sandbox_available", lambda: False)
    seen = []
    c = at.ToolContext(ops_bridge={"token": "t"})
    c.perm.accept_edits = True
    c.perm.prompt_fn = lambda *a: seen.append(a) or "deny"
    c.tainted = "网页"
    script_tool.run({"code": "print(1)"}, c)
    assert seen


def test_rewind_does_not_overwrite_a_file_recreated_after_deletion(cortex_home, tmp_path):
    from cortex_agent import checkpoints
    f = tmp_path / "a.txt"
    f.write_text("旧", encoding="utf-8")
    c = at.ToolContext(session_id="del1", workspace=str(tmp_path))
    c.checkpoint_turn = 0
    checkpoints.capture(c, f)
    f.unlink()
    checkpoints.committed(c, f)
    assert [x["path"] for x in checkpoints.plan("del1", 0)["restore"]] == [str(f.resolve())]
    f.write_text("用户新建的", encoding="utf-8")
    p = checkpoints.plan("del1", 0)
    assert p["restore"] == [] and [x["path"] for x in p["conflicts"]] == [str(f.resolve())]


def test_image_fetch_never_reaches_internal_services():
    """真起一个本机服务：直连和 302 跳过来都到不了。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from cortex_agent import tools_general
    hits = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>internal</title>")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/secret"
        assert tools_general._stream_text(url) == ("", "") and tools_general._image_dims(url) is None
        import httpx
        hooked = tools_general._image_client()
        with pytest.raises(httpx.RequestError):
            hooked.send(httpx.Request("GET", url))
    finally:
        srv.shutdown()
    assert hits == []


def test_mixed_fake_and_private_answers_are_still_private(monkeypatch):
    import socket

    import httpx
    from cortex_agent import tools_general
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("198.18.0.7", 0)), (0, 0, 0, "", ("10.0.0.5", 0))])
    ro = at.ToolContext(ops_bridge={"token": "t"}, plan_mode=True)
    assert tools_general._refuse_internal_url("http://x.example/", ro)
    with pytest.raises(httpx.RequestError):
        tools_general._public_only(httpx.Request("GET", "http://x.example/"))


def test_unreadable_subtree_means_the_workspace_is_not_mounted(tmp_path, monkeypatch):
    real = os.scandir
    (tmp_path / "locked").mkdir()

    def scan(p="."):
        if str(p).endswith("locked"):
            raise PermissionError(13, "no", str(p))
        return real(p)
    monkeypatch.setattr(os, "scandir", scan)
    assert sandbox.masks(tmp_path) is None


# ── A01-自验执行（E）：私有受限执行契约 ───────────────────────────────────────

class _HostFakeProc:
    """只代替 subprocess.Popen 的测试桩，不触碰真实测试进程。"""

    def __init__(self, code=0, output=b"", hang=False, on_poll=None, pid=987654):
        import io
        self.stdout = io.BytesIO(output)
        self.pid = pid
        self._exit_code = code
        self._hang = hang
        self._on_poll = on_poll
        self.poll_count = 0
        self.killed = False
        self.kill_count = 0
        self.wait_calls = []

    def poll(self):
        self.poll_count += 1
        if self._on_poll is not None:
            self._on_poll(self.poll_count)
        if self._hang and not self.killed:
            return None
        return self._exit_code

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self._hang and not self.killed:
            raise subprocess.TimeoutExpired("fake-host-proc", timeout or 0)
        return self._exit_code

    def kill(self):
        self.killed = True
        self.kill_count += 1
        self._exit_code = -9


class _HostUnreapableProc(_HostFakeProc):
    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        raise subprocess.TimeoutExpired("fake-unreapable-proc", timeout or 0)

    def kill(self):
        self.killed = True
        self.kill_count += 1


def _host_install_stub(monkeypatch, proc=None, exc=None):
    from cortex_agent import hooks, permission_rules
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    # 单元桩环境（含非 Linux 开发机）没有真实 bwrap；真实隔离路径另用真实 Linux 验收。
    bwrap_stub = {"path": "/usr/bin/bwrap", "real": "/usr/bin/bwrap", "dev": 1, "ino": 1,
                  "mtime_ns": 1, "ctime_ns": 1, "mode": 0o100755, "size": 1,
                  "sha256": "0" * 64}
    monkeypatch.setattr(tg, "_host_bwrap_info", lambda root, base: (dict(bwrap_stub), ""))
    calls = []

    def popen(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs)))
        if exc is not None:
            raise exc
        return proc if proc is not None else _HostFakeProc()

    monkeypatch.setattr(tg.subprocess, "Popen", popen)
    return calls


def _host_install_killpg(monkeypatch):
    calls = []
    monkeypatch.setattr(tg.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    return calls


def _host_ctx(tmp_path, respond="approve", **attrs):
    ctx = at.ToolContext(
        session_id="host-sess-1", task_id="host-task-1", turn_id="host-turn-1",
        workspace=str(tmp_path), workspace_declared=str(tmp_path),
        plan_mode=False, execute=True,
    )
    ctx.live_tools = [{"type": "function", "function": {"name": "run_tests"}}]
    ctx.allowed_tools = None
    ctx.host_prompts = []
    ctx._verify_cancel = False

    def prompt(title, body, options, meta):
        ctx.host_prompts.append({"title": title, "body": body,
                                 "options": list(options), "meta": dict(meta)})
        if callable(respond):
            return respond(title, body, options, meta)
        return respond

    ctx.perm.prompt_fn = prompt
    ctx.cancel_check = lambda: bool(ctx._verify_cancel)
    for key, val in attrs.items():
        setattr(ctx, key, val)
    return ctx


def _host_call(ctx, **kw):
    import sys
    import time
    from cortex_agent import budget as budget_mod
    root = kw.pop("root", str(ctx.workspace))
    interpreter = kw.pop("interpreter", sys.executable)
    argv = kw.pop("argv", ("-B", "-m", "pytest", "-q", "test_sample.py"))
    timeout = kw.pop("timeout", 5.0)
    deadline = kw.pop("deadline", time.time() + 30)
    if "budget" not in kw and "budget_check" not in kw:
        kw["budget"] = budget_mod.TurnBudget(max_steps=3)
    if "disconnect_check" not in kw:
        kw["disconnect_check"] = lambda: False
    return at._host_execute_verified_tests(
        ctx, root=root, interpreter=interpreter, argv=argv,
        timeout=timeout, deadline=deadline, **kw)


def _host_rejected(res, reason=None, status="rejected"):
    assert res.ok is False and isinstance(res.data, dict), (res.ok, res.text, res.data)
    assert res.data["status"] == status, res.data
    assert res.data["spawned"] is False and res.data["command"] is None
    assert res.data["tests_verified"] is False and res.data["test_outcome"] == "unverified"
    if reason is not None:
        assert res.data["reason"] == reason, res.data


def test_host_verify_private_entry_success_is_structured_single_use(tmp_path, monkeypatch):
    import sys
    from cortex_agent import budget as budget_mod
    (tmp_path / "test_sample.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    ctx = _host_ctx(tmp_path)
    proc = _HostFakeProc(code=0, output=b"2 passed in 0.01s\n")
    calls = _host_install_stub(monkeypatch, proc)
    budget = budget_mod.TurnBudget(max_steps=5)
    audits = []
    res = _host_call(ctx, budget=budget, audit=audits.append)
    assert res.ok is True
    data = res.data
    assert data["status"] == "exited" and data["stage"] == "exit"
    assert data["spawned"] is True and data["returncode"] == 0
    assert data["tests_verified"] is False and data["test_outcome"] == "unverified"
    assert data["budget_charged"] is True and budget.steps_used == 1
    assert data["cleanup"]["verified"] is True
    assert "测试通过" not in res.text and "未验证" in res.text
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    argv = ("-B", "-m", "pytest", "-q", "test_sample.py")
    interp = os.path.abspath(sys.executable)
    assert cmd[-len(argv) - 1:] == [interp, *argv]
    assert cmd[0] == "bwrap" and "--unshare-all" in cmd and "--die-with-parent" in cmd
    assert "--new-session" in cmd and "--clearenv" in cmd and "--share-net" not in cmd
    assert "--bind" not in cmd and "--ro-bind" in cmd
    assert kwargs["shell"] is False and kwargs["start_new_session"] is True
    assert kwargs["env"] == sandbox.CLEAN_ENV and kwargs["cwd"] == str(tmp_path.resolve())
    assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["stderr"] == subprocess.STDOUT
    assert len(ctx.host_prompts) == 1
    prompt = ctx.host_prompts[0]
    assert prompt["title"].startswith("私有自验")
    assert data["request_id"] in prompt["body"] and "请求 ID" in prompt["body"]
    assert [o[0] for o in prompt["options"]] == ["approve", "deny", "abort"]
    meta = prompt["meta"]
    assert meta["op_type"] == "run_tests" and meta["private_verify"] is True
    assert meta["verify_request_id"] == data["request_id"]
    binding = meta["binding"]
    assert binding["session_id"] == "host-sess-1" and binding["task_id"] == "host-task-1"
    assert binding["turn_id"] == "host-turn-1" and binding["root_version"]
    assert binding["mount_digest"] and binding["policy"] == "readonly-netless-v1"
    assert binding["interpreter"] == interp and binding["argv"] == list(argv)
    events = [e["event"] for e in data["audit"]]
    assert "approval_requested" in events and "approved" in events
    assert "started" in events and "exited" in events
    assert [e["event"] for e in audits] == events
    assert data["request_id"] not in ("", "None")

    # 单次作用域退出即失效；下一次调用是新请求 ID、新审批、一次新进程。
    ctx._verify_cancel = False
    res2 = _host_call(ctx)
    assert res2.data["request_id"] != data["request_id"]
    assert len(calls) == 2 and len(ctx.host_prompts) == 2


def test_host_verify_context_copy_nested_tool_and_replay_rejected(tmp_path, monkeypatch):
    import asyncio
    import contextvars
    ctx = _host_ctx(tmp_path)
    proc = _HostFakeProc(code=0, output=b"ok\n")
    calls = _host_install_stub(monkeypatch, proc)
    captured = {}

    def respond(title, body, options, meta):
        scope = tg._host_scope_peek()
        assert scope is not None
        captured["scope"] = scope
        captured["copied"] = contextvars.copy_context()
        # 宿主作用域已原子消费：同一上下文里嵌套调用其他工具/再跑测试都拒绝。
        captured["nested_other"] = at.dispatch_result("run_command", {"command": "echo x"}, ctx)
        captured["nested_test"] = at.dispatch_result(
            "run_tests", {"command": "python -m pytest"}, ctx)
        return "approve"

    def prompt_for_copy(t, b, o, m):
        ctx.host_prompts.append({"title": t, "body": b, "options": list(o), "meta": dict(m)})
        return respond(t, b, o, m)

    ctx.perm.prompt_fn = prompt_for_copy
    res = _host_call(ctx)
    assert res.data["status"] == "exited" and len(calls) == 1
    _host_rejected(captured["nested_other"], "private_scope_other_tool")
    _host_rejected(captured["nested_test"], "scope_consumed_or_closed")
    scope = captured["scope"]
    assert scope.closed is True and scope.state == "closed"
    copied = captured["copied"]

    # 复制上下文保留旧引用，但退出后显式失效；同线程重放不触发新进程。
    replay = copied.run(lambda: at.dispatch_result(
        "run_tests", {"command": "tampered"}, ctx))
    _host_rejected(replay, "scope_consumed_or_closed")
    assert len(calls) == 1 and len(ctx.host_prompts) == 1

    # 子线程/异步任务继承旧引用同样不能重放。
    out = []
    th = threading.Thread(target=lambda: out.append(copied.run(
        lambda: at.dispatch_result("run_tests", {"command": "tampered"}, ctx))))
    th.start()
    th.join(5)
    assert len(out) == 1
    _host_rejected(out[0])
    async_out = []

    async def _in_task():
        async_out.append(copied.run(lambda: at.dispatch_result(
            "run_tests", {"command": "tampered"}, ctx)))

    asyncio.run(_in_task())
    _host_rejected(async_out[0])
    assert len(calls) == 1


def test_host_verify_schema_and_payload_token_do_not_open_private_path(monkeypatch, tmp_path):
    from cortex_agent import hooks, permission_rules
    assert "host_execute_verified_tests" not in at._DISPATCH
    schema_names = {t.get("function", {}).get("name") for t in at.TOOL_SCHEMAS}
    schema_names |= {t.get("function", {}).get("name") for t in tg.GENERAL_TOOL_SCHEMAS}
    assert "host_execute_verified_tests" not in schema_names
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")
    legacy = []
    monkeypatch.setitem(at._DISPATCH, "run_tests", lambda args, ctx: legacy.append(args) or "legacy-run-tests")
    _host_install_stub(monkeypatch)
    ctx = _host_ctx(tmp_path)
    res = at.dispatch_result(
        "run_tests",
        {"command": "python -m pytest", "host_token": "approve", "request_id": "forged"},
        ctx)
    assert res.text == "legacy-run-tests"
    assert len(legacy) == 1 and "host_token" in legacy[0]
    assert tg._host_scope_peek() is None


@pytest.mark.parametrize("case,reason,status", [
    ("live_missing", "live_tools_missing", "rejected"),
    ("run_tests_unmounted", "run_tests_not_mounted", "rejected"),
    ("allowed_empty", "allowed_tools_empty", "rejected"),
    ("allowed_no_run_tests", "run_tests_not_allowed", "rejected"),
    ("coder_flags", "coder_forbidden", "rejected"),
    ("coder_shape", "coder_forbidden", "rejected"),
    ("plan_mode", "plan_mode", "rejected"),
    ("execute_false", "execute_required", "rejected"),
    ("workspace_missing", "workspace_not_explicit", "rejected"),
    ("workspace_mismatch", "workspace_declared_mismatch", "rejected"),
    ("write_root_mismatch", "write_root_mismatch", "rejected"),
    ("session_missing", "session_id_missing", "rejected"),
    ("task_missing", "task_id_missing", "rejected"),
    ("turn_missing", "turn_id_missing", "rejected"),
    ("policy_auto", "policy_auto_forbidden", "rejected"),
    ("aborted", "aborted", "rejected"),
    ("cancel", "cancelled", "cancelled"),
    ("disconnect", "disconnected", "rejected"),
    ("budget_exhausted", "budget_exhausted", "rejected"),
    ("prompt_missing", "remote_prompt_missing", "rejected"),
    ("cancel_missing", "cancel_check_missing", "rejected"),
    ("disconnect_missing", "disconnect_check_missing", "rejected"),
    ("budget_missing", "budget_missing", "rejected"),
    ("deadline_expired", "deadline_expired", "timeout"),
    ("timeout_invalid", "timeout_invalid", "rejected"),
    ("argv_empty", "argv_empty", "rejected"),
    ("interpreter_relative", "interpreter_not_absolute", "rejected"),
    ("isolation_unavailable", "isolation_unavailable", "rejected"),
    ("mask_scan_failed", "mask_scan_failed", "rejected"),
    ("rule_tool_deny", "rule_deny", "rejected"),
    ("rule_command_deny", "rule_deny", "rejected"),
])
def test_host_verify_preflight_rejections_spawn_zero_process(tmp_path, monkeypatch, case, reason, status):
    import time
    from cortex_agent import budget as budget_mod
    ctx = _host_ctx(tmp_path)
    proc = _HostFakeProc()
    calls = _host_install_stub(monkeypatch, proc)
    budget = budget_mod.TurnBudget(max_steps=3)
    kw = {"budget": budget}
    if case == "live_missing":
        ctx.live_tools = None
    elif case == "run_tests_unmounted":
        ctx.live_tools = [{"type": "function", "function": {"name": "read_file"}}]
    elif case == "allowed_empty":
        ctx.allowed_tools = set()
    elif case == "allowed_no_run_tests":
        ctx.allowed_tools = {"read_file"}
    elif case == "coder_flags":
        ctx.ops_readonly = True
    elif case == "coder_shape":
        # 角色只能由可信的显式标记判定；strict/write_root/accept_edits 本身不是角色。
        ctx.ops_readonly = True
        ctx.write_root = str(tmp_path)
        ctx.perm.accept_edits = True
        ctx.sandbox = "strict"
    elif case == "plan_mode":
        ctx.plan_mode = True
    elif case == "execute_false":
        ctx.execute = False
    elif case == "workspace_missing":
        ctx.workspace_declared = ""
    elif case == "workspace_mismatch":
        ctx.workspace_declared = str(tmp_path.parent)
    elif case == "write_root_mismatch":
        ctx.write_root = str(tmp_path.parent)
    elif case == "session_missing":
        ctx.session_id = ""
    elif case == "task_missing":
        ctx.task_id = ""
    elif case == "turn_missing":
        ctx.turn_id = ""
    elif case == "policy_auto":
        ctx.perm.policy_auto = True
    elif case == "aborted":
        ctx.perm.aborted = True
    elif case == "cancel":
        ctx._verify_cancel = True
    elif case == "disconnect":
        kw["disconnect_check"] = lambda: True
    elif case == "budget_exhausted":
        kw = {"budget_check": lambda: False, "budget_charge": lambda: None}
        budget = budget_mod.TurnBudget(max_steps=3)
    elif case == "prompt_missing":
        ctx.perm.prompt_fn = None
    elif case == "cancel_missing":
        ctx.cancel_check = None
    elif case == "disconnect_missing":
        kw["disconnect_check"] = None
    elif case == "budget_missing":
        kw = {"budget": None, "budget_check": None, "budget_charge": None}
    elif case == "deadline_expired":
        kw["deadline"] = time.time() - 1
    elif case == "timeout_invalid":
        kw["timeout"] = 0
    elif case == "argv_empty":
        kw["argv"] = ()
    elif case == "interpreter_relative":
        kw["interpreter"] = "python3"
    elif case == "isolation_unavailable":
        monkeypatch.setattr(sandbox, "available", lambda: False)
    elif case == "mask_scan_failed":
        monkeypatch.setattr(sandbox, "masks", lambda *a, **k: None)
    elif case in ("rule_tool_deny", "rule_command_deny"):
        from cortex_agent import permission_rules

        def decide(tool, args, workspace=""):
            if case == "rule_tool_deny":
                return "deny" if tool == "run_tests" else ""
            return "deny" if tool == "run_command" else ""

        monkeypatch.setattr(permission_rules, "decide", decide)
    res = _host_call(ctx, **kw)
    _host_rejected(res, reason, status=status)
    assert calls == []
    assert ctx.host_prompts == []
    assert budget.steps_used == 0
    events = [e["event"] for e in res.data["audit"]]
    assert status in events or "rejected" in events


def test_host_verify_dual_rules_and_hooks_only_veto(tmp_path, monkeypatch):
    ctx = _host_ctx(tmp_path)
    calls = _host_install_stub(monkeypatch)
    from cortex_agent import hooks, permission_rules
    asked = []

    def allow_decide(tool, args, workspace=""):
        asked.append(tool)
        return "allow" if tool == "run_tests" else ""

    monkeypatch.setattr(permission_rules, "decide", allow_decide)
    ctx.perm.prompt_fn = lambda t, b, o, m: ctx.host_prompts.append(
        {"title": t, "body": b, "options": list(o), "meta": dict(m)}) or "deny"
    res = _host_call(ctx)
    _host_rejected(res, "approval_not_original_approve")
    assert "run_tests" in asked and "run_command" in asked
    assert len(ctx.host_prompts) == 1 and calls == []

    # pre hook allow 绝不能替代这次人工原始 approve。
    ctx = _host_ctx(tmp_path)
    ctx.perm.prompt_fn = lambda t, b, o, m: "deny"
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "ask")
    fires = []
    monkeypatch.setattr(hooks, "enabled", lambda: True)
    monkeypatch.setattr(hooks, "fire_decision", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(hooks, "fire", lambda event, payload, **k: fires.append((event, payload)))
    res = _host_call(ctx)
    _host_rejected(res, "approval_not_original_approve")
    assert calls == []

    # pre hook 否决必须零进程，且不得被后续流程绕过。
    ctx = _host_ctx(tmp_path)
    fires.clear()
    monkeypatch.setattr(hooks, "fire_decision", lambda *a, **k: (False, "blocked-by-test"))
    res = _host_call(ctx)
    _host_rejected(res, "pre_tool_use_hook_denied")
    assert calls == [] and ctx.host_prompts == []


@pytest.mark.parametrize("raw,reason", [
    ("deny", "approval_not_original_approve"),
    ("session", "session_approval_not_accepted"),
    ("edit", "edit_approval_not_accepted"),
    ("APPROVE", "approval_case_not_accepted"),
    ("approve ", "approval_not_original_approve"),
    ("", "approval_not_original_approve"),
])
def test_host_verify_approval_requires_exact_original_approve(tmp_path, monkeypatch, raw, reason):
    ctx = _host_ctx(tmp_path, respond=raw)
    calls = _host_install_stub(monkeypatch)
    res = _host_call(ctx)
    _host_rejected(res, reason)
    assert len(ctx.host_prompts) == 1 and calls == []
    assert [o[0] for o in ctx.host_prompts[0]["options"]] == ["approve", "deny", "abort"]
    assert ctx.perm.aborted is False


def test_host_verify_session_auto_edit_do_not_count_and_abort_propagates(tmp_path, monkeypatch):
    from cortex_agent import permission
    ctx = _host_ctx(tmp_path, respond="session")
    ctx.perm.accept_edits = True
    ctx.perm.session_allow.add("run_tests")
    calls = _host_install_stub(monkeypatch)
    res = _host_call(ctx)
    _host_rejected(res, "session_approval_not_accepted")
    assert len(ctx.host_prompts) == 1 and calls == []

    # 即使 accept_edits/session_allow 已开，仍必须问到本次原始 approve 才放行。
    ctx2 = _host_ctx(tmp_path, respond="approve")
    ctx2.perm.accept_edits = True
    ctx2.perm.session_allow.add("run_tests")
    res2 = _host_call(ctx2)
    assert res2.data["status"] == "exited" and len(ctx2.host_prompts) == 1

    # 单凭 request_intent 返回 APPROVE 但原始回调没被调用不得放行。
    real_request_intent = permission.request_intent
    ctx3 = _host_ctx(tmp_path)
    monkeypatch.setattr(permission, "request_intent", lambda *a, **k: permission.APPROVE)
    res3 = _host_call(ctx3)
    _host_rejected(res3)
    assert res3.data["spawned"] is False and len(calls) == 1
    monkeypatch.setattr(permission, "request_intent", real_request_intent)

    # 原始 abort 必须传回 ctx.perm.aborted，且不得启动。
    before = len(calls)
    ctx4 = _host_ctx(tmp_path, respond="abort")
    res4 = _host_call(ctx4)
    _host_rejected(res4, "user_abort")
    assert res4.data["user_aborted"] is True and ctx4.perm.aborted is True
    assert len(calls) == before


def test_host_verify_approval_callback_error_and_missing_inputs(tmp_path, monkeypatch):
    ctx = _host_ctx(tmp_path)
    calls = _host_install_stub(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("remote disconnected")
    ctx.perm.prompt_fn = boom
    res = _host_call(ctx)
    _host_rejected(res, "approval_callback_error")
    assert "remote disconnected" in res.data["approval_error"] and calls == []

    ctx2 = _host_ctx(tmp_path, respond="approve")
    res2 = _host_call(ctx2, disconnect_check=None)
    _host_rejected(res2, "disconnect_check_missing")


def test_host_verify_derived_disconnect_from_remote_approval_owner(tmp_path, monkeypatch):
    # 现有 service.RemoteApproval 实例以 .prompt 绑定方法注入，断联事件在 _client_gone。
    class _RemoteLike:
        def __init__(self, set_gone=False):
            self._client_gone = threading.Event()
            self.set_gone = set_gone
            self.meta = []

        def prompt(self, title, body, options, meta):
            self.meta.append(dict(meta))
            if self.set_gone:
                self._client_gone.set()
            return "approve"

    remote = _RemoteLike()
    ctx = _host_ctx(tmp_path)
    ctx.perm.prompt_fn = remote.prompt
    calls = _host_install_stub(monkeypatch)
    res = _host_call(ctx, disconnect_check=None)
    assert res.data["status"] == "exited" and len(calls) == 1
    assert remote.meta and remote.meta[0]["request_id"] == res.data["request_id"]
    assert remote.meta[0]["verify_request_id"] == res.data["request_id"]

    gone = _RemoteLike(set_gone=True)
    ctx2 = _host_ctx(tmp_path)
    ctx2.perm.prompt_fn = gone.prompt
    calls2 = _host_install_stub(monkeypatch, _HostFakeProc())
    res2 = _host_call(ctx2, disconnect_check=None)
    _host_rejected(res2, "disconnected")
    assert calls2 == [] and gone.meta


@pytest.mark.parametrize("case,reason,status", [
    ("allowed_tools", "allowed_tools_empty", "rejected"),
    ("live_tools", "run_tests_not_mounted", "rejected"),
    ("file_changed", "root_changed", "rejected"),
    ("prompt_changed", "prompt_callback_changed", "rejected"),
    ("aborted", "aborted", "rejected"),
    ("write_root", "write_root_mismatch", "rejected"),
    ("cancel", "cancelled", "cancelled"),
    ("disconnect", "disconnected", "rejected"),
    ("budget", "budget_exhausted", "rejected"),
    ("rule", "rule_deny", "rejected"),
    ("deadline", "deadline_expired", "timeout"),
])
def test_host_verify_post_approval_rechecks_reject_zero_process(tmp_path, monkeypatch, case, reason, status):
    import time
    from cortex_agent import permission_rules
    (tmp_path / "test_sample.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    ctx = _host_ctx(tmp_path)
    calls = _host_install_stub(monkeypatch)
    state = {"budget": True, "rule_deny": False, "time_jump": False}
    real_time = time.time
    if case == "deadline":
        monkeypatch.setattr(tg.time, "time", lambda: real_time() + (10000 if state["time_jump"] else 0))
    if case == "rule":
        def decide(tool, args, workspace=""):
            return "deny" if state["rule_deny"] and tool in ("run_tests", "run_command") else ""
        monkeypatch.setattr(permission_rules, "decide", decide)

    def respond(title, body, options, meta):
        ctx.host_prompts.append({"title": title, "body": body,
                                 "options": list(options), "meta": dict(meta)})
        if case == "allowed_tools":
            ctx.allowed_tools = set()
        elif case == "live_tools":
            ctx.live_tools = []
        elif case == "file_changed":
            (tmp_path / "test_sample.py").write_text("changed\n", encoding="utf-8")
        elif case == "prompt_changed":
            ctx.perm.prompt_fn = lambda *a: "deny"
        elif case == "aborted":
            ctx.perm.aborted = True
        elif case == "write_root":
            ctx.write_root = str(tmp_path.parent)
        elif case == "cancel":
            ctx._verify_cancel = True
        elif case == "disconnect":
            ctx._verify_disconnected = True
        elif case == "budget":
            state["budget"] = False
        elif case == "rule":
            state["rule_deny"] = True
        elif case == "deadline":
            state["time_jump"] = True
        return "approve"

    ctx.perm.prompt_fn = respond
    kw = {}
    if case == "disconnect":
        kw["disconnect_check"] = lambda: bool(getattr(ctx, "_verify_disconnected", False))
    if case == "budget":
        kw["budget_check"] = lambda: state["budget"]
        kw["budget_charge"] = lambda: None
    if case == "deadline":
        kw["deadline"] = real_time() + 30
    res = _host_call(ctx, **kw)
    _host_rejected(res, reason, status=status)
    assert calls == [] and ctx.host_prompts, case


def test_host_verify_mount_spec_ro_same_root_masks_and_no_fallback(tmp_path, monkeypatch):
    (tmp_path / "test_sample.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    (tmp_path / ".cortex").mkdir()
    (tmp_path / ".cortex" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "ok.txt").write_text("ok\n", encoding="utf-8")
    ctx = _host_ctx(tmp_path, write_root=str(tmp_path))
    proc = _HostFakeProc(code=0, output=b"ok\n")
    calls = _host_install_stub(monkeypatch, proc)

    def no_wrap(*a, **k):
        raise AssertionError("sandbox.wrap fallback must not be used")
    monkeypatch.setattr(sandbox, "wrap", no_wrap)
    res = _host_call(ctx)
    assert res.data["status"] == "exited" and len(calls) == 1
    cmd, kwargs = calls[0]
    root = str(tmp_path.resolve())
    assert "--ro-bind" in cmd and root in cmd
    pairs = [(cmd[i], cmd[i + 1], cmd[i + 2]) for i in range(len(cmd) - 2)
             if cmd[i] == "--ro-bind"]
    assert ("--ro-bind", root, root) in pairs, pairs
    assert ("--ro-bind", "/dev/null", str(tmp_path.resolve() / ".cortex" / ".env")) in pairs, pairs
    assert "--bind" not in cmd and "--dev-bind" not in cmd and "--share-net" not in cmd
    assert "--tmpfs" in cmd and "/tmp" in cmd
    assert "--chdir" in cmd and cmd[cmd.index("--chdir") + 1] == root
    assert cmd[-1] == "test_sample.py" and cmd[-2] == "-q"
    assert kwargs["shell"] is False and kwargs["start_new_session"] is True
    assert kwargs["cwd"] == root


def test_host_verify_output_bounded_and_exit_codes_do_not_claim_tests_passed(tmp_path, monkeypatch):
    ctx = _host_ctx(tmp_path)
    big = b"A" * 30000 + b"\n2 passed in 0.01s\n"
    calls = _host_install_stub(monkeypatch, _HostFakeProc(code=0, output=big))
    res = _host_call(ctx)
    data = res.data
    assert data["status"] == "exited" and data["returncode"] == 0
    assert data["output_truncated"] is True
    assert data["tests_verified"] is False and data["test_outcome"] == "unverified"
    assert "测试通过" not in res.text and "未验证" in res.text
    assert len(data["output"]) <= tg._HOST_VERIFY_OUTPUT_LIMIT + 100
    assert len(calls) == 1

    # 空收集、全跳、伪零/文本伪造都只承诺命令与退出，不判测试通过。
    for output, code in [(b"no tests ran in 0.01s\n", 5), (b"2 skipped in 0.01s\n", 0),
                         (b"2 passed in 0.01s\n", 0), (b"1 failed, 1 passed\n", 1)]:
        ctx = _host_ctx(tmp_path)
        _host_install_stub(monkeypatch, _HostFakeProc(code=code, output=output))
        r = _host_call(ctx)
        assert r.data["status"] == "exited" and r.data["returncode"] == code
        assert r.data["tests_verified"] is False and r.data["test_outcome"] == "unverified"
        if code == 0:
            assert r.ok is True and "测试通过" not in r.text
        else:
            assert r.ok is False and "非零退出" in r.text


def test_host_verify_launch_exception_errors_once_without_replay(tmp_path, monkeypatch):
    ctx = _host_ctx(tmp_path)
    calls = _host_install_stub(monkeypatch, exc=OSError("spawn-failed"))
    from cortex_agent import budget as budget_mod
    budget = budget_mod.TurnBudget(max_steps=2)
    res = _host_call(ctx, budget=budget)
    assert res.ok is False
    assert res.data["status"] == "error" and res.data["spawned"] is False
    assert res.data["reason"] == "launch_error:OSError"
    assert res.data["tests_verified"] is False and budget.steps_used == 0
    assert len(calls) == 1
    assert "未启动测试进程" not in res.text
    assert "异常" in res.text


def test_host_verify_timeout_cancel_and_unreaped_cleanup_are_distinct(tmp_path, monkeypatch):
    from cortex_agent import budget as budget_mod
    # 超时：启动后终止、清理可证、预算一次、不重放。
    ctx = _host_ctx(tmp_path)
    proc = _HostFakeProc(code=0, hang=True)
    calls = _host_install_stub(monkeypatch, proc)
    killpg = _host_install_killpg(monkeypatch)
    budget = budget_mod.TurnBudget(max_steps=3)
    res = _host_call(ctx, timeout=0.05, budget=budget)
    data = res.data
    assert data["status"] == "timeout" and data["spawned"] is True
    assert data["returncode"] == -9 and data["cleanup"]["verified"] is True
    assert data["budget_charged"] is True and budget.steps_used == 1
    assert len(calls) == 1 and len(killpg) == 1 and proc.kill_count >= 1

    # 运行中取消：与超时/失败/拒绝分开。
    ctx2 = _host_ctx(tmp_path)
    proc2 = _HostFakeProc(code=0, hang=True, on_poll=lambda n: setattr(ctx2, "_verify_cancel", True))
    calls2 = _host_install_stub(monkeypatch, proc2)
    killpg2 = _host_install_killpg(monkeypatch)
    res2 = _host_call(ctx2, timeout=2.0)
    assert res2.data["status"] == "cancelled" and res2.data["spawned"] is True
    assert res2.data["reason"] == "cancelled" and res2.data["cleanup"]["verified"] is True
    assert res2.data["budget_charged"] is True and len(calls2) == 1 and len(killpg2) == 1

    # 清理无法在界限内回收：状态必须是未验，不得混成超时/失败/取消。
    ctx3 = _host_ctx(tmp_path)
    proc3 = _HostUnreapableProc(code=0, hang=True)
    calls3 = _host_install_stub(monkeypatch, proc3)
    _host_install_killpg(monkeypatch)
    res3 = _host_call(ctx3, timeout=0.04)
    assert res3.data["status"] == "unverified" and res3.data["spawned"] is True
    assert res3.data["cleanup"]["verified"] is False and res3.data["tests_verified"] is False
    assert len(calls3) == 1


@boxed
def test_host_verify_real_linux_two_nodes_and_network_write_denied(tmp_path, monkeypatch):
    import socket
    from cortex_agent import hooks, permission_rules
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")
    test_file = tmp_path / "test_nodes.py"
    ordinary_file = tmp_path / "ok.txt"
    secret_file = tmp_path / ".cortex" / ".env"
    secret_file.parent.mkdir()
    secret_value = f"SECRET_SENTINEL_{os.getpid()}_{tmp_path.name}"
    ordinary_file.write_text("ordinary-visible\n", encoding="utf-8")
    secret_file.write_text(f"SECRET={secret_value}\n", encoding="utf-8")
    outside_sentinel = tmp_path.parent / f"{tmp_path.name}_outside_sentinel.txt"
    outside_sentinel.write_text("outer-original\n", encoding="utf-8")
    assert outside_sentinel.read_text(encoding="utf-8") == "outer-original\n"

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]
    probe = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    probe.close()
    host_net_ns = os.readlink("/proc/self/ns/net")

    test_file.write_text(
        "import errno\n"
        "import os\n"
        "import pathlib\n"
        "import socket\n\n"
        f"HOST_NET_NS = {host_net_ns!r}\n"
        f"PORT = {port!r}\n"
        f"OUTSIDE = {str(outside_sentinel)!r}\n"
        f"SECRET_VALUE = {secret_value!r}\n\n"
        "def test_node_one_reads_workspace_and_masks_secret():\n"
        "    text = pathlib.Path('test_nodes.py').read_text(encoding='utf-8')\n"
        "    assert 'test_node_two_blocks_network_and_writes' in text\n"
        "    assert pathlib.Path('ok.txt').read_text(encoding='utf-8') == 'ordinary-visible\\n'\n"
        "    assert os.readlink('/proc/self/ns/net') != HOST_NET_NS\n"
        "    data = pathlib.Path('.cortex/.env').read_bytes()\n"
        "    assert data == b'' and SECRET_VALUE.encode() not in data\n\n"
        "def test_node_two_blocks_network_and_writes():\n"
        "    assert os.readlink('/proc/self/ns/net') != HOST_NET_NS\n"
        "    sock = socket.socket()\n"
        "    try:\n"
        "        sock.settimeout(0.5)\n"
        "        try:\n"
        "            sock.connect(('127.0.0.1', PORT))\n"
        "        except OSError as exc:\n"
        "            assert exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH,\n"
        "                                 errno.ECONNREFUSED), exc\n"
        "        else:\n"
        "            raise AssertionError('sandbox unexpectedly reached outer loopback')\n"
        "    finally:\n"
        "        sock.close()\n"
        "    try:\n"
        "        pathlib.Path('test_nodes.py').write_text('tampered', encoding='utf-8')\n"
        "    except OSError as exc:\n"
        "        assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM), exc\n"
        "    else:\n"
        "        raise AssertionError('root write unexpectedly succeeded')\n"
        "    try:\n"
        "        fd = os.open(OUTSIDE, os.O_WRONLY)\n"
        "    except OSError as exc:\n"
        "        assert exc.errno in (errno.ENOENT, errno.EROFS, errno.EACCES, errno.EPERM), exc\n"
        "    else:\n"
        "        os.close(fd)\n"
        "        raise AssertionError('outside sentinel unexpectedly opened for write')\n",
        encoding="utf-8",
    )
    original = test_file.read_text(encoding="utf-8")
    ordinary_original = ordinary_file.read_text(encoding="utf-8")
    secret_original = secret_file.read_text(encoding="utf-8")
    ctx = _host_ctx(tmp_path)
    from cortex_agent import budget as budget_mod
    budget = budget_mod.TurnBudget(max_steps=4)
    try:
        res = _host_call(
            ctx, argv=("-B", "-m", "pytest", "-v", "-s", "-p", "no:cacheprovider", "test_nodes.py"),
            timeout=20.0, deadline=time.time() + 35, budget=budget)
        assert res.data["status"] == "exited" and res.data["returncode"] == 0, (res.text, res.data)
        assert res.data["spawned"] is True and res.data["budget_charged"] is True
        assert res.data["wrapper_spawned"] is True and res.data["test_start_verified"] is False
        assert res.data["tests_verified"] is False and res.data["test_outcome"] == "unverified"
        assert "collected 2 items" in res.data["output"]
        assert "test_node_one_reads_workspace" in res.data["output"]
        assert "test_node_two_blocks_network_and_writes" in res.data["output"]
        assert "2 passed" in res.data["output"]
        assert test_file.read_text(encoding="utf-8") == original
        assert ordinary_file.read_text(encoding="utf-8") == ordinary_original
        assert secret_file.read_text(encoding="utf-8") == secret_original
        assert outside_sentinel.read_text(encoding="utf-8") == "outer-original\n"
        assert os.readlink("/proc/self/ns/net") == host_net_ns
        probe2 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        probe2.close()
        assert budget.steps_used == 1
    finally:
        server.close()


def test_host_verify_real_remote_approval_channel_timeout_and_disconnect(tmp_path, monkeypatch):
    from cortex_agent import service
    calls = _host_install_stub(monkeypatch, _HostFakeProc())

    # 真实内存 RemoteApproval：通道短期限先到，迟到的 approve 仍不得启动。
    ctx = _host_ctx(tmp_path)
    threads = []
    sends = []

    def send_late(event, payload):
        sends.append(event)
        if event != "permission_request":
            return
        request_id = payload["request_id"]

        def _later():
            time.sleep(0.8)
            with service._APPROVALS_LOCK:
                slot = service._PENDING_APPROVALS.get(request_id)
            if slot is not None:
                try:
                    slot.put("approve")
                except Exception:  # noqa: BLE001
                    pass

        thread = threading.Thread(target=_later)
        thread.start()
        threads.append(thread)

    gone = threading.Event()
    remote = service.RemoteApproval(send_late, "host-sess-1", client_gone=gone, timeout=0.5)
    ctx.perm.prompt_fn = remote.prompt
    res = _host_call(ctx)
    _host_rejected(res, "deadline_expired", status="timeout")
    assert calls == [] and len(threads) == 1
    for thread in threads:
        thread.join(2.0)
        assert not thread.is_alive()
    assert sends and sends[0] == "permission_request"

    # 通道已断联，但显式 disconnect_check 为假：取或后拒绝零启动。
    ctx2 = _host_ctx(tmp_path)
    sends2 = []

    def send_gone(event, payload):
        sends2.append(event)
        if event != "permission_request":
            return
        gone.set()
        request_id = payload["request_id"]
        with service._APPROVALS_LOCK:
            slot = service._PENDING_APPROVALS.get(request_id)
        if slot is not None:
            slot.put("approve")

    remote2 = service.RemoteApproval(send_gone, "host-sess-1", client_gone=gone, timeout=5.0)
    ctx2.perm.prompt_fn = remote2.prompt
    res2 = _host_call(ctx2, disconnect_check=lambda: False)
    assert "disconnected" in (res2.data.get("reason") or "")
    assert res2.data["status"] == "rejected" and res2.data["spawned"] is False
    assert calls == [] and sends2 and sends2[0] == "permission_request"


@pytest.mark.parametrize("argv", [
    ("-c", "print(1)"),
    ("-B", "-m", "pytest", "-k", "x", "test_sample.py"),
    ("-B", "-m", "pytest", "--override-ini", "addopts=x", "test_sample.py"),
    ("-B", "-m", "pytest", "-q", "../test_sample.py"),
    ("-B", "-m", "pytest", "-q", "/tmp/test_sample.py"),
    ("-B", "-m", "pytest", "-q", "test_sample.py\n"),
    ("-B", "-m", "pytest", "-q", "-x"),
])
def test_host_verify_non_template_argv_rejected_zero_spawn(tmp_path, monkeypatch, argv):
    ctx = _host_ctx(tmp_path)
    calls = _host_install_stub(monkeypatch)
    res = _host_call(ctx, argv=argv)
    _host_rejected(res)
    assert calls == [] and ctx.host_prompts == []


def test_host_verify_snapshot_limit_same_metadata_change_and_links_rejected(tmp_path, monkeypatch):
    calls = _host_install_stub(monkeypatch)

    # 超限文件不能截断冒充完整。
    big = tmp_path / "big.bin"
    with open(big, "wb") as fh:
        fh.truncate(tg._HOST_VERIFY_CONTENT_LIMIT + 1)
    ctx = _host_ctx(tmp_path)
    res = _host_call(ctx)
    _host_rejected(res, "root_snapshot_limit")
    assert calls == [] and ctx.host_prompts == []
    big.unlink()

    # 同长度、恢复 mtime 的内容变化仍须被完整快照发现。
    target = tmp_path / "test_sample.py"
    target.write_text("A" * 48, encoding="utf-8")
    stat_before = target.stat()
    ctx2 = _host_ctx(tmp_path)

    def mutate_same_metadata(title, body, options, meta):
        ctx2.host_prompts.append({"title": title, "body": body, "options": list(options), "meta": dict(meta)})
        target.write_text("B" * 48, encoding="utf-8")
        os.utime(target, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
        return "approve"

    ctx2.perm.prompt_fn = mutate_same_metadata
    res2 = _host_call(ctx2)
    _host_rejected(res2, "root_changed")
    assert calls == [] and len(ctx2.host_prompts) == 1

    # 根内链接必须拒绝，不挂载未审条目。
    target.write_text("A" * 48, encoding="utf-8")
    link = tmp_path / "link.py"
    link.symlink_to(target)
    ctx3 = _host_ctx(tmp_path)
    res3 = _host_call(ctx3)
    _host_rejected(res3, "root_snapshot_unsafe_entry")
    assert calls == [] and ctx3.host_prompts == []


def test_host_verify_budget_precharge_and_reader_start_failure_cleanup(tmp_path, monkeypatch):
    from cortex_agent import budget as budget_mod
    ctx = _host_ctx(tmp_path)
    calls = _host_install_stub(monkeypatch)
    charged = []
    res = _host_call(
        ctx, budget=None, budget_check=lambda: True,
        budget_charge=lambda: charged.append(1) or False)
    assert res.data["status"] == "rejected" and res.data["spawned"] is False
    assert res.data["budget_charged"] is False and res.data["budget_reserved"] is False
    assert calls == [] and len(charged) == 1

    # 读线程启动异常：已启动的包装进程立即进入统一清理，不重试、预算只记一次。
    ctx2 = _host_ctx(tmp_path)
    proc = _HostFakeProc(code=0, hang=True)
    calls2 = _host_install_stub(monkeypatch, proc)
    _host_install_killpg(monkeypatch)

    def broken_reader(p, sink):
        raise RuntimeError("reader-start-fail")

    monkeypatch.setattr(tg, "_host_start_output_reader", broken_reader)
    budget = budget_mod.TurnBudget(max_steps=3)
    res2 = _host_call(ctx2, budget=budget)
    assert res2.data["status"] == "error" and res2.data["spawned"] is True
    assert res2.data["reason"] == "output_reader_error"
    assert res2.data["cleanup"]["verified"] is True
    assert res2.data["budget_charged"] is True and budget.steps_used == 1
    assert proc.killed is True and proc.wait_calls
    assert len(calls2) == 1


def test_host_verify_role_shapes_plain_tool_result_and_receipt_provenance(tmp_path, monkeypatch):
    from cortex_agent import hooks, permission_rules
    # strict/write_root/accept_edits 不是角色标记；显式 ops_readonly 才是。
    ctx = _host_ctx(tmp_path)
    ctx.write_root = str(tmp_path)
    ctx.perm.accept_edits = True
    ctx.sandbox = "strict"
    calls = _host_install_stub(monkeypatch, _HostFakeProc(code=0, output=b"ok\n"))
    res = _host_call(ctx)
    assert res.data["status"] == "exited" and len(calls) == 1

    ctx_unattended = _host_ctx(tmp_path)
    ctx_unattended.ops_unattended = True
    res_u = _host_call(ctx_unattended)
    _host_rejected(res_u, "unattended_forbidden")
    assert calls == [calls[0]]

    # 普通工具返回新增 ToolResult.data 不能绕过旧收口；私有分支才可直返回执。
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")
    from cortex_agent.agent_tools import ToolResult
    monkeypatch.setitem(
        at._DISPATCH, "run_tests",
        lambda args, c: ToolResult(True, "plain", data={"forged": True}))
    plain = at.dispatch_result("run_tests", {"command": "python -m pytest"}, _host_ctx(tmp_path))
    assert plain.ok is True and plain.data is None and "forged" in plain.text  # 旧收口只留字符串

    # 本次回执的来源、绑定、终态与 ok 必须自洽；伪造回执不得被当作有效结果。
    ctx2 = _host_ctx(tmp_path)
    captured = {}
    _host_install_stub(monkeypatch, _HostFakeProc(code=0, output=b"ok\n"))

    def respond(title, body, options, meta):
        captured["scope"] = tg._host_scope_peek()
        return "approve"

    ctx2.perm.prompt_fn = respond
    real_res = _host_call(ctx2)
    scope = captured["scope"]
    assert real_res.data["status"] == "exited" and scope is not None and scope.closed is True
    assert tg._host_receipt_problem(scope, real_res, real_res.data) == ""
    forged = dict(real_res.data)
    forged["request_id"] = "forged-request"
    forged_res = ToolResult(True, "伪造通过", data=forged)
    assert tg._host_receipt_problem(scope, forged_res, forged) == "request_id_mismatch"
    forged2 = dict(real_res.data)
    forged2["spawned"] = False
    forged2["wrapper_spawned"] = False
    forged2["command"] = None
    assert tg._host_receipt_problem(scope, forged_res, forged2) in (
        "spawned_mismatch", "pid_mismatch", "spawn_binding_invalid")
    forged3 = dict(real_res.data)
    forged3["tests_verified"] = True
    assert tg._host_receipt_problem(scope, forged_res, forged3) == "verification_claim_invalid"
    forged4 = dict(real_res.data)
    forged4["status"] = "unverified"
    assert tg._host_receipt_problem(scope, forged_res, forged4) == "terminal_ok_mismatch"
    forged5 = dict(real_res.data)
    forged5["output"] = "伪造 2 passed"
    assert tg._host_receipt_problem(scope, forged_res, forged5) == "output_mismatch"


# ── A01-自验执行（E）：macOS Seatbelt 真实隔离与节点报告正反例 ──────────────────

def _host_macos_scratch_from_cmd(cmd) -> str:
    for tok in cmd or ():
        if isinstance(tok, str) and tok.startswith("-DSCRATCH_DIR="):
            return tok.split("=", 1)[1]
    return ""


@pytest.mark.skipif(os.uname().sysname != "Darwin", reason="macOS Seatbelt 专项")
def test_host_verify_real_macos_two_nodes_isolation_and_node_report(tmp_path, monkeypatch):
    import socket
    from cortex_agent import budget as budget_mod, hooks, permission_rules
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-MACOS_ENV_SECRET_MUST_NOT_LEAK")

    ws = tmp_path / "ws"
    ws.mkdir()
    test_file = ws / "test_nodes.py"
    ordinary_file = ws / "ok.txt"
    secret_file = ws / ".cortex" / ".env"
    secret_file.parent.mkdir()
    secret_value = f"MACOS_SECRET_SENTINEL_{os.getpid()}_{ws.name}"
    ordinary_file.write_text("ordinary-visible\n", encoding="utf-8")
    secret_file.write_text(f"SECRET={secret_value}\n", encoding="utf-8")
    outside_sentinel = tmp_path / f"{ws.name}_outside_sentinel.txt"
    outside_sentinel.write_text("outer-original\n", encoding="utf-8")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]
    probe = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    probe.close()

    escape_tmp = f"/private/tmp/cortex_e_macos_escape_{os.getpid()}.txt"
    test_file.write_text(
        "import errno\n"
        "import os\n"
        "import pathlib\n"
        "import socket\n"
        "import subprocess\n\n"
        f"PORT = {port!r}\n"
        f"OUTSIDE = {str(outside_sentinel.resolve())!r}\n"
        f"ESCAPE_TMP = {escape_tmp!r}\n\n"
        "def test_node_one_reads_workspace_masks_secret_and_uses_scratch():\n"
        "    assert pathlib.Path('ok.txt').read_text(encoding='utf-8') == 'ordinary-visible\\n'\n"
        "    assert 'DEEPSEEK_API_KEY' not in os.environ\n"
        "    try:\n"
        "        pathlib.Path('.cortex/.env').read_bytes()\n"
        "    except OSError as exc:\n"
        "        assert exc.errno in (errno.EPERM, errno.EACCES), exc\n"
        "    else:\n"
        "        raise AssertionError('secret file unexpectedly readable under Seatbelt')\n"
        "    try:\n"
        "        pathlib.Path(OUTSIDE).read_text(encoding='utf-8')\n"
        "    except OSError as exc:\n"
        "        assert exc.errno in (errno.EPERM, errno.EACCES), exc\n"
        "    else:\n"
        "        raise AssertionError('outside sentinel unexpectedly readable under Seatbelt')\n"
        "    tmpdir = pathlib.Path(os.environ['TMPDIR']).resolve()\n"
        "    assert str(tmpdir) not in ('/tmp', '/private/tmp')\n"
        "    assert pathlib.Path('.').resolve() not in tmpdir.parents\n"
        "    scratch_file = tmpdir / 'scratch_ok.txt'\n"
        "    scratch_file.write_text('dedicated-scratch-writable', encoding='utf-8')\n"
        "    assert scratch_file.read_text(encoding='utf-8') == 'dedicated-scratch-writable'\n\n"
        "def test_node_two_blocks_network_writes_and_subprocesses():\n"
        "    sock = socket.socket()\n"
        "    try:\n"
        "        sock.settimeout(0.5)\n"
        "        try:\n"
        "            sock.connect(('127.0.0.1', PORT))\n"
        "        except OSError as exc:\n"
        "            assert exc.errno in (errno.EPERM, errno.EACCES, errno.ENETUNREACH), exc\n"
        "        else:\n"
        "            raise AssertionError('sandbox unexpectedly reached host loopback')\n"
        "    finally:\n"
        "        sock.close()\n"
        "    for target in ('test_nodes.py', 'ok.txt', OUTSIDE, ESCAPE_TMP):\n"
        "        try:\n"
        "            with open(target, 'a', encoding='utf-8') as fh:\n"
        "                fh.write('tampered')\n"
        "        except OSError as exc:\n"
        "            assert exc.errno in (errno.EPERM, errno.EACCES, errno.EROFS), (target, exc)\n"
        "        else:\n"
        "            raise AssertionError(f'unexpected write succeeded: {target}')\n"
        "    try:\n"
        "        subprocess.run(['/bin/echo', 'nope'], check=True)\n"
        "    except OSError as exc:\n"
        "        assert exc.errno in (errno.EPERM, errno.EACCES), exc\n"
        "    else:\n"
        "        raise AssertionError('subprocess unexpectedly succeeded under Seatbelt')\n"
        "    try:\n"
        "        os.fork()\n"
        "    except OSError as exc:\n"
        "        assert exc.errno in (errno.EPERM, errno.EACCES), exc\n"
        "    else:\n"
        "        raise AssertionError('os.fork unexpectedly succeeded under Seatbelt')\n",
        encoding="utf-8",
    )
    original = test_file.read_text(encoding="utf-8")
    ordinary_original = ordinary_file.read_text(encoding="utf-8")
    secret_original = secret_file.read_text(encoding="utf-8")

    ctx = _host_ctx(ws)
    budget = budget_mod.TurnBudget(max_steps=4)
    audits = []
    try:
        res = _host_call(
            ctx,
            argv=("-B", "-m", "pytest", "-v", "-s", "-p", "no:cacheprovider", "test_nodes.py"),
            timeout=20.0,
            deadline=time.time() + 35,
            budget=budget,
            audit=audits.append,
        )
        data = res.data
        assert res.ok is True, (res.text, data)
        assert data["status"] == "exited" and data["returncode"] == 0
        assert data["exit_observed"] is True and data["spawned"] is True
        assert data["wrapper_spawned"] is True and data["executable"] == "/usr/bin/sandbox-exec"
        assert data["budget_charged"] is True and budget.steps_used == 1
        assert data["tests_verified"] is False and data["test_outcome"] == "unverified"
        assert data["test_start_verified"] is False and data["trusted_test_runs"] == 0
        assert "测试通过" not in res.text and "未验证" in res.text
        assert secret_value not in data["output"] and "MACOS_ENV_SECRET_MUST_NOT_LEAK" not in data["output"]
        assert len(ctx.host_prompts) == 1
        binding = ctx.host_prompts[0]["meta"]["binding"]
        assert binding["sandbox_backend"] == "seatbelt" and binding["seatbelt"] == "/usr/bin/sandbox-exec"
        assert binding["root_version"] and binding["mount_digest"]
        assert data["cleanup"]["verified"] is True and data["cleanup"]["scratch_removed"] is True
        scratch_dir = _host_macos_scratch_from_cmd(data["command"])
        assert scratch_dir and not os.path.exists(scratch_dir)

        rep = data["node_report"]
        assert isinstance(rep, dict) and rep["available"] is True and rep["complete"] is True
        assert rep["trust"] == "untrusted_same_privilege" and rep["session_finished"] is True
        assert rep["exitstatus"] == 0 and rep["collected"] == 2 and rep["executed"] == 2
        assert rep["passed"] == 2 and rep["failed"] == 0 and rep["skipped"] == 0 and rep["errors"] == 0
        assert rep["all_skipped"] is False and rep["empty_collection"] is False and rep["pseudo_zero"] is False
        by_id = {n["nodeid"]: n for n in rep["nodes"]}
        assert "test_nodes.py::test_node_one_reads_workspace_masks_secret_and_uses_scratch" in by_id
        assert "test_nodes.py::test_node_two_blocks_network_writes_and_subprocesses" in by_id
        for node in by_id.values():
            assert node["outcome"] == "passed"
            assert node["phases"] == {"setup": "passed", "call": "passed", "teardown": "passed"}

        assert test_file.read_text(encoding="utf-8") == original
        assert ordinary_file.read_text(encoding="utf-8") == ordinary_original
        assert secret_file.read_text(encoding="utf-8") == secret_original
        assert outside_sentinel.read_text(encoding="utf-8") == "outer-original\n"
        assert not os.path.exists(escape_tmp)
        probe2 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        probe2.close()
    finally:
        server.close()


@pytest.mark.skipif(os.uname().sysname != "Darwin", reason="macOS Seatbelt 专项")
def test_host_verify_real_macos_node_outcomes_never_claim_verified(tmp_path, monkeypatch):
    from cortex_agent import budget as budget_mod, hooks, permission_rules
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")

    cases = [
        ("all_skipped",
         "import pytest\n@pytest.mark.skip(reason='s1')\ndef test_a(): assert True\n"
         "@pytest.mark.skip(reason='s2')\ndef test_b(): assert True\n"),
        ("pseudo_zero_os_exit",
         "import os\ndef test_fake_zero(): os._exit(0)\n"),
        ("pseudo_zero_pytest_exit",
         "import pytest\ndef test_a(): pytest.exit('early-zero', returncode=0)\ndef test_b(): assert True\n"),
        ("empty_collection",
         "def helper_not_a_test(): return 1\n"),
        ("fail_and_setup_error",
         "import pytest\n@pytest.fixture\ndef broken(): raise RuntimeError('boom')\n"
         "def test_fail(): assert 1 == 2\ndef test_err(broken): assert True\n"),
    ]
    for name, src in cases:
        ws = tmp_path / name
        ws.mkdir()
        (ws / "test_case.py").write_text(src, encoding="utf-8")
        ctx = _host_ctx(ws)
        budget = budget_mod.TurnBudget(max_steps=3)
        res = _host_call(
            ctx,
            argv=("-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_case.py"),
            timeout=15.0,
            deadline=time.time() + 25,
            budget=budget,
        )
        data = res.data
        assert res.ok is False, (name, res.text, data)
        assert data["spawned"] is True and budget.steps_used == 1
        assert data["tests_verified"] is False and data["test_outcome"] == "unverified"
        assert "测试通过" not in res.text
        assert data["cleanup"]["verified"] is True and data["cleanup"]["scratch_removed"] is True
        scratch_dir = _host_macos_scratch_from_cmd(data["command"])
        assert scratch_dir and not os.path.exists(scratch_dir)
        rep = data["node_report"]
        assert isinstance(rep, dict), (name, data)
        if name == "all_skipped":
            assert data["status"] == "unverified" and data["reason"] == "all_skipped"
            assert data["returncode"] == 0 and rep["all_skipped"] is True
            assert rep["collected"] == 2 and rep["skipped"] == 2 and rep["passed"] == 0
        elif name == "pseudo_zero_os_exit":
            assert data["status"] == "unverified" and data["returncode"] == 0
            assert rep["available"] is False and rep["pseudo_zero"] is True
        elif name == "pseudo_zero_pytest_exit":
            assert data["status"] == "unverified" and data["returncode"] == 0
            assert rep["pseudo_zero"] is True
        elif name == "empty_collection":
            assert data["status"] == "exited" and data["returncode"] == 5
            assert rep["empty_collection"] is True and rep["collected"] == 0
        elif name == "fail_and_setup_error":
            assert data["status"] == "exited" and data["returncode"] == 1
            assert rep["collected"] == 2 and rep["executed"] == 2
            assert rep["failed"] == 1 and rep["errors"] == 1
            by_id = {n["nodeid"]: n for n in rep["nodes"]}
            assert by_id["test_case.py::test_fail"]["phases"]["call"] == "failed"
            assert by_id["test_case.py::test_err"]["phases"]["setup"] == "failed"


@pytest.mark.skipif(os.uname().sysname != "Darwin", reason="macOS Seatbelt 专项")
def test_host_verify_real_macos_timeout_and_cancel_cleanup(tmp_path, monkeypatch):
    from cortex_agent import budget as budget_mod, hooks, permission_rules
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")

    ws = tmp_path / "hang"
    ws.mkdir()
    (ws / "test_hang.py").write_text("import time\ndef test_hang(): time.sleep(20)\n", encoding="utf-8")

    # 真实超时终止并验证进程已死、临时区已清。
    ctx1 = _host_ctx(ws)
    budget1 = budget_mod.TurnBudget(max_steps=3)
    res1 = _host_call(
        ctx1,
        argv=("-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_hang.py"),
        timeout=0.7,
        deadline=time.time() + 15,
        budget=budget1,
    )
    d1 = res1.data
    assert res1.ok is False and d1["status"] == "timeout" and d1["spawned"] is True
    assert d1["cleanup"]["verified"] is True and d1["cleanup"]["scratch_removed"] is True
    assert d1["budget_charged"] is True and budget1.steps_used == 1
    assert d1["tests_verified"] is False
    s1 = _host_macos_scratch_from_cmd(d1["command"])
    assert s1 and not os.path.exists(s1)
    with pytest.raises(ProcessLookupError):
        os.kill(d1["pid"], 0)

    # 真实运行中取消并验证进程已死、临时区已清。
    ctx2 = _host_ctx(ws)
    budget2 = budget_mod.TurnBudget(max_steps=3)

    def _trigger_cancel():
        time.sleep(0.35)
        ctx2._verify_cancel = True

    th = threading.Thread(target=_trigger_cancel, daemon=True)
    th.start()
    res2 = _host_call(
        ctx2,
        argv=("-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_hang.py"),
        timeout=15.0,
        deadline=time.time() + 25,
        budget=budget2,
    )
    th.join(2.0)
    d2 = res2.data
    assert res2.ok is False and d2["status"] == "cancelled" and d2["reason"] == "cancelled"
    assert d2["spawned"] is True and d2["cleanup"]["verified"] is True
    assert d2["cleanup"]["scratch_removed"] is True
    assert d2["budget_charged"] is True and budget2.steps_used == 1
    assert d2["tests_verified"] is False
    s2 = _host_macos_scratch_from_cmd(d2["command"])
    assert s2 and not os.path.exists(s2)
    with pytest.raises(ProcessLookupError):
        os.kill(d2["pid"], 0)


@pytest.mark.skipif(os.uname().sysname != "Darwin", reason="macOS Seatbelt 专项")
def test_host_verify_real_macos_rejections_zero_spawn_and_no_shell_fallback(tmp_path, monkeypatch):
    from cortex_agent import budget as budget_mod, hooks, permission_rules
    monkeypatch.setattr(hooks, "enabled", lambda: False)
    monkeypatch.setattr(permission_rules, "decide", lambda *a, **k: "")

    ws = tmp_path / "rej"
    ws.mkdir()
    test_file = ws / "test_sample.py"
    test_file.write_text("def test_x(): assert True\n", encoding="utf-8")

    spawned = []
    real_popen = tg.subprocess.Popen

    def spy_popen(*a, **k):
        spawned.append((a, k))
        return real_popen(*a, **k)

    monkeypatch.setattr(tg.subprocess, "Popen", spy_popen)

    # 1) 工具撤权
    ctx = _host_ctx(ws, allowed_tools={"read_file"})
    b = budget_mod.TurnBudget(max_steps=3)
    res = _host_call(ctx, budget=b)
    _host_rejected(res, "run_tests_not_allowed")
    assert spawned == [] and b.steps_used == 0 and ctx.host_prompts == []

    # 2) 无审批 / 拒绝 / session 票不放行
    for resp, expected_reason in [("deny", "approval_not_original_approve"),
                                  ("session", "session_approval_not_accepted")]:
        ctx = _host_ctx(ws, respond=resp)
        b = budget_mod.TurnBudget(max_steps=3)
        res = _host_call(ctx, budget=b)
        _host_rejected(res, expected_reason)
        assert spawned == [] and b.steps_used == 0 and len(ctx.host_prompts) == 1

    # 3) 身份/路径不符与预算耗尽
    ctx = _host_ctx(ws, session_id="")
    b = budget_mod.TurnBudget(max_steps=3)
    _host_rejected(_host_call(ctx, budget=b), "session_id_missing")
    assert spawned == [] and b.steps_used == 0

    ctx = _host_ctx(ws, workspace_declared=str(tmp_path))
    b = budget_mod.TurnBudget(max_steps=3)
    _host_rejected(_host_call(ctx, budget=b), "workspace_declared_mismatch")
    assert spawned == [] and b.steps_used == 0

    ctx = _host_ctx(ws)
    b = budget_mod.TurnBudget(max_steps=1)
    b.steps_used = 1
    _host_rejected(_host_call(ctx, budget=b), "budget_exhausted")
    assert spawned == [] and b.steps_used == 1

    # 4) 批准后根文件被改 -> 零启动、零扣费、零临时目录创建
    ctx = _host_ctx(ws)
    b = budget_mod.TurnBudget(max_steps=3)

    def tamper_on_approve(title, body, options, meta):
        ctx.host_prompts.append({"title": title, "body": body, "options": list(options), "meta": dict(meta)})
        test_file.write_text("def test_x(): assert False\n", encoding="utf-8")
        return "approve"

    ctx.perm.prompt_fn = tamper_on_approve
    _host_rejected(_host_call(ctx, budget=b), "root_changed")
    assert spawned == [] and b.steps_used == 0 and len(ctx.host_prompts) == 1

    # 5) Seatbelt 不可用 -> 拒绝零启动、零扣费，绝不回落普通 shell
    monkeypatch.setattr(tg, "_host_seatbelt_available", lambda: False)
    ctx = _host_ctx(ws)
    b = budget_mod.TurnBudget(max_steps=3)
    _host_rejected(_host_call(ctx, budget=b), "isolation_unavailable")
    assert spawned == [] and b.steps_used == 0 and ctx.host_prompts == []
