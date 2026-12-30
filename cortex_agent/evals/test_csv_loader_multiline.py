"""CSV 适配层回归：引号字段内嵌换行不得被拆坏（DictReader 走 io.StringIO）。
"""
from __future__ import annotations

from datetime import date

from cortex_agent.adapters.csv_loader import load_search_term_csv

TODAY = date(2026, 12, 23)
HEADER = "日期,客户搜索词,点击量,花费\n"


def write_csv(tmp_path, text, *, name="report.csv"):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8-sig"))
    return path


def test_quoted_newline_in_search_term_stays_one_row(tmp_path):
    path = write_csv(tmp_path, HEADER + '2026-12-01,"multi\nline term",3,1.5\n')
    result = load_search_term_csv(path, today=TODAY)

    assert result["ok"] is True
    assert result["row_count"] == 1
    row = result["rows"][0]
    assert row["search_term"] == "multi line term"
    assert row["clicks"] == 3
    assert row["spend"] == 1.5


def test_quoted_crlf_in_search_term_stays_one_row(tmp_path):
    path = write_csv(tmp_path, HEADER + '2026-12-01,"multi\r\nline term",3,1.5\n')
    result = load_search_term_csv(path, today=TODAY)

    assert result["row_count"] == 1
    assert result["rows"][0]["search_term"] == "multi line term"
    assert result["rows"][0]["clicks"] == 3


def test_rows_after_a_multiline_field_are_still_parsed(tmp_path):
    path = write_csv(tmp_path, HEADER + '2026-12-01,"multi\nline term",3,1.5\n'
                                             "2026-12-02,next term,7,2.5\n")
    result = load_search_term_csv(path, today=TODAY)

    assert result["ok"] is True
    assert result["row_count"] == 2
    assert [r["search_term"] for r in result["rows"]] == ["multi line term", "next term"]
    assert [r["clicks"] for r in result["rows"]] == [3, 7]
    assert [r["report_date"] for r in result["rows"]] == ["2026-12-01", "2026-12-02"]
