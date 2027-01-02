from __future__ import annotations

import tempfile
from pathlib import Path

import pytest


def test_product_evals_pass(monkeypatch, tmp_path):
    from cortex_agent import evals

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    result = evals.run()
    assert not list(tmp_path.iterdir())
    assert result["ok"], evals.render(result)
    for name in (
        "rule_engine.asin",
        "rule_engine.negative_candidate_count",
        "rule_engine.scale_up_count",
        "rule_engine.reduce_bid_count",
    ):
        outcomes = [c["ok"] for c in result["checks"] if c["name"] == name]
        assert len(outcomes) == 1 and outcomes[0] is True, f"{name} 必须恰好通过一次，实际为 {outcomes}"
    assert any(c["name"] == "skill.recall" for c in result["checks"])
    assert any(c["name"] == "skill.no_false_inject" for c in result["checks"])
    assert any(c["name"] == "knowledge.registration_official_recall" for c in result["checks"])
    assert any(c["name"] == "knowledge.listing_error_citation" for c in result["checks"])


def test_eval_cli(capsys):
    from cortex_agent.cli import main

    assert main(["eval"]) == 0
    out = capsys.readouterr().out
    assert "cortex Eval" in out
    assert "result: PASS" in out


def test_partial_eval_report_is_cleaned(monkeypatch, tmp_path):
    from cortex_agent import evals, rule_engine

    def fail(*args, output_dir, **kwargs):
        path = Path(output_dir) / "partial.csv"
        path.write_text("partial", encoding="utf-8")
        raise rule_engine.RuleEngineError("partial report")

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(rule_engine, "run", fail)
    with pytest.raises(rule_engine.RuleEngineError, match="partial report"):
        evals.run()
    assert not list(tmp_path.iterdir())
