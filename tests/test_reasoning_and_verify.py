"""思考深度旋钮 + 完成前自验证门禁 + 通用自我批判 + 多轮修复（补齐四缺口）。"""
from __future__ import annotations

import subprocess

from cortex_agent.agent_tools import ToolContext


def _git_init(root):
    for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"],
              ["git", "config", "user.name", "t"]):
        subprocess.run(c, cwd=root, check=True)


# ── Phase 1：思考深度旋钮 ─────────────────────────────────────────────
def test_from_settings_injects_reasoning_effort(monkeypatch):
    from cortex_agent.providers import base
    monkeypatch.setattr(base.config if hasattr(base, "config") else __import__(
        "cortex_agent.config", fromlist=["x"]), "get_setting",
        lambda k, d=None: "high" if k == "reasoning_effort" else d)
    p = base.from_settings({"kind": "openai", "model": "deepseek-reasoner",
                            "base_url": "https://api.deepseek.com"}, "sk-x")
    assert p.reasoning_effort == "high"


def test_codex_reasoning_mapping():
    from cortex_agent.providers.codex_provider import _codex_reasoning
    assert _codex_reasoning("high") == {"summary": "auto", "effort": "high"}
    assert _codex_reasoning("auto") == {"summary": "auto"}            # auto 不指定 effort
    assert _codex_reasoning("off") == {"summary": "auto", "effort": "minimal"}


def test_openai_effort_gated_to_reasoning_models():
    from cortex_agent.providers.openai_compat import _reasoning_effort_for
    assert _reasoning_effort_for("deepseek-reasoner", "high") == "high"
    assert _reasoning_effort_for("o3-mini", "medium") == "medium"
    assert _reasoning_effort_for("deepseek-chat", "high") is None     # 普通模型不加 → 不 400
    assert _reasoning_effort_for("gpt-4o", "high") is None


def test_gemini_thinking_gated_to_25():
    from cortex_agent.providers.gemini_provider import _thinking_config
    assert _thinking_config("gemini-2.5-flash", "high") == {"thinkingBudget": 16384}
    assert _thinking_config("gemini-2.5-flash", "off") == {"thinkingBudget": 0}
    assert _thinking_config("gemini-1.5-pro", "high") is None         # 旧模型不加


def test_openai_payload_carries_effort_for_reasoner():
    from cortex_agent.providers.openai_compat import OpenAICompatProvider
    p = OpenAICompatProvider("sk-x", "deepseek-reasoner", "https://api.deepseek.com")
    p.reasoning_effort = "high"
    captured = {}
    p._post = lambda payload, timeout: captured.update(payload) or {
        "choices": [{"message": {"content": "ok", "tool_calls": []}}]}
    p.chat([{"role": "user", "content": "hi"}])
    assert captured.get("reasoning_effort") == "high"


# ── Phase 2：完成前自验证门禁 ─────────────────────────────────────────
def test_verify_gate_blocks_secret(tmp_path):
    from cortex_agent import verify
    _git_init(tmp_path)
    (tmp_path / "a.py").write_text("x=1\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path); subprocess.run(["git", "commit", "-qm", "i"], cwd=tmp_path)
    (tmp_path / "a.py").write_text('api_key = "sk-abcdefgh12345678"\n')
    r = verify.gate(tmp_path, run_tests=False)
    assert r["ok"] is False and r["feedback"].startswith("⚠") and "高危" in r["feedback"]


def test_verify_gate_clean_passes(tmp_path):
    from cortex_agent import verify
    _git_init(tmp_path)
    (tmp_path / "a.py").write_text("x=1\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path); subprocess.run(["git", "commit", "-qm", "i"], cwd=tmp_path)
    assert verify.gate(tmp_path, run_tests=False)["ok"] is True         # 无改动 → 放行


def test_verify_gate_non_git_passes(tmp_path):
    from cortex_agent import verify
    assert verify.gate(tmp_path, run_tests=False)["ok"] is True


def test_verify_gate_forces_repair_in_loop(tmp_path):
    """核心循环集成：写了带密钥的代码想收尾 → 门禁注回 ⚠ 反馈并逼多跑几轮。"""
    from cortex_agent import agent_loop
    _git_init(tmp_path)
    (tmp_path / "seed.py").write_text("x=1\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path); subprocess.run(["git", "commit", "-qm", "i"], cwd=tmp_path)

    class FP:
        def __init__(self): self.calls = 0
        def chat(self, messages, tools=None):
            self.calls += 1
            if self.calls == 1:
                return {"content": "", "tool_calls": [{"id": "1", "name": "write_file", "arguments": {
                    "path": str(tmp_path / "leak.py"), "content": 'api_key = "sk-abcdefgh12345678"\n'}}]}
            return {"content": "改完了", "tool_calls": []}

    ctx = ToolContext(workspace=str(tmp_path))
    ctx.perm.session_allow.add("write_file")
    fp = FP()
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "写一下"}]
    agent_loop.run_turn(fp, ctx, msgs, narrate=lambda s: None)
    injected = [m for m in msgs if m.get("role") == "user" and str(m.get("content", "")).startswith("⚠")]
    assert injected, "门禁应把 ⚠ 反馈注回对话"
    assert fp.calls >= 3, "门禁应逼模型在收尾后再跑至少一轮"


def test_verify_gate_skips_non_code_turn(tmp_path):
    """没动过源码的轮次不触发门禁（广告/运营轮不受影响）。"""
    from cortex_agent import agent_loop
    _git_init(tmp_path)

    class FP:
        def __init__(self): self.calls = 0
        def chat(self, messages, tools=None):
            self.calls += 1
            return {"content": "答完", "tool_calls": []}

    ctx = ToolContext(workspace=str(tmp_path))
    fp = FP()
    agent_loop.run_turn(fp, ctx, [{"role": "user", "content": "分析一下"}], narrate=lambda s: None)
    assert fp.calls == 1                                                 # 一轮就收尾，无门禁


# ── Phase 3：通用自我批判 ─────────────────────────────────────────────
def test_critique_degrades_without_provider():
    from cortex_agent import critique
    assert critique.critique("t", "a", None)["ok"] is False


def test_critique_with_provider():
    from cortex_agent import critique

    class FP:
        def complete(self, system, user, **k): return "**建议修正**：漏了边界。"
    r = critique.critique("任务", "回答", FP())
    assert r["ok"] and "建议修正" in r["markdown"]


def test_self_critique_tool():
    from cortex_agent.agent_tools import dispatch

    class FP:
        def complete(self, system, user, **k): return "未见明显问题。"
    out = dispatch("self_critique", {"draft": "我的最终答案"}, ToolContext(provider=FP()))
    assert "未见明显问题" in out
    assert "draft 为空" in dispatch("self_critique", {"draft": " "}, ToolContext(provider=FP()))


# ── Phase 4：多轮修复默认 ─────────────────────────────────────────────
def test_run_loop_default_two_rounds():
    import inspect
    from cortex_agent import code_agent
    assert inspect.signature(code_agent.run_loop).parameters["max_rounds"].default == 2


def test_verify_complete_manifest_before_review(tmp_path, monkeypatch):
    from cortex_agent import verify
    _git_init(tmp_path)
    for i in range(42):
        (tmp_path / f"a{i}.py").write_text("x=1\n")
    (tmp_path / "z.py").write_text('api_key = "sk-abcdefgh12345678"\n')
    subprocess.run(["git", "add", "z.py"], cwd=tmp_path, check=True)
    assert "高危" in verify.gate(tmp_path, run_tests=False)["feedback"]
    (tmp_path / "z.py").write_text("x=2\n")
    assert "高危" in verify.gate(tmp_path, run_tests=False)["feedback"]
    seen = []
    monkeypatch.setattr(verify.code_review, "_line_findings", lambda *a: seen.append(a) or [])
    (tmp_path / "zz[1].py").write_text("x=3\n")
    assert not verify.gate(tmp_path)["ok"] and not seen


def test_verify_rejects_bad_metadata_and_links(tmp_path):
    from cortex_agent import verify
    for name in ("commondir", "objects/info/alternates"):
        root = tmp_path / name.replace("/", "-")
        root.mkdir()
        _git_init(root)
        (root / ".git" / name).write_text(str(tmp_path))
        assert not verify.gate(root)["ok"]
    (tmp_path / ".git").write_text("gitdir: nowhere")
    assert not verify.gate(tmp_path)["ok"]
    root = tmp_path / "project"
    root.mkdir()
    _git_init(root)
    (root / "tests").symlink_to(tmp_path)
    assert not verify.gate(root)["ok"]


class _WriteThenClaim:
    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls == 1:
            return {"content": "", "tool_calls": [
                {"id": "w1", "name": "write_file", "arguments": {"path": "calc.py", "content": "x=1\n"}}]}
        return {"content": "虚假结论：全部通过", "tool_calls": []}

    def stream_chat(self, messages, tools=None):
        msg = self.chat(messages, tools)
        if msg["content"]:
            yield {"type": "text", "text": msg["content"]}
        yield {"type": "final", **msg}


def _verification_context(root):
    _git_init(root)
    (root / "tests").mkdir()
    (root / "tests/test_calc.py").write_text(
        "def test_a(): assert 1 + 1 == 2\ndef test_b(): assert 2 * 2 == 4\n")
    ctx = ToolContext(workspace=str(root), workspace_declared=str(root), execute=True,
                      session_id="f-session", task_id="f-task", turn_id="f-turn",
                      cancel_check=lambda: False)
    ctx.perm.session_allow.add("write_file")
    ctx.live_tools = [{"type": "function", "function": {"name": "run_tests"}}]
    return ctx


def _finish(ctx, stream, **kwargs):
    from cortex_agent import agent_loop, live_turn, stream_json
    messages = [{"role": "user", "content": "修改 calc.py"}]
    provider = _WriteThenClaim()
    options = dict(tools=ctx.live_tools, narrate=lambda _: None, **kwargs)
    if stream:
        live = live_turn.LiveTurn(ctx.session_id)
        tokens, events, resets = [], [], []

        def render(chunk):
            tokens.append(chunk)
            live.record("token", {"text": chunk})

        def reset(reason):
            resets.append(reason)
            live.record("answer_reset", {"reason": reason})

        result = agent_loop.run_turn_stream(provider, ctx, messages, render=render, emit=events.append,
                                            on_answer_reset=reset, **options)
        text = result["text"]
        assert "".join(tokens) == live.text == text
        assert events[-1]["message"]["content"] == [{"type": "text", "text": text}]
        assert "虚假结论" not in str(events)
        assert stream_json.result_event(ctx.session_id, text, result["usage"], 0, 1)["result"] == text
        assert "gate:verify" in resets
    else:
        text = agent_loop.run_turn(provider, ctx, messages, **options)
    assert messages[-1] == {"role": "assistant", "content": text}
    assert "虚假结论" not in str(messages) and "未验证" in text
    return text


def test_verify_nonstream_without_prompt(tmp_path):
    assert "remote_prompt_missing" in _finish(_verification_context(tmp_path), False)


def test_verify_live_limit_and_terminal_receipt(tmp_path, monkeypatch):
    from cortex_agent import agent_tools
    calls = []

    def execute(ctx, **kwargs):
        calls.append(kwargs)
        kwargs["budget"].consume("run_tests")
        return agent_tools.ToolResult(False, "虚假结论", data={
            "status": "exited", "returncode": 7, "budget_charged": True})

    monkeypatch.setattr(agent_tools, "_host_execute_verified_tests", execute)
    answer = _finish(_verification_context(tmp_path), True, max_steps=2)
    assert "退出码 7" in answer and "上限" in answer
    assert len(calls) == 1 and calls[0]["budget"].steps_used == 2


def test_verify_repair_dedup_and_revoke(tmp_path, monkeypatch):
    from cortex_agent import agent_loop, agent_tools, budget
    ctx = _verification_context(tmp_path)
    status = agent_loop.TurnStatus(10, budget.TurnBudget(10), wrote_code=True)
    calls = []

    def execute(ctx, **kwargs):
        calls.append(kwargs)
        return agent_tools.ToolResult(False, "异常", data={"status": "timeout"})

    monkeypatch.setattr(agent_tools, "_host_execute_verified_tests", execute)
    for value in (1, 1, 2):
        (tmp_path / "calc.py").write_text(f"x={value}\n")
        if calls and value == 1:
            subprocess.run(["git", "add", "calc.py"], cwd=tmp_path, check=True)
        agent_loop._verify_gate_feedback(ctx, status, lambda _: None)
        assert "超时" in status.verify_note
    assert len(calls) == 2
    ctx.allowed_tools = set()
    agent_loop._verify_gate_feedback(ctx, status, lambda _: None)
    assert "撤回" in status.verify_note and len(calls) == 2


def test_verify_cancel_drops_pending_draft(tmp_path, monkeypatch):
    import pytest
    from cortex_agent import agent_loop, agent_tools
    ctx = _verification_context(tmp_path)
    tokens, messages, resets = [], [{"role": "user", "content": "修改 calc.py"}], []

    def cancel(ctx, **kwargs):
        ctx.cancel_check = lambda: True
        return agent_tools.ToolResult(False, "取消", data={"status": "cancelled"})

    monkeypatch.setattr(agent_tools, "_host_execute_verified_tests", cancel)
    with pytest.raises(KeyboardInterrupt):
        agent_loop.run_turn_stream(_WriteThenClaim(), ctx, messages, tools=ctx.live_tools,
                                   narrate=lambda _: None, render=tokens.append,
                                   on_answer_reset=resets.append)
    assert not tokens and "虚假结论" not in str(messages) and resets == ["gate:verify"]


def test_verify_remote_dual_loop_seatbelt(tmp_path, monkeypatch):
    import sys
    import threading
    import pytest
    from cortex_agent import agent_tools, service
    if sys.platform != "darwin":
        pytest.skip("macOS Seatbelt 专项")
    original = agent_tools._host_execute_verified_tests
    receipts, prompts = [], []

    def execute(ctx, **kwargs):
        before = kwargs["budget"].steps_used
        result = original(ctx, **kwargs)
        receipts.append((result.data, kwargs["budget"].steps_used - before))
        return result

    def approve(event, payload):
        assert event == "permission_request"
        prompts.append(payload)
        assert service.resolve_permission(payload["request_id"], "approve")

    monkeypatch.setattr(agent_tools, "_host_execute_verified_tests", execute)
    for index, stream in enumerate((False, True), 1):
        root = tmp_path / str(index)
        root.mkdir()
        ctx = _verification_context(root)
        ctx.perm.prompt_fn = service.RemoteApproval(
            approve, ctx.session_id, client_gone=threading.Event(), timeout=20).prompt
        text = _finish(ctx, stream)
        assert len(receipts) == index and "退出码 0" in text, text
        data, charged = receipts[-1]
        assert data["spawned"] and charged == 1 and data["tests_verified"] is False
        assert data["node_report"]["executed"] == 2 and data["cleanup"]["verified"]
        assert data["requested"]["argv"][-1] == "tests/test_calc.py"
        assert data["binding"]["sandbox_backend"] == "seatbelt"
    assert len(prompts) == 2 and prompts[0]["request_id"] != prompts[1]["request_id"]


def test_verify_guards_manifest_and_background(tmp_path, monkeypatch):
    from cortex_agent import agent_loop, agent_tools, budget, tools_general, verify
    ctx = _verification_context(tmp_path)
    (tmp_path / "calc.py").write_text("x=1")
    calls = []
    monkeypatch.setattr(agent_tools, "_host_execute_verified_tests", lambda *a, **kw: calls.append(kw))
    ctx.progress_required = True
    status = agent_loop.TurnStatus(5, budget.TurnBudget(5), wrote_code=True)
    assert "已拦截" in agent_loop._verify_gate_feedback(ctx, status, lambda _: None)
    assert not calls and not status.budget.steps_used
    ctx.progress_required = False
    ctx.workspace_declared = str(tmp_path / "tests")
    assert "根不一致" in agent_loop._verify_gate_feedback(ctx, status, lambda _: None)
    assert not calls
    ctx.workspace_declared = str(tmp_path)
    pending = [["后台完成"], []]
    monkeypatch.setattr(tools_general, "finished_background", lambda ctx: pending.pop(0) if pending else [])
    original = verify._git

    def truncated(root, *args):
        if args[0] == "status":
            assert not pending
            return b"?? calc.py\0?? truncated"
        return original(root, *args)

    monkeypatch.setattr(verify, "_git", truncated)
    assert "清单" in _finish(ctx, False)
    assert not calls


def test_verify_swap_after_approval_seatbelt(tmp_path):
    import sys
    import threading
    import pytest
    from cortex_agent import agent_loop, budget, service
    if sys.platform != "darwin":
        pytest.skip("macOS Seatbelt 专项")
    root = tmp_path / "repo"
    root.mkdir()
    ctx = _verification_context(root)
    (root / "calc.py").write_text("x=1")
    prompts = []

    def replace(event, payload):
        prompts.append(event)
        root.rename(tmp_path / "original")
        root.mkdir()
        assert service.resolve_permission(payload["request_id"], "approve")

    ctx.perm.prompt_fn = service.RemoteApproval(
        replace, ctx.session_id, client_gone=threading.Event(), timeout=10).prompt
    status = agent_loop.TurnStatus(5, budget.TurnBudget(5), wrote_code=True)
    first = agent_loop._verify_gate_feedback(ctx, status, lambda _: None)
    assert "拒绝" in first and "root_changed" in first
    assert "根已替换" in agent_loop._verify_gate_feedback(ctx, status, lambda _: None)
    assert prompts == ["permission_request"] and status.budget.steps_used == 0


def test_verify_ignored_write_is_reviewed(tmp_path):
    ctx = _verification_context(tmp_path)
    (tmp_path / ".gitignore").write_text("calc.py\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=tmp_path, check=True)
    assert "remote_prompt_missing" in _finish(ctx, False)
    assert (tmp_path / "calc.py").read_text() == "x=1\n"
