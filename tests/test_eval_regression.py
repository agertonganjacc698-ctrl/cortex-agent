"""广告 Agent eval 回归集 —— 守住建议质量不退化。

对固定样例跑全链路（vendored 规则引擎），断言关键决策计数稳定。任何改动若动了
否词/放量/降bid 的判定，这里会立刻变红。golden 由 2026-06 当前实现冻结。
"""
from __future__ import annotations

import re

from cortex_agent import rule_engine
from cortex_agent.evals.product import SAMPLE_DECISIONS


def test_vendored_engine_decisions_stable(tmp_path):
    out = rule_engine.run(str(rule_engine.SAMPLE_CSV), site="US", output_dir=str(tmp_path))
    s = out["summary"]
    for k, v in SAMPLE_DECISIONS.items():
        assert s.get(k) == v, f"决策回归：{k} 期望 {v}，实际 {s.get(k)}"


def test_report_has_required_sections(tmp_path):
    out = rule_engine.run(str(rule_engine.SAMPLE_CSV), site="US", output_dir=str(tmp_path))
    expected = {
        "否词候选": ["karaoke machine remote replacement"],
        "控成本候选": ["jbl karaoke machine with screen"],
        "放量候选": ["karaoke machine with lyrics display"],
    }
    # 只看各候选区的搜索词列，不能把摘要或其他区重复出现的同一词当成证据。
    actual = {section: [] for section in expected}
    section = column = None
    for line in out["report_md"].splitlines():
        heading = re.match(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$", line)
        if heading:
            section, column = heading[1], None
        elif section in actual and "|" in line:
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if "搜索词" in cells:
                column = cells.index("搜索词")
            elif column is not None and not re.fullmatch(r":?-+:?", cells[column]):
                actual[section].append(cells[column])
    assert actual == expected
