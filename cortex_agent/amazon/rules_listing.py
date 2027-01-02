"""amazon/rules_listing.py — Listing 与差评词边界审计（纯标准库 re + dataclasses，零外部依赖）。

- audit 永不抛异常；search_terms 为空或缺少 title / bullets 时 risk_level="high" 并列出缺失字段。
- 英文缺陷词前 3 个词内有否定词不计风险（not yet 不算转折）；中文只看缺陷词前 6 字内单个否定词。
- 返回 risk_level / risks / coverage / gaps / tasks / ad_guidance 结构化 dict；render 提供可读输出。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD = re.compile(r"[a-z0-9\u00c0-\u024f]+(?:[+'’.-][a-z0-9\u00c0-\u024f]+)*")
_EN_CLAUSE = re.compile(r"[.!?;:,\n]+|\b(?:but|however|yet|although|though)\b")
_NOT_YET = re.compile(r"\b(not|never|isn'?t|wasn'?t)\s+yet\b")
_ZH_CLAUSE = re.compile(r"[。！？；，、,.!?;\s]+|但是|不过|可是|然而|但|却")
_EN_NEGATIONS = frozenset({"not", "no", "never", "without", "isn't", "wasn't", "isnt", "wasnt",
                           "don't", "doesn't", "didn't", "hasn't", "can't", "won't"})
_ZH_NEGATIONS = ("没有", "并不", "不会", "不是")
_EN_DEFECTS = ("broken", "defective", "damaged", "leaks", "poor quality", "doesn't work", "not working", "not work")
_ZH_DEFECTS = ("质量差", "不耐用", "坏了", "破损", "漏水", "无法使用")
_STOP = {"the", "and", "for", "with", "from", "this", "that", "your", "you", "are",
         "产品", "适用", "一个", "以及", "使用", "可以", "我们", "这个"}
_FILL_ACTIONS = {"title": "补齐标题：核心词 + 关键属性 + 使用场景。", "bullets": "补齐五点：卖点、参数、场景、异议处理、售后。",
                 "search_terms": "提供后台搜索词，才能评估搜索意图覆盖。"}


@dataclass(frozen=True)
class Coverage:
    term: str
    tokens: tuple[str, ...]
    matched: tuple[str, ...]

    @property
    def ratio(self) -> float:
        return len(self.matched) / len(self.tokens) if self.tokens else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"term": self.term, "tokens": list(self.tokens),
                "matched": list(self.matched), "coverage": round(self.ratio, 4)}


@dataclass(frozen=True)
class Risk:
    area: str
    level: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"area": self.area, "level": self.level, "reason": self.reason}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _terms(value: object) -> list[str]:
    items = [value] if isinstance(value, str) else sorted(value, key=str) if isinstance(value, set) else list(value) if isinstance(value, (list, tuple)) else []
    return list(dict.fromkeys(item.strip() for item in items if isinstance(item, str) and item.strip()))


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _tokens(text: str) -> tuple[str, ...]:
    raw = [match.group(0) for match in _WORD.finditer(text.lower())]
    raw += re.findall(r"[\u4e00-\u9fff]{2,}", text)
    out: list[str] = []
    for token in raw:
        if len(token) >= 2 and token not in _STOP and token not in out:
            out.append(token)
    return tuple(out)


def _present(token: str, text_low: str) -> bool:
    # 中文无词边界，按子串；英文用 ASCII 边界，兼容 "car手机支架" 又不命中 scarf。
    if _CJK.search(token):
        return token in text_low
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", text_low) is not None


def _coverage(terms: list[str], text: str) -> tuple[Coverage, ...]:
    low = text.lower()
    return tuple(
        Coverage(term, tokens, tuple(token for token in tokens if _present(token, low)))
        for term in terms
        for tokens in (_tokens(term),)
    )


def _review_hits(reviews: str) -> list[str]:
    hits: list[str] = []
    text = _NOT_YET.sub(r"\1", reviews.replace("’", "'").lower())
    for clause in _EN_CLAUSE.split(text):
        for term in _EN_DEFECTS:
            for match in re.finditer(rf"\b{re.escape(term)}\b", clause):
                window = _WORD.findall(clause[: match.start()])[-3:]
                if not any(word in _EN_NEGATIONS for word in window):
                    hits.append(term)
    for clause in _ZH_CLAUSE.split(reviews):
        for term in _ZH_DEFECTS:
            index = clause.find(term)
            if index >= 0 and sum(map(clause[max(0, index - 6):index].count, _ZH_NEGATIONS)) != 1:
                hits.append(term)
    return list(dict.fromkeys(hits))


def _tasks(missing: list[str], gaps: tuple[Coverage, ...], hits: list[str]) -> list[dict[str, Any]]:
    tasks = [{"type": "fill_field", "field": field, "action": _FILL_ACTIONS[field]} for field in missing]
    tasks += [{"type": "intent_gap", "term": row.term,
               "action": "补充到标题/五点/A+或图片文案，先确认该搜索词与产品真实功能匹配。"} for row in gaps[:8]]
    if hits:
        tasks.append({"type": "fix_reviews", "action": "先处理差评中的质量/不可用问题，再考虑放量。"})
    return tasks


def _ad_guidance(risk_level: str, risks: list[Risk], has_gaps: bool, has_terms: bool) -> str:
    if risk_level == "high":
        areas = "、".join(dict.fromkeys(risk.area for risk in risks if risk.level == "high"))
        return f"存在高风险项（{areas}）：先修复，暂停激进放量；相关词先观察或小幅控 bid。"
    if any(risk.area in ("reviews", "offer") for risk in risks):
        return "存在 Offer / Review 待确认项：先核实价格与评价，再决定是否放量。"
    if has_gaps:
        return "相关搜索词不宜直接否定；先补 Listing 承接，再观察 CTR/CVR。"
    if has_terms:
        return "Listing 文本对已给搜索词覆盖尚可，可结合广告数据继续做收割/预算/出价判断。"
    return "缺少搜索词与核心 Listing 字段：先补齐输入，无法评估覆盖。"


def audit(
    *,
    title: str = "",
    bullets: str = "",
    aplus: str = "",
    search_terms: list[str] | None = None,
    reviews: str = "",
    price: float | None = None,
    rating: float | None = None,
    review_count: int | None = None,
) -> dict[str, Any]:
    """审计 Listing 文本与差评，返回结构化风险、覆盖缺口与广告动作建议。"""
    title, bullets, aplus, review_text = _text(title), _text(bullets), _text(aplus), _text(reviews)
    terms = _terms(search_terms)
    risks: list[Risk] = []
    missing: list[str] = []

    if not title:
        missing.append("title")
        risks.append(Risk("title", "high", "未提供标题，无法承接核心搜索意图。"))
    elif len(_tokens(title)) < 5:
        risks.append(Risk("title", "medium", "标题信息偏少，可能无法覆盖关键属性/场景。"))
    if not bullets:
        missing.append("bullets")
        risks.append(Risk("bullets", "high", "未提供五点，转化理由和异议处理不足。"))
    if not terms:
        missing.append("search_terms")
        risks.append(Risk("search_terms", "high", "未提供搜索词，无法评估搜索意图覆盖。"))
    if not aplus:
        risks.append(Risk("a_plus", "medium", "未提供 A+ 内容，品牌故事/对比/场景证明不足。"))

    hits = _review_hits(review_text)
    if hits:
        risks.append(Risk("reviews", "high", f"Review 摘要出现质量/不可用问题：{', '.join(hits)}。"))
    rating_num = _number(rating)
    if rating_num is not None and rating_num < 4.0:
        risks.append(Risk("reviews", "high", f"评分 {rating_num:.1f} 偏低，广告放量前需处理信任问题。"))
    count_num = _number(review_count)
    if count_num is not None and count_num < 15:
        risks.append(Risk("reviews", "medium", f"评论数 {count_num:g} 偏少，新品期应保守评估 CVR。"))
    price_num = _number(price)
    if price is not None and (price_num is None or price_num <= 0):
        risks.append(Risk("offer", "medium", "价格无效或未确认，无法判断 offer 竞争力。"))

    listing_text = "\n".join(part for part in (title, bullets, aplus) if part)
    coverage = _coverage(terms, listing_text) if terms else ()
    gaps = tuple(row for row in coverage if row.ratio < 0.5)
    if gaps:
        risks.append(Risk("search_terms", "medium", f"{len(gaps)} 个搜索词在 Listing 中覆盖不足 50%。"))

    risk_level = "high" if any(r.level == "high" for r in risks) else "medium" if risks else "low"
    return {
        "risk_level": risk_level,
        "missing_fields": missing,
        "risks": [risk.to_dict() for risk in risks],
        "coverage": [row.to_dict() for row in coverage],
        "gaps": [row.to_dict() for row in gaps],
        "tasks": _tasks(missing, gaps, hits),
        "ad_guidance": _ad_guidance(risk_level, risks, bool(gaps), bool(terms)),
    }


def render(result: dict[str, Any]) -> str:
    """把 audit 结果渲染为可读 Markdown。"""
    lines = ["# Listing 转化诊断", "",
             f"- 风险等级：{result.get('risk_level', 'high')}",
             f"- 广告动作建议：{result.get('ad_guidance', '')}"]
    if result.get("missing_fields"):
        lines.append(f"- 缺失字段：{', '.join(result['missing_fields'])}")
    lines += ["", "## 搜索意图覆盖"]
    lines += [f"- {r['term']}: 覆盖 {r['coverage']:.0%}，命中 {', '.join(r['matched']) or '-'}"
              for r in result.get("coverage") or []] or ["（未提供搜索词或无法评估）"]
    lines += ["", "## 转化风险"]
    lines += [f"- [{r['level']}] {r['area']}: {r['reason']}"
              for r in result.get("risks") or []] or ["（未发现明显文本层风险）"]
    lines += ["", "## Listing 任务"]
    lines += [f"- {t.get('term') or t.get('field') or t.get('type')}: {t['action']}"
              for t in result.get("tasks") or []] or ["（暂无明确补充任务）"]
    return "\n".join(lines) + "\n"
