"""自然语言进/出计划模式 + todo_write 纪律守卫。"""
from __future__ import annotations

import csv
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cortex_agent import agent_tools, mcp_source, memory, permission_rules, rule_engine
from cortex_agent.cli import _plan_mode_intent
from cortex_agent.tools_general import t_todo_write


@pytest.mark.parametrize("line,expect", [
    ("进入计划模式", "enter"),
    ("打开计划模式", "enter"),
    ("开计划模式", "enter"),
    ("计划模式", "enter"),
    ("plan mode", "enter"),
    ("进入计划模式。", "enter"),       # 句末标点不影响
    ("  退出计划模式  ", "exit"),      # 首尾空白不影响
    ("关闭计划模式", "exit"),
    ("退出计划", "exit"),
    # 长句/嵌入短语不能误吞成命令
    ("帮我分析进入计划模式怎么实现", None),
    ("我想进入计划模式看看效果", None),
    ("读取计划模式相关代码", None),
    ("你好", None),
    ("", None),
])
def test_plan_mode_intent(line, expect):
    assert _plan_mode_intent(line) == expect


class _Ctx:
    todos: list = []


def test_todo_write_warns_multiple_in_progress():
    out = t_todo_write({"todos": [
        {"content": "a", "status": "in_progress"},
        {"content": "b", "status": "in_progress"},
    ]}, _Ctx())
    assert "2 个 in_progress" in out


def test_todo_write_nudges_no_in_progress():
    out = t_todo_write({"todos": [
        {"content": "a", "status": "completed"},
        {"content": "b", "status": "pending"},
    ]}, _Ctx())
    assert "下一步" in out


def test_todo_write_clean_single_in_progress():
    out = t_todo_write({"todos": [
        {"content": "a", "status": "in_progress"},
        {"content": "b", "status": "pending"},
    ]}, _Ctx())
    assert out == "已更新计划：0/2 完成。"


@pytest.fixture
def patrol_csv(tmp_path):
    source = tmp_path / "sample.csv"
    header, *rows = rule_engine.SAMPLE_CSV.read_text(encoding="utf-8").splitlines()
    source.write_text("\n".join([header, *rows, *rows]) + "\n", encoding="utf-8")
    return {"source": str(source), "asin": "B0PUBLIC01", "site": "US"}


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("mode", ["plan", "readonly", "excluded", "missing"])
def test_csv_patrol_refuses_before_writes(cortex_home, tmp_path, monkeypatch, patrol_csv, old, mode):
    ctx = agent_tools.ToolContext(plan_mode=mode == "plan", ops_readonly=mode == "readonly",
                                  allowed_tools=set() if mode == "excluded" else {"run_patrol"})
    if mode == "missing":
        ctx = SimpleNamespace(plan_mode=False, ops_readonly=False)
    ctx.asin, ctx.last_report, ctx.last_detail_csv = "old", "旧报告", "old.csv"
    if old:
        out = tmp_path / "cortex_patrol_out"
        out.mkdir()
        (out / "cortex-patrol-B0PUBLIC01.md").write_bytes(b"previous")

    def snapshot():
        return {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = snapshot()
    engine = Mock(wraps=rule_engine.run)
    monkeypatch.setattr(rule_engine, "run", engine)
    monkeypatch.setattr(memory, "record_run", Mock())
    monkeypatch.setattr(permission_rules, "decide", Mock(return_value=None))
    monkeypatch.setattr(agent_tools.hooks, "enabled", Mock(return_value=False))
    result = agent_tools.dispatch_result("run_patrol", patrol_csv, ctx)
    direct = agent_tools._t_run_patrol(patrol_csv, ctx)
    assert snapshot() == before
    assert not result.ok
    for text in (result.text, direct):
        assert "run_patrol" in text and "旧报告" not in text and "巡检完成" not in text
    assert (ctx.asin, ctx.last_report, ctx.last_detail_csv) == ("old", "旧报告", "old.csv")
    engine.assert_not_called()
    memory.record_run.assert_not_called()
    permission_rules.decide.assert_not_called()
    agent_tools.hooks.enabled.assert_not_called()


@pytest.mark.parametrize("allowed", [None, {"run_patrol"}])
def test_csv_patrol_authorized_reports(cortex_home, tmp_path, monkeypatch, patrol_csv, allowed):
    monkeypatch.setattr(memory, "record_run", Mock())
    ctx = agent_tools.ToolContext(allowed_tools=allowed)
    result = agent_tools.dispatch_result("run_patrol", patrol_csv, ctx)
    assert result.ok and "巡检完成 ASIN=B0PUBLIC01" in result.text
    out = tmp_path / "cortex_patrol_out"
    merged = out / "cortex-patrol-B0PUBLIC01.md"
    raw, = set(out.glob("*.md")) - {merged}
    assert merged.read_text(encoding="utf-8") == ctx.last_report
    assert raw.read_text(encoding="utf-8").strip() in ctx.last_report
    assert "B0PUBLIC01" in ctx.last_report and "AI 复核" in ctx.last_report
    assert "examplebrand karaoke machine" in Path(ctx.last_detail_csv).read_text(encoding="utf-8")
    memory.record_run.assert_called_once()


@pytest.mark.parametrize("mode", ["plan", "readonly", "excluded", "missing_asin"])
def test_mcp_patrol_stops_before_fetch(cortex_home, monkeypatch, mode):
    ctx = agent_tools.ToolContext(plan_mode=mode == "plan", ops_readonly=mode == "readonly",
                                  allowed_tools=set() if mode == "excluded" else {"run_patrol"},
                                  asin="old", last_report="旧报告", last_detail_csv="old.csv")
    args = {"from_mcp": "fixture", "site": "US"}
    if mode != "missing_asin":
        args["asin"] = "B0PUBLIC01"
    monkeypatch.setattr(mcp_source.config, "load_mcp", Mock(return_value={}))
    monkeypatch.setattr(mcp_source, "MCPClient", Mock())
    monkeypatch.setattr(mcp_source, "tempfile", SimpleNamespace(mkdtemp=Mock()))
    monkeypatch.setattr(mcp_source, "rows_to_csv", Mock())
    result = agent_tools.dispatch_result("run_patrol", args, ctx)
    direct = agent_tools._t_run_patrol(args, ctx)
    if mode == "missing_asin":
        assert "需要 asin" in result.text and "需要 asin" in direct
    else:
        assert not result.ok and "run_patrol" in result.text and "run_patrol" in direct
    assert (ctx.asin, ctx.last_report, ctx.last_detail_csv) == ("old", "旧报告", "old.csv")
    mcp_source.config.load_mcp.assert_not_called()
    mcp_source.MCPClient.assert_not_called()
    mcp_source.tempfile.mkdtemp.assert_not_called()
    mcp_source.rows_to_csv.assert_not_called()


def test_mcp_patrol_authorized_mapping_and_reports(cortex_home, tmp_path, monkeypatch, patrol_csv):
    with Path(patrol_csv["source"]).open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    fields = {key: key.lower().replace(" ", "_") for key in rows[0]}
    payload = [{fields[key]: value for key, value in row.items()} for row in rows]
    spec = {"dataSource": {"tool": "terms", "args": {"asin": "{asin}", "site": "{site}"},
                           "rows_path": "data.rows", "field_map": fields}}
    monkeypatch.setattr(mcp_source.config, "load_mcp", lambda: {"mcpServers": {"fixture": spec}})
    client = Mock()
    client.call_tool.return_value = {"structuredContent": {"data": {"rows": payload}}}
    monkeypatch.setattr(mcp_source, "MCPClient", Mock(return_value=client))
    monkeypatch.setattr(mcp_source.tempfile, "tempdir", str(tmp_path))
    args = {"from_mcp": "fixture", "asin": "B0PUBLIC01", "site": "US"}
    ctx = agent_tools.ToolContext()
    result = agent_tools.dispatch_result("run_patrol", args, ctx)
    assert result.ok and "巡检完成 ASIN=B0PUBLIC01" in result.text
    mcp_source.MCPClient.assert_called_once_with(spec)
    client.initialize.assert_called_once_with()
    client.call_tool.assert_called_once_with("terms", {"asin": "B0PUBLIC01", "site": "US"})
    mapped, = tmp_path.glob("cortex_mcp_*/fixture_B0PUBLIC01.csv")
    with mapped.open(encoding="utf-8-sig", newline="") as saved:
        assert list(csv.DictReader(saved)) == rows
    out = mapped.parent / "cortex_patrol_out"
    assert (out / "cortex-patrol-B0PUBLIC01.md").read_text(encoding="utf-8") == ctx.last_report
    assert "B0PUBLIC01" in ctx.last_report and "AI 复核" in ctx.last_report
    assert "examplebrand karaoke machine" in Path(ctx.last_detail_csv).read_text(encoding="utf-8")
