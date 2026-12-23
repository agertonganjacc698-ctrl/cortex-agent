"""Card 10：amazon/rules_listing.py 的 TDD 回归测试（E11、E12 + 词边界 / 否定 / 中文切句）。"""

from __future__ import annotations

import pytest

from cortex_agent.amazon.rules_listing import audit, render

GOOD_TITLE = "Wireless Phone Charger Mount for Car Dashboard"
GOOD_BULLETS = "Fast charging. Stable car mount. Works with most phones."
GOOD_APLUS = "A+ brand story and comparison chart."
GOOD_TERMS = ["car mount", "wireless charger"]


def good_listing(**overrides):
    args = {
        "title": GOOD_TITLE,
        "bullets": GOOD_BULLETS,
        "aplus": GOOD_APLUS,
        "search_terms": list(GOOD_TERMS),
    }
    args.update(overrides)
    return audit(**args)


def review_risks(result):
    return [risk for risk in result["risks"] if risk["area"] == "reviews"]


# ---- E11：词边界 + 否定窗口，绝不把 “not broken” 误报为 high ------------------


def test_e11_not_broken_works_great_is_never_high_risk():
    result = good_listing(reviews="The box arrived not broken, works great.")
    assert review_risks(result) == []
    assert result["risk_level"] != "high"


@pytest.mark.parametrize(
    "sentence",
    [
        "It is not broken, works great.",
        "It isn't broken, works great.",
        "It wasn't broken, works great.",
        "I have never broken it.",
        "It arrived without broken parts.",
        "It wasn't yet broken.",
        "It isn't yet broken.",
        "It is not yet broken.",
    ],
)
def test_e11_negation_within_three_words_suppresses_defect(sentence):
    result = good_listing(reviews=sentence)
    assert review_risks(result) == []


def test_e11_negation_beyond_three_word_window_still_reports():
    result = good_listing(reviews="No doubt at all it is broken.")
    assert review_risks(result)
    assert review_risks(result)[0]["level"] == "high"


def test_e11_window_and_comma_boundaries():
    assert review_risks(good_listing(reviews="It is not a b broken.")) == []
    assert review_risks(good_listing(reviews="It is not a b c broken."))
    assert review_risks(good_listing(reviews="It isn't a b broken.")) == []
    assert review_risks(good_listing(reviews="It isn’t a b c broken."))
    assert review_risks(good_listing(reviews="No instructions, broken handle."))
    assert review_risks(good_listing(reviews="not waterproof, broken screen"))


def test_e11_contraction_negations_suppress():
    for sentence in ("It doesn't have broken parts.", "It didn't come broken.", "It can't be broken.",
                     "It won't be broken.", "It hasn't been broken."):
        assert review_risks(good_listing(reviews=sentence)) == []


def test_e11_plain_defect_comment_is_reported():
    result = good_listing(reviews="The handle is broken after one week.")
    assert review_risks(result)
    assert review_risks(result)[0]["level"] == "high"


def test_e11_word_boundary_does_not_treat_unbroken_as_broken():
    result = good_listing(reviews="The item is unbroken and works.")
    assert review_risks(result) == []


def test_e11_contrast_clause_resets_negation_scope():
    # “not cheap” 是否定；but 之后的 broken 仍须报。
    result = good_listing(reviews="It is not cheap but broken.")
    assert review_risks(result)


# ---- 中文：按标点/空白切句，否定词过滤误报 ----------------------------------


@pytest.mark.parametrize(
    "review",
    [
        "没有破损，质量很好",
        "并不漏水，用得不错",
        "不会坏了，放心买",
        "不是质量差，是包装问题",
    ],
)
def test_chinese_negation_filters_false_positive(review):
    result = good_listing(reviews=review)
    assert review_risks(result) == []


def test_chinese_negative_review_is_reported():
    result = good_listing(reviews="用了三天就坏了，质量差。")
    assert review_risks(result)
    assert review_risks(result)[0]["level"] == "high"


def test_chinese_sentence_split_stops_negation_from_leaking():
    result = good_listing(reviews="没有破损。但是外壳坏了。")
    assert review_risks(result)
    assert "坏了" in review_risks(result)[0]["reason"]


def test_chinese_contrast_clause_resets_negation_scope():
    result = good_listing(reviews="没有破损但是外壳坏了")
    assert review_risks(result)


def test_chinese_negation_distance_window_and_double_negation():
    assert review_risks(good_listing(reviews="本来没有期待结果用了三天就坏了"))
    assert review_risks(good_listing(reviews="不是没有质量差"))
    assert review_risks(good_listing(reviews="没有破损")) == []


# ---- 词边界：car 绝不命中 scarf ---------------------------------------------


def test_word_boundary_car_does_not_match_scarf():
    result = audit(title="Warm scarf for winter", bullets="Soft wool.", search_terms=["car"])
    row = result["coverage"][0]
    assert row["matched"] == []
    assert row["coverage"] == 0.0


def test_word_boundary_car_matches_real_word():
    result = audit(title="Car phone mount", bullets="Fits dashboard.", search_terms=["car"])
    assert result["coverage"][0]["matched"] == ["car"]
    assert result["coverage"][0]["coverage"] == 1.0
    assert audit(title="car手机支架", bullets="Sturdy.", search_terms=["car"])["coverage"][0]["matched"] == ["car"]


def test_accented_words_are_not_broken_by_word_boundary():
    assert audit(title="Café corner", bullets="Nice.", search_terms=["café"])["coverage"][0]["matched"] == ["café"]
    assert audit(title="Das Büro ist klein", bullets="Nice.", search_terms=["Büro"])["coverage"][0]["matched"] == ["büro"]


def test_search_terms_set_is_sorted_deterministically():
    result = audit(title=GOOD_TITLE, bullets=GOOD_BULLETS, aplus=GOOD_APLUS, search_terms={"wireless charger", "car mount"})
    assert [row["term"] for row in result["coverage"]] == ["car mount", "wireless charger"]


# ---- 正常覆盖逻辑 -----------------------------------------------------------


def test_normal_coverage_has_no_gaps_and_positive_guidance():
    result = good_listing()
    assert result["risk_level"] == "low"
    assert result["missing_fields"] == []
    assert result["gaps"] == []
    assert all(row["coverage"] == 1.0 for row in result["coverage"])
    assert "覆盖尚可" in result["ad_guidance"]


def test_low_coverage_term_becomes_gap_and_intent_task():
    result = audit(
        title="Bluetooth speaker",
        bullets="Loud sound.",
        search_terms=["noise cancelling headphones"],
    )
    assert result["coverage"][0]["coverage"] < 0.5
    assert result["gaps"]
    assert any(task["type"] == "intent_gap" for task in result["tasks"])


def test_half_coverage_is_not_a_gap():
    result = audit(title="Wireless speaker", bullets="Loud.", search_terms=["wireless charger"])
    assert result["coverage"][0]["coverage"] == 0.5
    assert result["gaps"] == []


def test_coverage_is_case_insensitive():
    result = audit(title="CAR MOUNT for dashboard", bullets="Sturdy.", search_terms=["Car Mount"])
    assert result["coverage"][0]["coverage"] == 1.0


# ---- E12：空输入必须 high + 缺失清单，绝不输出“覆盖尚可” ----------------------


def test_e12_empty_input_is_high_with_missing_fields_and_never_ok_coverage():
    result = audit()
    assert result["risk_level"] == "high"
    assert set(result["missing_fields"]) == {"title", "bullets", "search_terms"}
    assert "覆盖尚可" not in result["ad_guidance"]
    assert "覆盖尚可" not in render(result)
    assert any(task["type"] == "fill_field" for task in result["tasks"])


def test_e12_empty_search_terms_alone_is_high():
    result = audit(title=GOOD_TITLE, bullets=GOOD_BULLETS, aplus=GOOD_APLUS)
    assert result["risk_level"] == "high"
    assert result["missing_fields"] == ["search_terms"]
    assert "覆盖尚可" not in result["ad_guidance"]


@pytest.mark.parametrize(
    "overrides, field",
    [
        ({"title": ""}, "title"),
        ({"bullets": ""}, "bullets"),
        ({"search_terms": []}, "search_terms"),
    ],
)
def test_e12_each_required_field_missing_is_high(overrides, field):
    result = good_listing(**overrides)
    assert result["risk_level"] == "high"
    assert field in result["missing_fields"]


# ---- offer 分支不再是死代码：无效价格必须进入风险与广告建议 -------------------


def test_invalid_price_offer_risk_is_not_dead_code():
    result = good_listing(price=0)
    assert any(risk["area"] == "offer" for risk in result["risks"])
    assert "价格" in result["ad_guidance"]


def test_rating_and_review_count_risks():
    low_rating = good_listing(rating=3.9)
    assert any(r["area"] == "reviews" and r["level"] == "high" for r in low_rating["risks"])
    few_reviews = good_listing(review_count=3)
    assert any(r["area"] == "reviews" and r["level"] == "medium" for r in few_reviews["risks"])


def test_short_title_is_medium_not_high():
    result = audit(title="Phone", bullets="Good.", aplus=GOOD_APLUS, search_terms=["phone"])
    assert any(r["area"] == "title" and r["level"] == "medium" for r in result["risks"])


def test_positive_review_has_no_review_risk():
    result = good_listing(reviews="Works great, love it. No issues at all.")
    assert review_risks(result) == []


# ---- 空 / 非法输入不崩溃，契约稳定 -------------------------------------------


def test_result_contract_keys():
    result = good_listing()
    assert set(result) == {
        "risk_level",
        "missing_fields",
        "risks",
        "coverage",
        "gaps",
        "tasks",
        "ad_guidance",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"title": None, "bullets": 123, "aplus": [], "reviews": None},
        {"search_terms": "car mount"},
        {"search_terms": [None, "", "  ", 42, "car"]},
        {"price": "free", "rating": "4.5", "review_count": None},
        {"price": float("nan"), "rating": float("inf"), "review_count": 10**400},
        {"reviews": 12345, "title": "Short"},
    ],
)
def test_invalid_inputs_never_crash(kwargs):
    result = audit(**kwargs)
    assert isinstance(result, dict)
    assert result["risk_level"] in {"high", "medium", "low"}
    assert isinstance(render(result), str)


def test_non_string_text_fields_are_treated_as_missing():
    result = audit(title=None, bullets=123, search_terms="car")
    assert {"title", "bullets"} <= set(result["missing_fields"])


def test_audit_is_deterministic():
    assert good_listing(reviews="broken handle") == good_listing(reviews="broken handle")
