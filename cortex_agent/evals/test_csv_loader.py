"""Card 12：adapters/csv_loader.py、main.py 闭环与 Skill 卡的 TDD 回归测试（含 E18）。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from cortex_agent.adapters.csv_loader import load_search_term_csv
from cortex_agent.main import build_arg_parser, main, run_pipeline

TODAY = date(2026, 12, 23)
SKILL_CARD = Path(__file__).resolve().parents[1] / "config" / "skills" / "negative_keyword_guard.md"
CN_HEADER = "日期,广告活动名称,广告组名称,客户搜索词,匹配类型,点击量,花费,7天总订单数(#),7天总销售额\n"
EN_HEADER = "Start Date,Campaign Name,Customer Search Term,Match Type,Clicks,Spend,7 Day Total Orders (#),7 Day Total Sales\n"


def write_csv(tmp_path, text, *, name="report.csv", encoding="utf-8-sig"):
    path = tmp_path / name
    path.write_bytes(text.encode(encoding))
    return path


def report(*rows, header=CN_HEADER):
    return header + "".join(rows)


def cn_row(day="2026-12-20", term="neck fan", clicks=10, spend=5.0, orders=0, sales=0.0,
           campaign="C1", ad_group="G1", match="broad"):
    return f"{day},{campaign},{ad_group},{term},{match},{clicks},{spend},{orders},{sales}\n"


def en_row(day="2026-12-20", term="neck fan", clicks=10, spend=5.0, orders=0, sales=0.0):
    return f"{day},Campaign A,{term},broad,{clicks},{spend},{orders},{sales}\n"


def write_profile(tmp_path, **overrides):
    data = {"asin": "B09X7K2M1P", "site": "US", "currency": "USD", "product_price": 29.99,
            "target_acos": 0.30, "brand_tokens": ["mybrand"], "core_tokens": [],
            "protected_terms": ["tea kettle"], "synonyms": {}}
    data.update(overrides)
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


SMOKE_CSV = report(
    cn_row(term="cheap tea kettle", clicks=30, spend=40.0),
    cn_row(term="random gadget", clicks=30, spend=40.0),
    cn_row(term="mybrand pro", clicks=30, spend=90.0),
)


class FakeLLM:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def chat(self, messages, tools=None, tier="fast"):
        self.calls.append({"messages": messages, "tools": tools, "tier": tier})
        reply = SimpleNamespace(content=self.replies.pop(0), tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=reply)])


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


# ---- E18：过期报表拦截实时调价 ---------------------------------------------

def test_e18_ten_day_old_report_is_stale_and_blocks_realtime_bid_adjust(tmp_path):
    path = write_csv(tmp_path, report(cn_row(day="2026-12-13", clicks=12, spend=8.0)))
    result = load_search_term_csv(path, today=TODAY)

    assert result["ok"] is True
    assert result["stale"] is True
    assert result["allow_realtime_bid_adjust"] is False
    alert = next(a for a in result["alerts"] if a["code"] == "stale_report")
    assert alert["days_old"] == 10 and alert["latest_date"] == "2026-12-13"
    assert "拒绝实时调价" in result["reminder"]
    assert alert["fix_hint"]


@pytest.mark.parametrize("day,stale", [("2026-12-16", False), ("2026-12-15", True)])
def test_freshness_boundary_is_strictly_greater_than_seven_days(tmp_path, day, stale):
    path = write_csv(tmp_path, report(cn_row(day=day, clicks=12, spend=8.0)))
    result = load_search_term_csv(path, today=TODAY)
    assert result["stale"] is stale
    assert result["allow_realtime_bid_adjust"] is (not stale)


# ---- 表头别名 / BOM / 数值 / 日期 -------------------------------------------

def test_chinese_and_english_header_aliases_are_mapped(tmp_path):
    cn = load_search_term_csv(write_csv(tmp_path, report(cn_row(term="咖啡机"))), today=TODAY)
    en = load_search_term_csv(write_csv(tmp_path, report(en_row(term="coffee machine"), header=EN_HEADER),
                                         name="en.csv"), today=TODAY)
    assert cn["mapped_columns"]["search_term"] == "客户搜索词"
    assert cn["rows"][0]["search_term"] == "咖啡机" and cn["rows"][0]["campaign_id"] == "C1"
    assert en["mapped_columns"]["date"] == "Start Date" and en["mapped_columns"]["orders"] == "7 Day Total Orders (#)"
    assert en["rows"][0]["report_date"] == "2026-12-20" and en["rows"][0]["clicks"] == 10


def test_bom_and_whitespace_in_headers_are_cleaned(tmp_path):
    raw = "\ufeff 日期 , 客户搜索词 , 点击量 , 花费 \n2026-12-20,neck fan,3,1.50\n"
    path = tmp_path / "bom.csv"
    path.write_bytes(raw.encode("utf-8"))  # 显式 BOM + 表头空白
    result = load_search_term_csv(path, today=TODAY)
    assert result["ok"] is True and result["mapped_columns"]["date"] == " 日期 "
    assert result["rows"][0]["search_term"] == "neck fan"


def test_numeric_cells_strip_commas_currency_and_percent_and_treat_dashes_as_zero(tmp_path):
    header = "日期,客户搜索词,展示量,点击量,花费,7天总订单数(#),7天总销售额,点击率 (CTR)\n"
    path = write_csv(tmp_path, header + '2026-12-20,neck fan,"1,000","$1,234","€12.50",--,,2.5%\n')
    row = load_search_term_csv(path, today=TODAY)["rows"][0]
    assert row["impressions"] == 1000 and row["clicks"] == 1234
    assert row["spend"] == 12.5
    assert row["orders"] == 0 and row["sales"] == 0.0 and row["ctr"] == 2.5


def test_common_date_formats_are_parsed_and_bad_dates_are_skipped(tmp_path):
    rows = (cn_row(day="2026/12/20", term="a") + cn_row(day="12/20/2026", term="b")
            + cn_row(day="not-a-date", term="c"))
    result = load_search_term_csv(write_csv(tmp_path, report(rows)), today=TODAY)
    assert [r["report_date"] for r in result["rows"]] == ["2026-12-20", "2026-12-20"] and result["row_count"] == 2
    assert any("日期无法解析" in w for w in result["warnings"])


def test_missing_core_fields_return_structured_error(tmp_path):
    path = write_csv(tmp_path, "日期,客户搜索词,点击量\n2026-12-20,neck fan,3\n")
    result = load_search_term_csv(path, today=TODAY)
    assert result["ok"] is False
    assert "spend" in result["error"]
    assert result["fix_hint"] and "rows" not in result


def test_gb18030_report_falls_back_from_utf8(tmp_path):
    text = report(*(cn_row(term="便携式颈挂风扇", clicks=12, spend=8.0) for _ in range(4)))
    path = write_csv(tmp_path, text, encoding="gb18030")
    result = load_search_term_csv(path, today=TODAY)
    assert result["ok"] is True and result["encoding"] != "utf-8-sig"
    assert result["rows"][0]["search_term"] == "便携式颈挂风扇"


# ---- 断流预警 / 48h 归因提醒 ------------------------------------------------

def zero_day(day):
    return cn_row(day=day, term=f"term {day}", clicks=0, spend=0.0, orders=0)


def active_day(day):
    return cn_row(day=day, term=f"term {day}", clicks=5, spend=1.0, orders=1)


def test_two_or_more_consecutive_zero_days_raise_a_gap_alert(tmp_path):
    path = write_csv(tmp_path, report(zero_day("2026-12-18"), zero_day("2026-12-19"),
                                      zero_day("2026-12-20"), active_day("2026-12-21")))
    result = load_search_term_csv(path, today=TODAY)
    gap = next(a for a in result["alerts"] if a["code"] == "zero_traffic_gap")
    assert gap["days"] == 3 and gap["dates"] == ["2026-12-18", "2026-12-19", "2026-12-20"]


def test_single_or_non_consecutive_zero_days_do_not_alert(tmp_path):
    single = write_csv(tmp_path, report(zero_day("2026-12-19"), active_day("2026-12-20")), name="single.csv")
    split = write_csv(tmp_path, report(zero_day("2026-12-18"), active_day("2026-12-19"),
                                       zero_day("2026-12-20")), name="split.csv")

    for path in (single, split):
        codes = [a["code"] for a in load_search_term_csv(path, today=TODAY)["alerts"]]
        assert "zero_traffic_gap" not in codes


def test_exactly_two_consecutive_zero_days_alert_but_a_missing_middle_day_does_not(tmp_path):
    two = write_csv(tmp_path, report(zero_day("2026-12-18"), zero_day("2026-12-19"), active_day("2026-12-20")), name="two.csv")
    hole = write_csv(tmp_path, report(zero_day("2026-12-18"), zero_day("2026-12-20")), name="hole.csv")
    gap = next(a for a in load_search_term_csv(two, today=TODAY)["alerts"] if a["code"] == "zero_traffic_gap")
    assert gap["days"] == 2
    assert "zero_traffic_gap" not in [a["code"] for a in load_search_term_csv(hole, today=TODAY)["alerts"]]


def test_48h_attribution_reminder_is_always_attached(tmp_path):
    fresh = load_search_term_csv(write_csv(tmp_path, report(cn_row())), today=TODAY)
    stale = load_search_term_csv(write_csv(tmp_path, report(cn_row(day="2026-12-01")), name="old.csv"), today=TODAY)

    for result in (fresh, stale):
        assert result["attribution_delay_hours"] == 48 and "48" in result["reminder"] and "否词" in result["reminder"]


def test_future_dated_report_is_flagged_not_silently_fresh(tmp_path):
    result = load_search_term_csv(write_csv(tmp_path, report(cn_row(day="2026-12-30"))), today=TODAY)

    assert next(a for a in result["alerts"] if a["code"] == "future_date")["days_old"] == -7


# ---- main.py 全链路 smoke ---------------------------------------------------

def test_main_pipeline_writes_passed_and_blocked_proposals(tmp_path):
    llm = FakeLLM("复核完成：规则结果与报表一致。")
    result = run_pipeline(write_csv(tmp_path, SMOKE_CSV), profile_path=write_profile(tmp_path),
                          output_path=tmp_path / "proposals.jsonl", db_path=tmp_path / "cortex.db",
                          llm=llm, today=TODAY)

    assert result["ok"] is True and result["review"] == "复核完成：规则结果与报表一致。"
    records = read_jsonl(tmp_path / "proposals.jsonl")
    assert len(records) == 3 and all(r["dry_run"] is True for r in records)
    by_target = {r["target"]: r for r in records}
    assert by_target["cheap tea kettle"]["blocked"] is True
    assert "protected_term" in by_target["cheap tea kettle"]["policy_error"]
    assert by_target["random gadget"]["blocked"] is False
    assert by_target["mybrand pro"]["action_type"] == "adjust_bid"
    assert by_target["mybrand pro"]["blocked"] is False

    first_user = llm.calls[0]["messages"][1]["content"]
    assert first_user.count("<external_data>") == 1
    assert "cheap tea kettle" in first_user


@pytest.mark.parametrize("override", [{"product_price": True}, {"brand_tokens": "mybrand"}, {"core_tokens": ["ok", 3]}])
def test_profile_rejects_bool_price_and_non_string_tokens(tmp_path, override):
    result = run_pipeline(write_csv(tmp_path, report(cn_row())), profile_path=write_profile(tmp_path, **override),
                          db_path=tmp_path / "c.db", offline=True, today=TODAY)

    assert result["ok"] is False and result["fix_hint"]


def test_stale_report_blocks_every_proposal_including_bid_adjust(tmp_path):
    llm = FakeLLM("复核完成。")
    result = run_pipeline(write_csv(tmp_path, SMOKE_CSV), profile_path=write_profile(tmp_path),
                          output_path=tmp_path / "proposals.jsonl", db_path=tmp_path / "cortex.db",
                          llm=llm, today=date(2026, 12, 30))

    assert result["freshness"]["stale"] is True
    records = read_jsonl(tmp_path / "proposals.jsonl")
    assert records and all(r["blocked"] is True and r["block_reason"] == "stale_data" for r in records)
    assert next(r for r in records if r["action_type"] == "adjust_bid")["blocked"] is True


# ---- CLI 参数与错误码 -------------------------------------------------------

def test_cli_defaults_to_dry_run_and_live_is_explicit():
    parser = build_arg_parser()
    assert parser.parse_args(["--csv", "x.csv"]).dry_run is True
    assert parser.parse_args(["--csv", "x.csv", "--live"]).dry_run is False


def test_cli_returns_nonzero_with_structured_error_not_traceback(tmp_path, capsys, monkeypatch):
    assert main(["--csv", str(tmp_path / "missing.csv"), "--offline"]) == 2
    err = capsys.readouterr().err
    assert "fix_hint" in err and "Traceback" not in err

    bad_profile = tmp_path / "bad.json"
    bad_profile.write_text("{}", encoding="utf-8")
    csv_path = write_csv(tmp_path, report(cn_row()))
    assert main(["--csv", str(csv_path), "--profile", str(bad_profile), "--offline"]) == 2

    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    assert main(["--csv", str(csv_path), "--profile", str(write_profile(tmp_path)), "--offline",
                 "--output", str(blocker / "out.jsonl"), "--db", str(tmp_path / "c.db")]) == 2
    monkeypatch.setattr("cortex_agent.main.run_pipeline", lambda *a, **k: 1 / 0)
    assert main(["--csv", str(csv_path)]) == 2
    assert "Traceback" not in capsys.readouterr().err


def test_cli_offline_run_succeeds_and_writes_jsonl(tmp_path, capsys):
    out = tmp_path / "out" / "proposals.jsonl"
    code = main(["--csv", str(write_csv(tmp_path, SMOKE_CSV)), "--profile", str(write_profile(tmp_path)),
                 "--offline", "--output", str(out), "--db", str(tmp_path / "c.db"), "--today", "2026-12-23"])

    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] is True and summary["proposals_written"] == 3
    assert len(read_jsonl(out)) == 3


def test_default_profile_and_output_resolve_from_any_cwd(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # 不污染真实 tmp/：默认 --output/--db 都落在临时 cwd 下
    assert main(["--csv", str(write_csv(tmp_path, SMOKE_CSV)), "--offline", "--today", "2026-12-23"]) == 0

    summary = json.loads(capsys.readouterr().out)
    assert summary["profile"] == "B09X7K2M1P" and (tmp_path / "tmp" / "proposals.jsonl").exists()


# ---- Skill 卡 --------------------------------------------------------------

def test_negative_keyword_skill_card_matches_the_template():
    directory = SKILL_CARD.parent
    assert not directory.is_symlink(), "请恢复仓内 config/skills 目录"
    cards = sorted(directory.glob("*.md"))
    assert SKILL_CARD in cards, f"请恢复内置卡 {SKILL_CARD.name}"
    for card in cards:
        assert not card.is_symlink() and card.is_file(), f"{card.name} 请使用仓内普通文件"
        lines = card.read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 30, f"{card.name} 请精简到 30 行以内"
        assert lines and lines[0] == "---" and "---" in lines[1:], f"{card.name} 请用两行 --- 包围卡头"
        end = lines.index("---", 1)
        for key in ("id:", "title:", "triggers:", "required_tools:"):
            assert any(line.startswith(key) for line in lines[1:end]), f"{card.name} 请在卡头补齐 {key}"
        for section in ("## Workflow", "## Hard Stops", "## Output"):
            assert section in lines[end + 1:], f"{card.name} 请在正文补齐 {section}"
