"""vendored CSV 规则引擎回归：跑样例 CSV 出报告（兜底路径不退化）。"""
from __future__ import annotations

import json
from pathlib import Path

from cortex_agent import rule_engine


def test_vendored_engine_on_sample(tmp_path):
    out = rule_engine.run(str(rule_engine.SAMPLE_CSV), site="US", output_dir=str(tmp_path))
    report = Path(out["files"]["report_md"])
    summary = Path(out["files"]["summary_json"])
    for artifact in (report, summary):
        assert artifact.is_file() and artifact.resolve().parent == tmp_path.resolve()
    assert out["report_md"].strip() and report.read_text(encoding="utf-8") == out["report_md"]
    assert out["summary"] and json.loads(summary.read_text(encoding="utf-8")) == out["summary"]
    assert report.samefile(out["summary"]["report_md"])
