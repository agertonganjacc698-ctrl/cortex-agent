"""Card 07：amazon/rules_ads.py 的 TDD 回归测试（E01~E05 + 纯函数边界）。"""
from __future__ import annotations

from datetime import date

import pytest

from cortex_agent.amazon.rules_ads import (
    CategoryProfile,
    SearchTermRow,
    WindowStats,
    analyze_search_terms,
    classify_cvr_band,
    classify_term,
    classify_trend_non_overlapping,
    compute_dynamic_thresholds,
    normalize_text,
    tokenize,
)

ANCHOR = date(2026, 12, 20)


def row(term, match_type="broad", day=ANCHOR, campaign="C1", clicks=10, spend=10.0, orders=0, sales=0.0):
    return SearchTermRow(day, campaign, term, match_type, clicks, spend, orders, sales)


@pytest.fixture
def de_profile():
    return CategoryProfile(
        asin="B0DECOFFEE",
        product_price=200.0,
        target_acos=0.25,
        currency="EUR",
        brand_tokens={"brewmaster"},
        core_tokens={"kaffeemaschine", "espresso"},
        competitor_tokens={"delonghi"},
    )


@pytest.fixture
def report_rows():
    return [
        row("Kaffeemaschine für Büro", "broad", date(2026, 12, 1), clicks=10, spend=25.0, orders=1, sales=200.0),
        row("kaffeemaschine fur buro", "exact", ANCHOR, clicks=10, spend=22.0, orders=2, sales=400.0),
        row("espresso machine compact", "exact", date(2026, 12, 18), clicks=23, spend=30.0, orders=2, sales=400.0),
        row("plastic water bottle", "broad", date(2026, 12, 19), campaign="C2", clicks=6, spend=20.0),
        row("cheap tea kettle", "broad", date(2026, 12, 19), campaign="C2", clicks=18, spend=85.0),
        row("brewmaster pro", "exact", date(2026, 12, 15), clicks=20, spend=90.0),
        row("espresso maker home", "exact", date(2026, 12, 16), clicks=20, spend=28.0, orders=3, sales=600.0),
    ]


@pytest.fixture
def result(report_rows, de_profile):
    return analyze_search_terms(report_rows, de_profile)


def by_term(result):
    return {d["search_term"].lower(): d for d in result["decisions"]}


# ---- E01：broad + exact 同词聚合，绝不拆行 ---------------------------------

def test_e01_broad_and_exact_rows_merge_into_one_decision(result):
    assert result["total_terms"] == 6
    merged = by_term(result)["kaffeemaschine für büro"]
    assert merged["match_types_seen"] == ["broad", "exact"]
    assert merged["campaigns_seen"] == ["C1"]
    assert merged["stats_30d"]["clicks"] == 20
    assert merged["stats_30d"]["spend"] == 47.0
    assert merged["stats_30d"]["orders"] == 3
    assert merged["stats_30d"]["cvr"] == pytest.approx(0.15)
    assert merged["stats_30d"]["acos"] == pytest.approx(47 / 600, abs=1e-4)


def test_e01_match_type_never_becomes_an_aggregation_key(report_rows, de_profile):
    rows = [
        row("same term", "broad", campaign="C1", clicks=5, spend=5.0),
        row("Same Term", "exact", campaign="C2", clicks=7, spend=7.0),
        row("same term", "phrase", campaign="C3", clicks=3, spend=3.0),
    ]
    decisions = analyze_search_terms(rows, de_profile)["decisions"]
    assert len(decisions) == 1
    assert decisions[0]["match_types_seen"] == ["broad", "exact", "phrase"]
    assert decisions[0]["campaigns_seen"] == ["C1", "C2", "C3"]
    assert decisions[0]["stats_30d"]["clicks"] == 15


# ---- E02：CVR 落在旧版 (+15%, +20%) 盲区，精准命中 near_avg ------------------

def test_e02_cvr_in_the_old_15_to_20_pct_gap_is_near_avg(result):
    decision = by_term(result)["espresso machine compact"]
    cvr = decision["stats_30d"]["orders"] / decision["stats_30d"]["clicks"]
    baseline = result["baseline_cvr"]  # 30d 整体基准 CVR，由引擎汇总得出
    ratio = cvr / baseline
    assert 1.15 < ratio < 1.20  # 旧版在此区间没有任何分支，掉进兜底
    assert decision["cvr_band"] == "near_avg"


def test_e02_cvr_band_is_continuous_with_no_dead_zone():
    th = compute_dynamic_thresholds(100.0, 0.30, 0.08)
    for ratio, expected in ((0.79, "low_cvr"), (0.80, "low_cvr"), (1.0, "near_avg"),
                            (1.15, "near_avg"), (1.19, "near_avg"), (1.20, "high_cvr")):
        assert classify_cvr_band(0.08 * ratio, 0.08, th) == expected
    assert classify_cvr_band(0.0, 0.0, th) == "near_avg"


# ---- E03：高客单 $200，0 单花 $20，动态红线 $75，判 observe -----------------

def test_e03_dynamic_red_line_for_a_200_product_is_75():
    th = compute_dynamic_thresholds(200.0, 0.25, 0.08)
    assert th.high_spend_no_orders == 75.0
    assert th.min_spend_attention == 40.0


def test_e03_20_spend_with_zero_orders_is_observe_not_negated(result):
    assert result["thresholds"]["high_spend_no_orders"] == 75.0
    assert by_term(result)["plastic water bottle"]["decision_tag"] == "observe"


def test_e03_spend_above_the_red_line_flags_a_non_core_term(result):
    assert by_term(result)["cheap tea kettle"]["decision_tag"] == "negative_candidate"


# ---- E04：德语重音词正常归一化并合并 ---------------------------------------

def test_e04_german_accents_normalize_and_tokens_survive():
    assert normalize_text("Kaffeemaschine für Büro") == "kaffeemaschine fur buro"
    assert tokenize("Kaffeemaschine für Büro") == ["kaffeemaschine", "fur", "buro"]


def test_e04_accented_and_plain_spellings_share_one_key(result):
    keys = [d["search_term"].lower() for d in result["decisions"]]
    assert keys.count("kaffeemaschine für büro") == 1
    assert by_term(result)["kaffeemaschine für büro"]["stats_30d"]["clicks"] == 20


# ---- E05：品牌词高 CPC 烧钱，只降竞价，绝不否定 ----------------------------

def test_e05_brand_term_over_red_line_reduces_bid_never_negates(result):
    decision = by_term(result)["brewmaster pro"]
    assert decision["category"] == "brand_term"
    assert decision["decision_tag"] == "reduce_bid"
    assert "绝不否定" in decision["reason"]


# ---- 纯函数边界 ------------------------------------------------------------

def test_classify_term_covers_every_category(de_profile):
    profile = CategoryProfile(
        asin="B0TEST",
        product_price=50.0,
        brand_tokens={"brewmaster"},
        core_tokens={"espresso"},
        competitor_tokens={"delonghi"},
        protected_terms={"My Protected Phrase"},
    )
    assert classify_term("B0ABCDEFGH", profile) == "asin_term"
    assert classify_term("my protected phrase", profile) == "protected_term"
    assert classify_term("brewmaster", profile) == "brand_term"
    assert classify_term("brewmasterr", profile) == "brand_term"  # 相似度容错
    assert classify_term("delonghi machine", profile) == "competitor_term"
    assert classify_term("espresso maker", profile) == "core_term"
    assert classify_term("random gadget", profile) == "uncertain_term"


def test_trend_compares_recent_7d_against_prior_23d_without_overlap():
    th = compute_dynamic_thresholds(100.0, 0.30, 0.08)
    prior = WindowStats(clicks=10, spend=10.0, orders=1, sales=100.0)  # CVR 10%
    assert classify_trend_non_overlapping(WindowStats(clicks=10, orders=2), prior, th) == "improving"
    assert classify_trend_non_overlapping(WindowStats(clicks=10, orders=0), prior, th) == "declining"
    assert classify_trend_non_overlapping(WindowStats(clicks=10, orders=1), prior, th) == "stable"
    assert classify_trend_non_overlapping(WindowStats(clicks=3, orders=2), prior, th) == "insufficient_data"
    assert classify_trend_non_overlapping(WindowStats(clicks=10), WindowStats(clicks=5), th) == "insufficient_data"


def test_trend_integration_7d_and_prior_23d_windows_do_not_overlap(de_profile):
    rows = [
        row("trend term", day=date(2026, 12, 1), clicks=10, orders=1),  # 前 23d
        row("trend term", day=date(2026, 12, 13), clicks=6, orders=0),  # 恰好 7 天：归前 23d
        row("trend term", day=date(2026, 12, 14), clicks=2, orders=0),  # 6 天：归近 7d
        row("trend term", day=date(2026, 12, 20), clicks=10, orders=3),  # 近 7d
    ]
    decision = by_term(analyze_search_terms(rows, de_profile))["trend term"]
    assert decision["stats_7d"]["clicks"] == 12  # 只含 12-14 与 12-20
    assert decision["stats_30d"]["clicks"] == 28
    assert decision["trend_flag"] == "improving"


def test_rows_outside_the_30d_window_are_ignored(de_profile):
    rows = [
        row("anchor term", day=ANCHOR),
        row("edge old term", day=date(2026, 11, 20)),  # 恰好 30 天：排除
        row("kept old term", day=date(2026, 11, 21)),  # 29 天：保留
    ]
    assert set(by_term(analyze_search_terms(rows, de_profile))) == {"anchor term", "kept old term"}


def test_empty_report_returns_explicit_error(de_profile):
    assert analyze_search_terms([], de_profile) == {"error": "报表无有效数据行", "decisions": []}


def test_tokenize_applies_synonyms_and_keeps_cjk():
    assert tokenize("Mic für Büro", {"mic": "microphone"}) == ["microphone", "fur", "buro"]
    assert tokenize("咖啡机 28g") == ["咖啡机", "28g"]


def test_dynamic_thresholds_scale_with_price_and_floor_clicks():
    cheap = compute_dynamic_thresholds(15.0, 0.30, 0.08)
    premium = compute_dynamic_thresholds(200.0, 0.25, 0.08)
    assert cheap.high_spend_no_orders == pytest.approx(15 * 0.30 * 1.5)
    assert premium.high_spend_no_orders == 75.0
    assert premium.high_spend_no_orders > cheap.high_spend_no_orders
    assert compute_dynamic_thresholds(100.0, 0.30, 0.50).min_clicks_judgement == 8
