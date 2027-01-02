"""Local action queue."""
from __future__ import annotations

import os

import pytest

from cortex_agent.actions import Action


def test_enqueue_list_status_clear(cortex_home):
    from cortex_agent import action_queue

    acts = [Action(kind="negative", search_term="bad term", asin="B0X")]
    added = action_queue.enqueue_actions(acts, source="run1", origin="test")
    assert len(added) == 1
    assert action_queue.list_items()[0]["summary"].startswith("否词")

    # duplicate pending action is skipped
    assert action_queue.enqueue_actions(acts, source="run1", origin="test") == []

    item_id = added[0]["id"]
    assert action_queue.set_status(item_id, "approved") is True
    assert action_queue.get(item_id)["status"] == "approved"
    assert action_queue.clear("approved") == 1
    assert action_queue.list_items() == []


def test_blocked_action_kept_with_reason(cortex_home):
    from cortex_agent import action_queue

    a = Action(kind="negative", search_term="brand term", blocked=True, block_reason="品牌词不否")
    added = action_queue.enqueue_actions([a], source="run2")
    out = action_queue.render(added)
    assert "BLOCKED" in out and "品牌词不否" in out


def test_to_action_and_mark_done(cortex_home):
    from cortex_agent import action_queue

    added = action_queue.enqueue_actions(
        [Action(kind="negative", search_term="waste term", asin="B0Y")],
        source="run3",
        origin="test",
    )
    item = added[0]
    action = action_queue.to_action(item)
    assert action.kind == "negative"
    assert action.search_term == "waste term"
    assert action.asin == "B0Y"

    assert action_queue.mark_done(item["id"], "executed ok") is True
    saved = action_queue.get(item["id"])
    assert saved["status"] == "done"
    assert saved["result"] == "executed ok"


def test_cli_execute_dry_run_keeps_item_approved(cortex_home, capsys):
    from cortex_agent import action_queue
    from cortex_agent.cli import build_parser

    added = action_queue.enqueue_actions(
        [Action(kind="negative", search_term="waste term", asin="B0Y")],
        source="run4",
        origin="test",
    )
    item_id = added[0]["id"]
    assert action_queue.set_status(item_id, "approved") is True

    parser = build_parser()
    args = parser.parse_args(["action", "execute", item_id])
    assert args.func(args) == 0

    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert item_id in out
    assert action_queue.get(item_id)["status"] == "approved"


def test_bulk_status_and_report(cortex_home):
    from cortex_agent import action_queue

    action_queue.enqueue_actions([
        Action(kind="negative", search_term="term one"),
        Action(kind="negative", search_term="term two"),
    ], source="run5", origin="test")

    assert action_queue.set_many_status("approved", from_status="pending", limit=10) == 2
    assert action_queue.summary()["approved"] == 2

    items = action_queue.list_items(status="approved")
    report = action_queue.render_report(items)
    assert "# Cortex 动作队列复核报告" in report
    assert "term one" in report or "term two" in report


def test_cli_bulk_approve_and_report(cortex_home, tmp_path, capsys):
    from cortex_agent import action_queue
    from cortex_agent.cli import build_parser

    action_queue.enqueue_actions([Action(kind="negative", search_term="term one")], source="run6", origin="test")
    parser = build_parser()
    args = parser.parse_args(["action", "approve", "--all"])
    assert args.func(args) == 0
    assert action_queue.summary()["approved"] == 1

    out_path = tmp_path / "queue.md"
    args = parser.parse_args(["action", "report", "--status", "approved", "--output", str(out_path)])
    assert args.func(args) == 0
    assert out_path.exists()
    assert "term one" in out_path.read_text(encoding="utf-8")
    assert "已导出报告" in capsys.readouterr().out


@pytest.fixture
def proposal(cortex_home, tmp_path):
    from cortex_agent import agent_tools

    csv = tmp_path / "details.csv"
    csv.write_text("decision_tag,search_term\nnegative_candidate,waste term\n", encoding="utf-8")
    return agent_tools.ToolContext(last_detail_csv=str(csv), asin="B0TEST",
                                   allowed_tools={"propose_actions"})


def _snapshot(home):
    return {p.relative_to(home): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
            for p in home.rglob("*")}


@pytest.mark.parametrize("seeded", [False, True])
def test_plan_proposal_previews_without_side_effects(cortex_home, proposal, seeded):
    from cortex_agent import action_queue, agent_tools, audit

    if seeded:
        action_queue.enqueue_actions([Action(kind="negative", search_term="old")])
        audit.record({"id": "existing"})
    proposal.plan_mode = True
    proposal.protected = ["protected term"]
    with open(proposal.last_detail_csv, "a", encoding="utf-8") as f:
        f.write("negative_candidate,protected term\n")
        f.write("negative_candidate,long term\n" * 1600)
    before = _snapshot(cortex_home)
    result = agent_tools.dispatch_result("propose_actions", {}, proposal)
    assert _snapshot(cortex_home) == before
    assert result.ok and "预览" in result.text and "waste term" in result.text
    assert "保护词" in result.text and "execute_actions" not in result.text
    assert not proposal.actions


@pytest.mark.parametrize("denied", ["readonly", "excluded"])
def test_proposal_respects_scope(cortex_home, proposal, denied):
    from cortex_agent import agent_tools

    if denied == "readonly":
        proposal.ops_readonly = True
    else:
        proposal.allowed_tools = set()
    before = _snapshot(cortex_home)
    result = agent_tools.dispatch_result("propose_actions", {}, proposal)
    assert not result.ok and not proposal.actions
    assert _snapshot(cortex_home) == before


@pytest.mark.parametrize("cancelled_at_start", [False, True])
def test_cancel_proposal_before_enqueue(cortex_home, proposal, monkeypatch, cancelled_at_start):
    from cortex_agent import actions, agent_tools

    cancelled = cancelled_at_start
    proposal.cancel_check = lambda: cancelled
    extract = actions.extract_actions

    def cancel_after_extract(*args, **kwargs):
        nonlocal cancelled
        candidates = extract(*args, **kwargs)
        cancelled = True
        return candidates

    monkeypatch.setattr(actions, "extract_actions", cancel_after_extract)
    before = _snapshot(cortex_home)
    result = agent_tools.dispatch_result("propose_actions", {}, proposal)
    assert _snapshot(cortex_home) == before
    assert "取消" in result.text and not proposal.actions


def test_authorized_proposal_only_enqueues_once(cortex_home, proposal):
    from cortex_agent import action_queue, agent_tools, audit

    audit.record({"id": "existing"})
    old_audit = audit.AUDIT_FILE.read_bytes()
    first = agent_tools.dispatch_result("propose_actions", {}, proposal)
    assert first.ok and "新入队 1 个" in first.text
    item, = action_queue.list_items()
    assert item["status"] == "pending" and item["origin"] == "chat"
    assert action_queue.to_action(item) == proposal.actions[0]
    queue = action_queue.QUEUE_FILE
    os.utime(queue, (1_700_000_000, 1_700_000_000))
    previous = queue.read_bytes(), queue.stat().st_mtime_ns
    again = agent_tools.dispatch_result("propose_actions", {}, proposal)
    assert again.ok and "新入队 0 个" in again.text
    assert (queue.read_bytes(), queue.stat().st_mtime_ns) == previous
    assert audit.AUDIT_FILE.read_bytes() == old_audit
