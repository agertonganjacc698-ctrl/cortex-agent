"""Regression: appending evidence must never truncate the ledger at the display cap.

`list_evidence` intentionally caps at 1000 rows for display; the append path
used to reuse it and rewrite ``evidence.jsonl`` from that capped view, so every
append past 1000 records permanently deleted the older ones.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

SEEDED = 1200


def _seed_row(index: int) -> dict:
    return {
        "id": f"ev-seed-{index:04d}",
        "card_id": f"user.evidence.seed.{index}",
        "kind": "listing_issue",
        "marketplace": "US",
        "captured_at": f"2020-01-01T{index // 3600:02d}:{index // 60 % 60:02d}:{index % 60:02d}+0000",
        "diagnostic": {"ready_for_diagnosis": True},
        "authorization": "user_confirmed",
    }


def _seed_ledger() -> Path:
    from cortex_agent import knowledge_evidence

    path = knowledge_evidence._ledger_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Real ledgers are newest-first, so the oldest record sits at the very end.
    rows = [_seed_row(index) for index in range(SEEDED)]
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in reversed(rows)) + "\n",
        encoding="utf-8",
    )
    return path


def _read_jsonl(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    # Every line must stay valid JSON: no blank or half-written rows.
    return [json.loads(line) for line in text.splitlines()]


def test_append_record_keeps_records_beyond_display_cap(cortex_home):
    from cortex_agent import knowledge_evidence

    path = _seed_ledger()
    knowledge_evidence._append_record({"id": "ev-new", "captured_at": "2026-12-23T00:00:00+0000"})

    rows = _read_jsonl(path)
    ids = {row["id"] for row in rows}
    assert len(rows) == SEEDED + 1
    assert len(ids) == SEEDED + 1
    assert "ev-seed-0000" in ids  # the oldest record must survive the append
    assert rows[0]["id"] == "ev-new"  # newest-first order kept for the display reader
    # Display still caps at 1000; the on-disk ledger is not capped.
    assert len(knowledge_evidence.list_evidence(limit=1000)["evidence"]) == 1000


def test_apply_appends_without_truncating_ledger(cortex_home):
    from cortex_agent import knowledge_evidence

    path = _seed_ledger()
    prepared = knowledge_evidence.prepare({
        "authorized": True,
        "rights_confirmed": True,
        "kind": "listing_issue",
        "marketplace": "US",
        "exact_message": "item_package_dimensions is required but not supplied",
        "asin": "B0ABCDEF12",
        "sku": "PRIVATE-SKU-1",
        "product_type": "HOME",
        "error_code": "90220",
        "content": "Amazon asks for item_package_dimensions.",
    })
    applied = knowledge_evidence.apply(prepared, confirm=True, rebuild_indexes=False)
    assert applied["ok"] is True

    rows = _read_jsonl(path)
    ids = {row["id"] for row in rows}
    assert len(rows) == SEEDED + 1
    assert "ev-seed-0000" in ids
    assert prepared["evidence"]["id"] in ids


def test_corrupt_ledger_line_aborts_append_without_dropping_data(cortex_home):
    """台账里有坏行时宁可拒绝追加，也不能重写成只剩合法行的版本。"""
    from cortex_agent import knowledge_evidence

    path = _seed_ledger()
    broken = path.read_text(encoding="utf-8") + "{ 半截\n"
    path.write_text(broken, encoding="utf-8")

    with pytest.raises(ValueError):
        knowledge_evidence._append_record(
            {"id": "ev-new", "captured_at": "2026-12-23T00:00:00+0000"})
    assert path.read_text(encoding="utf-8") == broken


def test_apply_refuses_corrupt_ledger_before_touching_knowledge(cortex_home):
    from cortex_agent import knowledge_evidence

    path = _seed_ledger()
    broken = path.read_text(encoding="utf-8") + "not json\n"
    path.write_text(broken, encoding="utf-8")
    prepared = knowledge_evidence.prepare({
        "authorized": True,
        "rights_confirmed": True,
        "kind": "listing_issue",
        "marketplace": "US",
        "exact_message": "item_package_dimensions is required but not supplied",
        "asin": "B0ABCDEF12",
        "sku": "PRIVATE-SKU-1",
        "product_type": "HOME",
        "error_code": "90220",
        "content": "Amazon asks for item_package_dimensions.",
    })
    res = knowledge_evidence.apply(prepared, confirm=True, rebuild_indexes=False)
    assert res["ok"] is False and res["error"] == "evidence_ledger_unreadable"
    assert path.read_text(encoding="utf-8") == broken
