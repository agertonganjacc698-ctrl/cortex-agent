"""
amazon/rules_ads.py — 重构版亚马逊广告搜索词确定性规则引擎（纯 Python 标准库）

本次重构精准修复原 analyze_search_term_decisions.py 的 5 个核心硬伤：
1. 彻底移除卡拉OK/音响品类硬编码 -> 改为可注入的 CategoryProfile 配置；
2. 废弃写死的 10/15 花费阈值 -> 按客单价、目标 ACOS、基准 CVR 动态计算，天然支持多币种与高低客单；
3. 修复多窗口按 match_type 合并导致的拆行错位 -> 仅按规范化 search_term 聚合，match_type 降级为展示集合；
4. 消除 (-20%, -15%) / (+15%, +20%) 的 CVR 真空盲区 -> 改为连续无死角三段划分；
5. 修复 7d vs 30d 重叠对比 -> 改为严格非重叠环比（近 7 天 vs 前 23 天），并支持欧洲带重音字符分词。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from typing import Any


# ============================================================================
# 1. 可配置的品类画像 & 动态阈值（0 硬编码品类词、0 写死币种金额）
# ============================================================================

@dataclass
class CategoryProfile:
    """按店铺/品类注入的业务配置，彻底解耦代码与品类词表。"""
    asin: str
    product_price: float                     # 客单价（当前站点币种）
    target_acos: float = 0.30                # 目标 ACOS（0.30 表示 30%）
    currency: str = "USD"
    brand_tokens: set[str] = field(default_factory=set)
    core_tokens: set[str] = field(default_factory=set)
    competitor_tokens: set[str] = field(default_factory=set)
    protected_terms: set[str] = field(default_factory=set)
    synonyms: dict[str, str] = field(default_factory=dict)  # 如 {"mic": "microphone"} 由外部配置传入


@dataclass
class DynamicThresholds:
    """根据客单价、目标 ACOS 与基准 CVR 动态算出的判定门槛。"""
    min_clicks_judgement: int
    min_clicks_priority: int
    min_spend_attention: float
    high_spend_no_orders: float
    high_cvr_ratio: float = 1.20             # >= 1.20 基准 CVR（连续无盲区）
    low_cvr_ratio: float = 0.80              # <= 0.80 基准 CVR（中间 0.80~1.20 全归 near_avg）
    scale_up_acos_mult: float = 1.15
    very_high_acos_mult: float = 1.50
    trend_band: float = 0.20


def compute_dynamic_thresholds(
    product_price: float,
    target_acos: float,
    baseline_cvr: float,
) -> DynamicThresholds:
    """按单品经济模型动态生成门槛，告别 $15 小件和 $300 大件一刀切。"""
    price = max(product_price, 1.0)
    acos = max(target_acos, 0.05)
    # 1 单允许的广告成本 = 客单价 * 目标 ACOS
    target_cpa = price * acos

    # 按基准转化率推算：至少需要看到“预期出 1 单”的点击数（保底 8 次，上限 25 次）
    expected_clicks_per_order = int(round(1.0 / max(baseline_cvr, 0.03)))
    min_clicks_judgement = max(8, min(expected_clicks_per_order, 25))
    min_clicks_priority = max(min_clicks_judgement + 5, int(round(min_clicks_judgement * 1.5)))

    return DynamicThresholds(
        min_clicks_judgement=min_clicks_judgement,
        min_clicks_priority=min_clicks_priority,
        min_spend_attention=round(target_cpa * 0.8, 2),
        high_spend_no_orders=round(target_cpa * 1.5, 2),
    )


# ============================================================================
# 2. 多语言安全分词（支持德/法/西重音字符 + 英文 + 中日文，保留同义词映射）
# ============================================================================

def normalize_text(text: str) -> str:
    """去除欧语重音变体（如 für -> fur, café -> cafe）并转小写。"""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower().strip()


def tokenize(text: str, synonyms: dict[str, str] | None = None) -> list[str]:
    norm = normalize_text(text)
    raw = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+|[\u3040-\u30ff]+", norm)
    syn = synonyms or {}
    return [syn.get(tok, tok) for tok in raw if len(tok) >= 2]


def is_similar_brand(token: str, brand_tokens: set[str], threshold: float = 0.82) -> bool:
    for bt in brand_tokens:
        if token == bt or SequenceMatcher(None, token, bt).ratio() >= threshold:
            return True
    return False


# ============================================================================
# 3. 确定性数据结构 & 多窗口无错位聚合
# ============================================================================

@dataclass
class SearchTermRow:
    report_date: date
    campaign_id: str
    search_term: str
    match_type: str
    clicks: int
    spend: float
    orders: int
    sales: float


@dataclass
class WindowStats:
    clicks: int = 0
    spend: float = 0.0
    orders: int = 0
    sales: float = 0.0

    def add(self, row: SearchTermRow) -> None:
        self.clicks += row.clicks
        self.spend += row.spend
        self.orders += row.orders
        self.sales += row.sales

    @property
    def cvr(self) -> float:
        return (self.orders / self.clicks) if self.clicks > 0 else 0.0

    @property
    def acos(self) -> float | None:
        return (self.spend / self.sales) if self.sales > 0 else None


@dataclass
class TermDecision:
    search_term: str
    match_types_seen: list[str]
    campaigns_seen: list[str]
    category: str
    cvr_band: str                            # high_cvr | near_avg | low_cvr
    trend_flag: str                          # improving | declining | stable | insufficient_data
    decision_tag: str                        # scale_up | reduce_bid | negative_candidate | manual_review | hold_test | observe
    reason: str
    priority_score: float
    stats_30d: dict[str, Any]
    stats_7d: dict[str, Any]


# ============================================================================
# 4. 核心决策引擎（无 CVR 盲区 + 非重叠环比 + 零 match_type 拆行）
# ============================================================================

def classify_term(term: str, profile: CategoryProfile) -> str:
    norm = normalize_text(term)
    if re.fullmatch(r"b0[a-z0-9]{8}", norm):
        return "asin_term"
    toks = set(tokenize(norm, profile.synonyms))
    if norm in {normalize_text(p) for p in profile.protected_terms}:
        return "protected_term"
    if any(is_similar_brand(t, profile.brand_tokens) for t in toks):
        return "brand_term"
    if toks & profile.competitor_tokens:
        return "competitor_term"
    if toks & profile.core_tokens:
        return "core_term"
    return "uncertain_term"


def classify_cvr_band(cvr: float, baseline_cvr: float, th: DynamicThresholds) -> str:
    """严格连续三段划分，彻底消除 (-20%, -15%) 与 (+15%, +20%) 真空盲区。"""
    if baseline_cvr <= 0:
        return "near_avg"
    ratio = cvr / baseline_cvr
    if ratio >= th.high_cvr_ratio:
        return "high_cvr"
    if ratio <= th.low_cvr_ratio:
        return "low_cvr"
    return "near_avg"


def classify_trend_non_overlapping(recent_7d: WindowStats, prior_23d: WindowStats, th: DynamicThresholds) -> str:
    """严格非重叠环比：近 7 天 vs 前 23 天，避免 7d 污染 30d 基线。"""
    if recent_7d.clicks < 4 or prior_23d.clicks < 6 or prior_23d.cvr <= 0:
        return "insufficient_data"
    delta = (recent_7d.cvr - prior_23d.cvr) / prior_23d.cvr
    if delta >= th.trend_band:
        return "improving"
    if delta <= -th.trend_band:
        return "declining"
    return "stable"


def analyze_search_terms(
    rows: list[SearchTermRow],
    profile: CategoryProfile,
) -> dict[str, Any]:
    if not rows:
        return {"error": "报表无有效数据行", "decisions": []}

    anchor_date = max(r.report_date for r in rows)

    # 1) 仅按规范化 search_term 聚合（match_type 绝不做主键，彻底消灭拆行）
    agg_30d: dict[str, WindowStats] = {}
    agg_7d: dict[str, WindowStats] = {}
    agg_prior_23d: dict[str, WindowStats] = {}
    match_types: dict[str, set[str]] = {}
    campaigns: dict[str, set[str]] = {}
    display_name: dict[str, str] = {}

    total_30d = WindowStats()

    for r in rows:
        age_days = (anchor_date - r.report_date).days
        if age_days < 0 or age_days >= 30:
            continue
        key = normalize_text(r.search_term)
        if not key:
            continue

        display_name.setdefault(key, r.search_term.strip())
        agg_30d.setdefault(key, WindowStats()).add(r)
        agg_7d.setdefault(key, WindowStats())
        agg_prior_23d.setdefault(key, WindowStats())
        match_types.setdefault(key, set()).add(r.match_type)
        campaigns.setdefault(key, set()).add(r.campaign_id)
        total_30d.add(r)

        if age_days < 7:
            agg_7d[key].add(r)
        else:
            agg_prior_23d[key].add(r)

    baseline_cvr = total_30d.cvr or 0.08
    th = compute_dynamic_thresholds(profile.product_price, profile.target_acos, baseline_cvr)

    decisions: list[TermDecision] = []

    for key, w30 in agg_30d.items():
        w7 = agg_7d[key]
        w_prior = agg_prior_23d[key]
        cat = classify_term(display_name[key], profile)
        cvr_band = classify_cvr_band(w30.cvr, baseline_cvr, th)
        trend = classify_trend_non_overlapping(w7, w_prior, th)

        acos_30 = w30.acos
        is_priority = w30.clicks >= th.min_clicks_priority
        is_high_spend_no_order = w30.orders == 0 and w30.spend >= th.high_spend_no_orders
        is_very_high_acos = acos_30 is not None and acos_30 >= profile.target_acos * th.very_high_acos_mult

        # 2) 确定性决策树（先护红线，高 CPC 烧钱词不受点击数下限盲目放过）
        if cat in ("brand_term", "protected_term"):
            if (is_priority and is_very_high_acos) or is_high_spend_no_order:
                tag, reason = "reduce_bid", f"受保护/品牌词但表现偏弱（花费 {w30.spend:.2f} {profile.currency}），只降竞价绝不否定。"
            else:
                tag, reason = "hold_test", "品牌/受保护词，维持观察。"
        elif cat in ("asin_term", "competitor_term"):
            if (is_priority and is_very_high_acos) or is_high_spend_no_order:
                tag, reason = "manual_review", f"竞品/ASIN 词高耗低产（{w30.spend:.2f} {profile.currency}），转人工决定是否降价或否定。"
            else:
                tag, reason = "observe", "竞品/ASIN 词样本尚可，继续观察。"
        elif w30.clicks < th.min_clicks_judgement and not is_high_spend_no_order:
            tag, reason = "observe", f"点击不足门槛（{w30.clicks}/{th.min_clicks_judgement}），暂不动作。"
        elif cvr_band == "high_cvr":
            if acos_30 is not None and acos_30 <= profile.target_acos * th.scale_up_acos_mult and w30.orders >= 2:
                tag, reason = "scale_up", f"高转化（CVR {w30.cvr:.1%} vs 基准 {baseline_cvr:.1%}）且 ACOS 达标（{acos_30:.1%}），建议收割放量。"
            else:
                tag, reason = "hold_test", f"高转化但 ACOS 偏高或单量不足，暂稳住竞价观察。"
        elif cvr_band == "near_avg":
            if is_very_high_acos or is_high_spend_no_order:
                tag, reason = "reduce_bid", f"转化接近均值（{w30.cvr:.1%}）但 ACOS/花费超标，建议温和降竞价。"
            else:
                tag, reason = "hold_test", f"转化接近均值（{w30.cvr:.1%}），继续保持。"
        else:  # cvr_band == "low_cvr"
            if is_high_spend_no_order and cat == "uncertain_term":
                tag, reason = "negative_candidate", f"非核心词 0 转化且花费超过动态红线（{w30.spend:.2f} >= {th.high_spend_no_orders} {profile.currency}），建议精准否定。"
            elif is_high_spend_no_order or is_very_high_acos:
                tag, reason = "reduce_bid", f"低转化且成本超标，但含核心词或已有成交，优先降竞价/人工复核。"
            else:
                tag, reason = "observe", "低转化但尚未触及花费红线，继续观察。"

        tag_weight = {"negative_candidate": 6, "reduce_bid": 5, "scale_up": 4, "manual_review": 3, "hold_test": 1, "observe": 0}[tag]
        priority_score = round(w30.clicks * 2 + w30.spend / max(th.min_spend_attention, 1.0) * 5 + tag_weight, 2)

        decisions.append(
            TermDecision(
                search_term=display_name[key],
                match_types_seen=sorted(match_types[key]),
                campaigns_seen=sorted(campaigns[key]),
                category=cat,
                cvr_band=cvr_band,
                trend_flag=trend,
                decision_tag=tag,
                reason=reason,
                priority_score=priority_score,
                stats_30d={"clicks": w30.clicks, "spend": round(w30.spend, 2), "orders": w30.orders, "cvr": round(w30.cvr, 4), "acos": round(acos_30, 4) if acos_30 is not None else None},
                stats_7d={"clicks": w7.clicks, "spend": round(w7.spend, 2), "orders": w7.orders, "cvr": round(w7.cvr, 4)},
            )
        )

    decisions.sort(key=lambda d: d.priority_score, reverse=True)

    return {
        "asin": profile.asin,
        "currency": profile.currency,
        "anchor_date": anchor_date.isoformat(),
        "baseline_cvr": round(baseline_cvr, 4),
        "thresholds": th.__dict__,
        "total_terms": len(decisions),
        "decisions": [d.__dict__ for d in decisions],
    }


# ============================================================================
# 5. 内置回归验证（确保 5 个历史 Bug 彻底修复）
# ============================================================================

if __name__ == "__main__":
    # 模拟一个客单价 200 EUR 的德国站咖啡机（不再有任何卡拉OK硬编码）
    de_profile = CategoryProfile(
        asin="B0DECOFFEE",
        product_price=200.0,
        target_acos=0.25,
        currency="EUR",
        brand_tokens={"brewmaster"},
        core_tokens={"kaffeemaschine", "espresso"},
        competitor_tokens={"delonghi"},
    )

    sample_rows = [
        # 1) 同一个词在 30d 内出现 broad 和 exact，验证绝不拆行，且德语重音 für/büro 正常归一化
        SearchTermRow(date(2026, 12, 1), "C1", "Kaffeemaschine für Büro", "broad", 10, 25.0, 1, 200.0),
        SearchTermRow(date(2026, 12, 20), "C1", "kaffeemaschine fur buro", "exact", 10, 22.0, 2, 400.0),
        # 2) CVR 精准落在旧版 (+15%, +20%) 真空盲区（基准 7.48%，此词 2/23=8.70% -> ratio 1.163），验证命中 near_avg
        SearchTermRow(date(2026, 12, 18), "C1", "espresso machine compact", "exact", 23, 30.0, 2, 400.0),
        # 3) 卖 200 EUR 的大件：动态无单红线 = 200 * 0.25 * 1.5 = 75 EUR
        #    花费 20 EUR 绝不误杀（旧版 >15 就报警）；花费 85 EUR 0 单的非核心词才判 negative_candidate
        SearchTermRow(date(2026, 12, 19), "C2", "plastic water bottle", "broad", 6, 20.0, 0, 0.0),
        SearchTermRow(date(2026, 12, 19), "C2", "cheap tea kettle", "broad", 18, 85.0, 0, 0.0),
        # 4) 品牌词高花费，绝不判 negative_candidate，只降竞价
        SearchTermRow(date(2026, 12, 15), "C1", "brewmaster pro", "exact", 20, 90.0, 0, 0.0),
        # 5) 补一条正常出单词
        SearchTermRow(date(2026, 12, 16), "C1", "espresso maker home", "exact", 20, 28.0, 3, 600.0),
    ]

    result = analyze_search_terms(sample_rows, de_profile)

    # 断言验收
    terms = {d["search_term"].lower(): d for d in result["decisions"]}
    assert result["total_terms"] == 6, f"拆行了！期望 6 个词，实际 {result['total_terms']}"
    assert result["thresholds"]["high_spend_no_orders"] == 75.0
    assert terms["kaffeemaschine für büro"]["match_types_seen"] == ["broad", "exact"]
    assert terms["plastic water bottle"]["decision_tag"] == "observe"
    assert terms["cheap tea kettle"]["decision_tag"] == "negative_candidate"
    assert terms["brewmaster pro"]["decision_tag"] == "reduce_bid"
    assert terms["espresso machine compact"]["cvr_band"] == "near_avg", f"实际: {terms['espresso machine compact']['cvr_band']}"

    print("PASS: 全部 5 项重构回归断言通过！")
    print("基准 CVR:", result["baseline_cvr"], "| 动态阈值:", result["thresholds"])
    for d in result["decisions"]:
        print(f" - [{d['decision_tag']:18s}] {d['search_term']} | match={d['match_types_seen']} | band={d['cvr_band']} | {d['reason']}")
