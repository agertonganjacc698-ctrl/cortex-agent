"""极简入口：CSV 体检 → rules_ads → loop AI 复核 → policy 硬闸 → 提案 JSONL。

默认 dry_run=True；本 CLI 不接外部写接口，--live 也只落本地提案。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from .adapters.csv_loader import load_search_term_csv
from .amazon.rules_ads import CategoryProfile, SearchTermRow, analyze_search_terms
from .core.approval import ApprovalManager
from .core.llm import LLMClient
from .core.loop import AgentLoop, LoopResult, ToolSpec, wrap_external_data
from .core.policy import ActionProposal, PolicyConfig, check_proposal
from .core.store import Store

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_PROFILE = PACKAGE_DIR / "config" / "profiles" / "demo.json"
DEFAULT_POLICY = PACKAGE_DIR / "config" / "policy.json"
DEFAULT_OUTPUT, DEFAULT_DB = Path("tmp/proposals.jsonl"), Path("tmp/cortex.db")
ACTION_BY_TAG = {"negative_candidate": "add_negative_exact", "reduce_bid": "adjust_bid", "scale_up": "scale_up"}
CHANGE_BY_ACTION = {"add_negative_exact": 0.0, "adjust_bid": -10.0, "scale_up": 10.0}
BASE_BID = 1.0  # 离线占位竞价：CSV 未映射 cpc 时提案的 current_value


def _fail(error: str, fix_hint: str) -> dict:
    return {"ok": False, "error": error, "fix_hint": fix_hint}

def _load_json(path: Path) -> tuple[dict | None, dict | None]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, _fail(f"无法读取配置 {path}：{exc}", "确认路径存在、有读取权限且是合法 JSON。")
    if not isinstance(data, dict):
        return None, _fail(f"配置必须是 JSON 对象：{path}", "用 { ... } 形式的对象配置。")
    return data, None

def _tokens(value, field: str) -> set[str]:
    """字符串序列 → 集合；字符串本身非法，避免 set('mybrand') 静默拆字符。"""
    if value is None:
        return set()
    if isinstance(value, str) or not isinstance(value, (list, tuple, set)) or any(not isinstance(v, str) for v in value):
        raise TypeError(f"{field} 必须是字符串数组")
    return {v.strip() for v in value if v.strip()}

def load_profile(path) -> tuple[CategoryProfile | None, dict | None]:
    data, error = _load_json(path)
    if error:
        return None, error
    try:
        price = data["product_price"]
        if isinstance(price, bool):
            raise TypeError("product_price 不能是布尔值")
        profile = CategoryProfile(
            asin=str(data["asin"]).strip(), product_price=float(price),
            target_acos=float(data.get("target_acos", 0.30)), currency=str(data.get("currency", "USD")),
            brand_tokens=_tokens(data.get("brand_tokens"), "brand_tokens"),
            core_tokens=_tokens(data.get("core_tokens"), "core_tokens"),
            competitor_tokens=_tokens(data.get("competitor_tokens"), "competitor_tokens"),
            protected_terms=_tokens(data.get("protected_terms"), "protected_terms"),
            synonyms=dict(data.get("synonyms") or {}))
    except (KeyError, TypeError, ValueError) as exc:
        return None, _fail(f"品类画像不合法：{path}（{exc}）", "必须提供 asin 与 product_price；tokens 用字符串数组。")
    if not profile.asin or profile.product_price <= 0:
        return None, _fail(f"品类画像不合法：{path}", "必须提供非空 asin 与 >0 的 product_price。")
    return profile, None

def load_policy(path) -> tuple[PolicyConfig | None, dict | None]:
    data, error = _load_json(path)
    if error:
        return None, error
    try:
        return PolicyConfig.model_validate(data), None
    except Exception as exc:
        return None, _fail(f"policy.json 不合法：{exc}", "按 max_change_pct/operate_ttl_minutes 等字段修正。")

def to_search_rows(rows):
    return [SearchTermRow(date.fromisoformat(r["report_date"]), r["campaign_id"], r["search_term"], r["match_type"],
                          r["clicks"], r["spend"], r["orders"], r["sales"]) for r in rows]


def decision_to_proposal(decision, profile, index, anchor):
    """可行动标签才产出提案；observe/hold_test/manual_review 一律不写。"""
    action = ACTION_BY_TAG.get(decision.get("decision_tag", ""))
    if action is None:
        return None
    change, stats = CHANGE_BY_ACTION[action], decision.get("stats_30d") or {}
    return ActionProposal(
        proposal_id=f"PROP-{anchor}-{index:03d}", sid=f"shop_{profile.asin.lower()}", asin=profile.asin,
        campaign_id=(decision.get("campaigns_seen") or ["UNKNOWN"])[0], action_type=action,
        target=decision["search_term"], current_value=BASE_BID, change_pct=change,
        proposed_value=round(BASE_BID * (1 + change / 100), 4),
        evidence={"window": "30d", "clicks": int(stats.get("clicks", 0)), "spend": float(stats.get("spend", 0.0)),
                  "orders": int(stats.get("orders", 0)), "currency": profile.currency},
        reason=str(decision.get("reason") or decision.get("decision_tag")))


def evaluate_proposals(proposals, *, policy, protected_terms, freshness, store, dry_run):
    """逐条过冷却/保护词/±20% 硬闸；过期报表一律标记 blocked，绝不放行。"""
    records = []
    for p in proposals:
        verdict = check_proposal(p, policy, protected_terms, in_cooldown=store.is_rejected_in_cooldown(
            p.sid, p.campaign_id, p.target, p.action_type))
        reason = "" if freshness["allow_realtime_bid_adjust"] else "stale_data"
        reason = reason or ("" if verdict["ok"] else verdict["error"])
        records.append({**p.model_dump(), "dry_run": dry_run, "stale": freshness["stale"], "blocked": bool(reason),
                        "block_reason": reason, "policy_ok": verdict["ok"], "policy_error": verdict["error"], "policy_fix_hint": verdict["fix_hint"]})
    return records


def review_with_loop(rules, freshness, *, llm, store, approval, policy, protected_terms):
    loop = AgentLoop(llm, store, approval, policy=policy, protected_terms=protected_terms, session_id="stage-a-card12")
    loop.register(ToolSpec("run_ads_rules", "read_only", lambda: rules, description="读取确定性广告规则引擎的决策摘要"))
    context = {"freshness": {k: freshness[k] for k in ("latest_date", "stale", "alerts", "reminder")}, "rules": rules}
    return loop.run("请复核以下搜索词规则结果，指出风险与不确定项，不要编造数据：\n"
                    + wrap_external_data(json.dumps(context, ensure_ascii=False, default=str)))


def deterministic_review(rules, freshness):
    counts = Counter(d["decision_tag"] for d in rules.get("decisions", []))
    lines = [f"离线确定性复核：共 {sum(counts.values())} 个搜索词。",
             *(f"- {tag}: {count}" for tag, count in sorted(counts.items()))]
    if freshness["stale"]:
        lines.append("- 报表过期：已禁止实时调价。")
    lines.append(f"- 归因提醒：{freshness['reminder']}")
    return LoopResult("\n".join(lines), 0, "final")


def run_pipeline(csv_path, *, profile_path=None, output_path=None, db_path=None, dry_run=True,
                 offline=False, llm=None, today=None):
    profile, error = load_profile(profile_path or DEFAULT_PROFILE)
    if error:
        return error
    policy, error = load_policy(DEFAULT_POLICY)
    if error:
        return error
    loaded = load_search_term_csv(csv_path, today=today)
    if not loaded["ok"]:
        return loaded
    rules = analyze_search_terms(to_search_rows(loaded["rows"]), profile)
    if rules.get("error"):
        return _fail(rules["error"], "检查 CSV 是否含有效日期/搜索词/点击/花费后重试。")

    warnings, protected = list(loaded["warnings"]), sorted(profile.protected_terms)
    store = Store(db_path or ":memory:")
    try:
        approval = ApprovalManager(store, policy=policy, protected_terms=protected)
        review = deterministic_review(rules, loaded)
        if not offline:
            try:
                llm = llm or LLMClient(fast_model=os.environ.get("CORTEX_FAST_MODEL", "gpt-4o-mini"),
                                       smart_model=os.environ.get("CORTEX_SMART_MODEL", "gpt-4o"),
                                       max_cost_per_run=policy.max_cost_per_run, max_daily_cost=policy.max_daily_cost)
                review = review_with_loop(rules, loaded, llm=llm, store=store, approval=approval,
                                          policy=policy, protected_terms=protected)
            except Exception as exc:  # 缺 API key / 网络 / 熔断失败都不得穿出 Traceback
                warnings.append(f"AI 复核不可用（{type(exc).__name__}: {exc}），已降级为确定性复核")
        anchor = (loaded["latest_date"] or date.today().isoformat()).replace("-", "")
        proposals = [p for i, d in enumerate(rules["decisions"]) if (p := decision_to_proposal(d, profile, i, anchor))]
        records = evaluate_proposals(proposals, policy=policy, protected_terms=protected,
                                     freshness=loaded, store=store, dry_run=dry_run)
        target = Path(output_path or DEFAULT_OUTPUT)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8") as handle:
                handle.writelines(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in records)
        except OSError as exc:
            return _fail(f"无法写入提案文件 {target}：{exc}", "换一个可写目录或修正路径权限后重试。")
    finally:
        store.close()

    return {"ok": True, "csv": str(csv_path), "profile": profile.asin, "output": str(target), "dry_run": dry_run,
            "row_count": loaded["row_count"], "decision_count": len(rules["decisions"]),
            "proposals_written": len(records), "blocked": sum(r["blocked"] for r in records),
            "warnings": warnings, "review": review.reply,
            "freshness": {k: loaded[k] for k in ("latest_date", "stale", "days_old", "allow_realtime_bid_adjust", "alerts", "reminder")}}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cortex-agent", description="Amazon Cortex 极简闭环：CSV 体检 → 规则引擎 → AI 复核 → 资金硬闸 → 提案落盘")
    parser.add_argument("--csv", required=True, help="亚马逊搜索词报表 CSV")
    parser.add_argument("--profile", help="品类画像 JSON；缺省用包内 config/profiles/demo.json")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="提案 JSONL 路径")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="审批/轨迹 SQLite 路径")
    parser.add_argument("--offline", action="store_true", help="不调用模型，使用确定性复核")
    parser.add_argument("--today", type=date.fromisoformat, help="YYYY-MM-DD，覆盖新鲜度基准日（测试用）")
    switch = parser.add_mutually_exclusive_group()
    switch.add_argument("--dry-run", dest="dry_run", action="store_true", help="只落提案不写外部（默认）")
    switch.add_argument("--live", dest="dry_run", action="store_false", help="显式关闭 dry_run；本 CLI 仍无外部写接口")
    parser.set_defaults(dry_run=True)
    return parser


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        result = run_pipeline(args.csv, profile_path=args.profile, output_path=args.output, db_path=args.db,
                              dry_run=args.dry_run, offline=args.offline, today=args.today)
    except Exception as exc:  # 最后兜底：任何意外都不得穿出 Traceback
        result = _fail(f"运行失败：{type(exc).__name__}: {exc}", "核对参数与输入文件；模型问题可加 --offline。")
    if not result["ok"]:
        print(json.dumps({"ok": False, "error": result["error"], "fix_hint": result.get("fix_hint", "")},
                         ensure_ascii=False), file=sys.stderr)
        return 2
    summary = {k: result[k] for k in ("ok", "csv", "profile", "output", "dry_run", "row_count", "decision_count",
                                     "proposals_written", "blocked", "warnings", "review")}
    summary |= {k: result["freshness"][k] for k in ("stale", "allow_realtime_bid_adjust")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
