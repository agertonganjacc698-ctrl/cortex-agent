"""对话式 Agent 的域工具注册表。

把已建原语暴露成 LLM 可调用的工具。写操作（execute_actions）在工具内部
强制走 permission 审批——LLM 无法绕过人工把关。
"""
from __future__ import annotations

import json
import math
import os
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import coder_agent, config as config_mod, script_tool, tool_deferral
from . import account_diagnosis, action_queue, actions as act_mod, competitor_audit, executor, guardrails, hooks, image_audit, knowledge, listing_audit, memory, memory_core, memory_store, ocr, offer_audit, ops_bridge, permission, patrol as patrol_mod, profiles, review_audit, skills, tools_general
from . import policy
from .rule_engine import RuleEngineError


@dataclass
class ToolContext:
    from_mcp: Optional[str] = None       # 执行/拉数用的 MCP 服务器
    execute: bool = False                # True=真写；False=dry-run
    protected: list = field(default_factory=list)
    last_report: str = ""
    last_detail_csv: str = ""
    asin: str = ""
    actions: list = field(default_factory=list)
    lingxing_result: dict = field(default_factory=dict)   # 最近一次领星巡检候选
    plan_mode: bool = False                                # 计划模式：禁止写入执行
    workspace: str = ""                                    # 通用工具的工作目录（默认 cwd）
    workspace_declared: str = ""                           # 调用方显式指定的工作区；范围锁定不得越过它往上放宽
    todos: list = field(default_factory=list)              # 当前任务计划（todo_write 维护）
    perm: permission.PermissionState = field(default_factory=permission.PermissionState)
    session_id: str = ""                                   # 用于运行时间线
    turn_id: str = ""                                      # 当前用户轮次
    task_id: str = ""                                      # 绑定长任务，用于自动记录续跑/阻塞点
    # 本轮记忆写入连续失败了几次（熔断用）。记成 (turn_id, 次数)，
    # 换一轮自动归零 —— 不需要谁去主动 reset。
    memory_write_fails: tuple = ("", 0)
    # 本轮自动召回了哪几条记忆。运行时填、展示层读——**指示器必须是确定性的**：
    # 用户凭它知道"记忆起作用了"，而不是靠模型在回答里顺口提一句（模型经常不提）。
    memory_recall: dict[str, Any] = field(default_factory=dict)
    # 「拿不准就弹选项」的通道（ask.AskFn）。None = 没人可问（cron/飞书/管道），
    # 此时 ask_user_question 立刻按推荐项继续，不等 —— 见 ask.py 顶部。
    ask_fn: Any = None
    # 「用户按停止了吗」。等长任务的工具靠它及时收手；None = 没有这个通道。
    cancel_check: Any = None
    ops_unattended: bool = False                               # 定时任务：没人在场
    ops_readonly: bool = False                                 # 子 agent / 脚本：板块能力只许读
    ops_r1_quota: Any = None                                   # 主线显式分配给子任务的 R1 额度（仅内存）
    turn_model: str = ""                                       # 这一轮实际用的模型名
    write_root: str = ""                                       # 只许写这个目录（可写子 agent 的克隆）
    sandbox: str = ""                                          # 强制命令进沙箱：strict / workspace / readonly
    allowed_tools: Any = None                                  # 只许调这些工具；只信内部赋的 set/frozenset，None = 不限（普通 CLI）
    checkpoint_turn: Any = None                                # 这是会话的第几轮（按轮回退用），None = 不记
    result_cards: list = field(default_factory=list)           # 板块结果的可视化描述，主循环排空后发事件
    tainted: str = ""                                          # 本轮读过哪类外部内容（空=没有）
    rule_ask: bool = False                                     # 当前调用命中了用户写的 ask 规则
    ops_denied: set = field(default_factory=set)               # 本轮被用户拒绝过的（能力+参数）
    live_tools: Any = None                                     # 本轮真正挂给模型的工具表（按需加载会往里加）
    step_mode: bool = False                                    # 仅可信宿主显式传入步骤时置位，隔离旧路径
    step_authorized: bool = False                              # 步骤身份校验通过且本步有获准职责
    step_scope: str = ""                                       # 当前步骤授权的 scope
    step_marketplace: str = ""                                 # 当前步骤站点（仅 DE）
    step_sku: str = ""                                         # 当前步骤 SKU
    step_auth_version: str = ""                                # 当前步骤授权版本
    step_roles: frozenset = field(default_factory=frozenset)   # 当前步骤获准职责
    step_selected: frozenset = field(default_factory=frozenset)  # 宿主本步选择的职责
    step_needs: frozenset = field(default_factory=frozenset)   # 原话意图命中的职责
    step_catalog_duties: frozenset = field(default_factory=frozenset)
    step_mounted: frozenset = field(default_factory=frozenset)  # 实际挂载的工具名
    step_sources: dict = field(default_factory=dict)           # 白名单投影后的有效来源元数据与字段
    step_max_steps: int = 0                                    # 本轮显式步数上限（仅展示上限，不伪造剩余值）
    step_use_tools: bool = True                                # 本轮是否允许挂载本步工具
    step_public_session_id: str = ""                           # 对外回执保留的请求会话 id；内部执行使用新 id
    step_delegations: dict = field(default_factory=dict)       # 本轮校验后的按需委派配置（职责 -> 角色与步数）
    # 本轮有哪几项是**替用户定的**（超时/无通道按推荐项走）。收尾说明必须是
    # 确定性的：界面读这一份自己画，不能指望模型在总结里顺口提一句。
    auto_decisions: list = field(default_factory=list)
    asked_count: int = 0                                       # 本轮已经弹过几次选项（防问个不停）
    ops_bridge: dict[str, Any] = field(default_factory=dict)  # KLIEOP 嵌入模式工具桥接
    ops_context: dict[str, Any] = field(default_factory=dict)  # 当前 Ops 页面/板块上下文
    provider: Any = None                                       # 当前主脑 provider（供 dispatch_subagent）
    read_paths: set = field(default_factory=set)               # 本会话已 read_file 过的绝对路径（改前必读软护栏）
    # 本轮改过的文件（工具写进来，agent_loop 排空后发成 file_change 事件）。
    # 放在 ctx 上是因为工具函数拿不到 emit —— 它只在 agent_loop 那一层。
    file_changes: list = field(default_factory=list)
    workspace_base: str = ""                                  # 会话最初工作区；跨仓库目标解析始终从这里发现候选
    target_project: str = ""                                  # 当前锁定的工程目标（跨轮保留，显式新目标可切换）
    target_root: str = ""
    target_explicit: bool = False
    scope_confidence: str = ""
    scope_ambiguous: bool = False
    behavioral_task: bool = False                              # UI/输出/交互类任务，完成前需运行路径验证
    search_recovery_required: bool = False                     # 0 文件后先 list_dir，禁止继续盲搜
    consecutive_search_deadends: int = 0
    navigation_since_read: int = 0
    executed_writes: bool = False                              # 本轮真的下过写指令（广告执行等），供收尾自查门禁判定
    route_lane: str = ""                                       # 本轮路线（routing.classify）：chat|board|work，供思考深度自适应
    thinking_effort: str = ""                                  # 本轮实际生效的思考深度（运行时填，展示层读）
    progress_reporting_disabled: bool = False                  # 只读子 agent 等内部执行不展示主任务汇报
    progress_required: bool = False                            # 复杂/多步任务启用结构化汇报闭环
    progress_execution_expected: bool = False                  # 用户明确要求落地执行，而非只要方案
    progress_query: str = ""
    progress_started: bool = False
    progress_start: dict[str, Any] = field(default_factory=dict)
    progress_active_phase: int = 0
    progress_started_phases: set[int] = field(default_factory=set)
    progress_phase_reports: dict[int, dict[str, Any]] = field(default_factory=dict)
    progress_final: dict[str, Any] = field(default_factory=dict)
    progress_tool_evidence: list[str] = field(default_factory=list)
    progress_phase_tool_evidence: dict[int, list[str]] = field(default_factory=dict)
    progress_attention: list[str] = field(default_factory=list)
    progress_last_event: dict[str, Any] = field(default_factory=dict)
    knowledge_citations: list[dict[str, Any]] = field(default_factory=list)  # 本轮可用的 [K#] 证据
    knowledge_retrieval_expected: bool = False                              # 命中亚马逊检索路由
    knowledge_risk: str = "none"                                           # none/low/medium/high
    knowledge_query: str = ""
    # 本轮带图请求实际走了视觉三档中的哪一档（见 vision.route_images）。
    # 必须一路回传到前端/KLIEOP：降级本身不是问题，**降级了却不说**才是——
    # 此前正是因为没人知道降级发生过，Listing 的图片分析静默空转了很久。
    vision_tier: dict[str, Any] = field(default_factory=dict)
    vision_notes: list[str] = field(default_factory=list)
    # ── 目标模式 ────────────────────────────────────────────────────────────
    # 「一句话交出去，达成之前不停」。开关本身在这里，验收标准落在 goal_store
    # （跨上下文压缩不丢），判定由 agent_loop._goal_gate_feedback 做 —— 三样东西
    # 都在运行时手上，模型改不了自己的及格线。
    goal_mode: bool = False
    goal_query: str = ""                                       # 立约时用的那句指令（换指令要重新立约）
    goal_state: dict[str, Any] = field(default_factory=dict)   # 给界面的确定性投影（goal_store.public_state）
    # 交给验收员看的证据。**必须带命令原文和输出**：`progress_tool_evidence` 每条只留
    # 结果的第一行，而 run_command 的第一行恰好是「[退出码 0]」—— 验收员因此看不到
    # 跑的是哪条命令、输出是什么，只能一遍遍判"只有声称、无证据"（真机冒烟实测，
    # 连判三轮相同后撞上无进展熔断）。判定的上限是证据通道的上限。
    goal_evidence: list[str] = field(default_factory=list)


# 服务缺少可信作用域（或只有公开/用户显式共享输入）时允许暴露的工具。
# 不含记忆、本地路径/命令、账号巡检执行、私库检索、子代理与动态搜索等私有能力。
PUBLIC_SHARED_TOOL_NAMES = frozenset({
    "ask_user_question",
    "run_listing_audit",
    "run_review_audit",
    "run_offer_audit",
    "klieop_ops_list_tools",
    "klieop_ops_call_tool",
    "klieop_ops_read_result",
    "web_search",
    "web_fetch",
    "self_critique",
})

# 仅当前可信步骤可按需挂载的只读能力；不进入 TOOL_SCHEMAS / PUBLIC_SHARED_TOOL_NAMES。
STEP_ROLE_NAMES = frozenset({"product", "finance", "inventory"})
STEP_CAPABILITY_SPECS = {
    "product": {
        "tool": "product_lookup",
        "purpose": "读取本步授权的商品变体与替代品摘要",
        "fields": ("variant", "substitute"),
    },
    "finance": {
        "tool": "finance_calculate",
        "purpose": "汇总同币种单位毛利与获准预计缺货量，并给出乘积估算",
        "fields": ("currency", "unit_margin", "shortage_qty"),
    },
    "inventory": {
        "tool": "inventory_lookup",
        "purpose": "读取本步授权的库存、销量、在途、到货与补货周期摘要",
        "fields": ("available", "sales_window", "sales", "inbound_qty", "eta", "lead_days"),
    },
}
STEP_TOOL_NAMES = frozenset(spec["tool"] for spec in STEP_CAPABILITY_SPECS.values())
# 常见 ISO 4217 币种代码；缺失、空串、嵌套或非法代码都不参与乘积估算。
_STEP_CURRENCY_CODES = frozenset({
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN", "BAM",
    "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BRL", "BSD", "BTN",
    "BWP", "BYN", "BZD", "CAD", "CDF", "CHF", "CLP", "CNY", "COP", "CRC", "CUP",
    "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP", "ERN", "ETB", "EUR", "FJD",
    "FKP", "GBP", "GEL", "GHS", "GIP", "GMD", "GNF", "GTQ", "GYD", "HKD", "HNL",
    "HTG", "HUF", "IDR", "ILS", "INR", "IQD", "IRR", "ISK", "JMD", "JOD", "JPY",
    "KES", "KGS", "KHR", "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK", "LBP",
    "LKR", "LRD", "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP",
    "MRU", "MUR", "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK",
    "NPR", "NZD", "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG", "QAR",
    "RON", "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK", "SGD", "SHP",
    "SLE", "SOS", "SRD", "SSP", "STN", "SVC", "SYP", "SZL", "THB", "TJS", "TMT",
    "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX", "USD", "UYU", "UZS",
    "VES", "VND", "VUV", "WST", "XAF", "XCD", "XOF", "XPF", "YER", "ZAR", "ZMW",
    "ZWL",
})
_STEP_TOOL_DUTIES = {spec["tool"]: duty for duty, spec in STEP_CAPABILITY_SPECS.items()}
_STEP_SCHEMAS = {
    duty: {
        "type": "function",
        "function": {
            "name": spec["tool"],
            "description": spec["purpose"],
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }
    for duty, spec in STEP_CAPABILITY_SPECS.items()
}


def step_tool_schemas(names: Any) -> list:
    if not isinstance(names, (set, frozenset)):
        return []
    wanted = frozenset(x for x in names if isinstance(x, str))
    return [
        _STEP_SCHEMAS[duty]
        for duty in ("product", "finance", "inventory")
        if STEP_CAPABILITY_SPECS[duty]["tool"] in wanted
    ]


def _step_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _step_scalar(value: Any) -> Any:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def _step_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = float(value)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _step_display(value: Any) -> str:
    if isinstance(value, bool) or isinstance(value, (dict, list, tuple, set)):
        return "未知"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def project_step_source(duty: str, raw: Any, *, scope: str, marketplace: str,
                        sku: str, auth_version: str, include_fields: bool = False) -> dict | None:
    """把宿主单步来源投影为白名单元数据/业务字段；不复制嵌套或整包。"""
    spec = STEP_CAPABILITY_SPECS.get(duty)
    if not isinstance(spec, dict) or not isinstance(raw, dict):
        return None
    expected = {
        "scope": scope,
        "marketplace": marketplace,
        "sku": sku,
        "auth_version": auth_version,
    }
    for key in ("scope", "marketplace", "sku", "auth_version"):
        value = raw.get(key)
        if not isinstance(value, str) or value != expected[key]:
            return None
    for key in ("source", "version", "window", "ref"):
        if not _step_nonempty_str(raw.get(key)):
            return None
    status = raw.get("status")
    if status not in ("ok", "empty", "failed", "unqueried"):
        return None
    item = {
        "source": raw["source"],
        "version": raw["version"],
        "window": raw["window"],
        "ref": raw["ref"],
        "status": status,
    }
    if not include_fields or status != "ok":
        return item
    fields: dict[str, Any] = {}
    if duty == "product":
        for key in spec["fields"]:
            value = _step_scalar(raw.get(key))
            fields[key] = "未知" if value is None else value
    elif duty == "finance":
        currency_raw = raw.get("currency")
        currency_text = currency_raw.strip() if isinstance(currency_raw, str) else ""
        currency_ok = (
            isinstance(currency_raw, str)
            and len(currency_text) == 3
            and currency_text.isascii()
            and currency_text.upper() in _STEP_CURRENCY_CODES
        )
        fields["currency"] = currency_text if currency_ok else "未知"
        unit_margin = _step_number(raw.get("unit_margin"))
        shortage_qty = _step_number(raw.get("shortage_qty"))
        fields["unit_margin"] = "未知" if unit_margin is None else unit_margin
        fields["shortage_qty"] = "未知" if shortage_qty is None else shortage_qty
        if (currency_ok and unit_margin is not None and shortage_qty is not None):
            fields["estimate"] = unit_margin * shortage_qty
        else:
            fields["estimate"] = "未知"
    else:
        for key in spec["fields"]:
            value = _step_scalar(raw.get(key))
            fields[key] = "未知" if value is None else value
    item["fields"] = fields
    return item


# OpenAI function-calling schema
TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "run_patrol",
        "description": "广告巡检不会修改广告。数据源三选一：本地 CSV(source)、MCP 服务器(from_mcp)、"
                       "或领星 OpenAPI(from_lingxing=true + sid)。CSV 和 MCP 会写报告和巡检记忆，"
                       "MCP 还会写临时 CSV，领星会记录影子账。",
        "parameters": {"type": "object", "properties": {
            "source": {"type": "string", "description": "搜索词报告 CSV 路径（用 MCP/领星 时留空）"},
            "from_mcp": {"type": "string", "description": "MCP 服务器名（用 MCP 拉数时填）"},
            "from_lingxing": {"type": "boolean", "description": "true=走领星 OpenAPI 店铺维度规则引擎（需 sid）"},
            "sid": {"type": "integer", "description": "领星店铺 SID（from_lingxing 时必填）"},
            "asin": {"type": "string"}, "site": {"type": "string"},
            "target_acos": {"type": "number", "description": "目标 ACOS；留空则读取运营画像/全局配置"},
            "days": {"type": "integer"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "run_account_diagnosis",
        "description": "账户级广告诊断：按 ASIN/活动/搜索词汇总浪费、赢家词、预算观察和 Listing 语义缺口。适合先看全局再决定是否巡检/执行。",
        "parameters": {"type": "object", "properties": {
            "source": {"type": "string", "description": "搜索词/广告报表 CSV 路径"},
            "target_acos": {"type": "number", "description": "目标 ACOS，如 0.3"},
            "listing_text": {"type": "string", "description": "可选：Listing 标题/五点/A+ 文本，用于检查赢家词是否覆盖"},
            "min_clicks_no_order": {"type": "integer", "description": "零单浪费词最小点击数，默认 12"},
            "top_n": {"type": "integer", "description": "每组最多返回条数，默认 8"}},
            "required": ["source"]}}},
    {"type": "function", "function": {
        "name": "propose_actions",
        "description": "基于巡检明细提取否词和调价建议。计划模式仅预览，获准主线检查历史护栏后加入本地待审队列。",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "execute_actions",
        "description": "执行上一步提出的动作。每个写动作都会弹出人工审批（预览+确认），未经确认不会写。默认 dry-run。",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "rollback",
        "description": "回滚一条审计记录的写操作。",
        "parameters": {"type": "object", "properties": {
            "audit_id": {"type": "string"}}, "required": ["audit_id"]}}},
    {"type": "function", "function": {
        "name": "remember",
        "description": "把一条值得长期记住的运营要点写入记忆(可按 ASIN 归档)。",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"}, "asin": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "knowledge_search",
        "description": "搜索 Cortex 内置亚马逊知识库（官方摘要/规则卡/社区经验模板）。广告、Listing、预算、否词、关键词生命周期问题优先调用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "skill_search",
        "description": "搜索 Cortex 内置/用户 Skill（可复用运营流程）。复杂运营任务、周报、否词、预算、Listing、新品启动等优先调用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "run_listing_audit",
        "description": "Listing 转化诊断：把广告搜索词/Review/价格信号映射到标题、五点、A+ 承接缺口。不要替代真实图片审核。",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "bullets": {"type": "string"},
            "aplus": {"type": "string"},
            "search_terms": {"type": "array", "items": {"type": "string"}},
            "reviews": {"type": "string"},
            "price": {"type": "number"},
            "rating": {"type": "number"},
            "review_count": {"type": "integer"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "run_review_audit",
        "description": "Review/Q&A/Offer 归因：判断差评、评分、评论数、价格/coupon 是否导致广告低转化，避免误否相关词。",
        "parameters": {"type": "object", "properties": {
            "reviews": {"type": "string"},
            "qa": {"type": "string"},
            "rating": {"type": "number"},
            "review_count": {"type": "integer"},
            "price": {"type": "number"},
            "coupon": {"type": "string"},
            "competitor_price": {"type": "number"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "run_offer_audit",
        "description": "Offer/库存/利润诊断：根据售价、竞品价、毛利率、目标ACOS、库存天数、coupon、广告花费销售判断能否放量。",
        "parameters": {"type": "object", "properties": {
            "price": {"type": "number"},
            "competitor_price": {"type": "number"},
            "margin_rate": {"type": "number"},
            "target_acos": {"type": "number"},
            "inventory_days": {"type": "number"},
            "coupon": {"type": "string"},
            "spend": {"type": "number"},
            "sales": {"type": "number"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "run_competitor_audit",
        "description": "竞品/类目关键词诊断：识别竞品词、ASIN串号词、保护词、类目扩展和核心词缺口。",
        "parameters": {"type": "object", "properties": {
            "own_terms": {"type": "array", "items": {"type": "string"}},
            "search_terms": {"type": "array", "items": {"type": "string"}},
            "competitor_terms": {"type": "array", "items": {"type": "string"}},
            "category_terms": {"type": "array", "items": {"type": "string"}},
            "protected_terms": {"type": "array", "items": {"type": "string"}}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "run_image_audit",
        "description": "图片资产本地诊断：扫描 Listing 图片尺寸/比例/命名/缺图风险，并生成多模态大模型审核提示。",
        "parameters": {"type": "object", "properties": {
            "paths": {"type": "array", "items": {"type": "string"}},
            "product_context": {"type": "string"},
            "include_prompt": {"type": "boolean"}},
            "required": ["paths"]}}},
    {"type": "function", "function": {
        "name": "run_image_ocr",
        "description": "图片 OCR：使用本机 tesseract 识别图片文字；未安装时给出可操作提示。",
        "parameters": {"type": "object", "properties": {
            "paths": {"type": "array", "items": {"type": "string"}},
            "lang": {"type": "string", "description": "tesseract 语言，如 eng/chi_sim/eng+chi_sim"}},
            "required": ["paths"]}}},
    {"type": "function", "function": {
        "name": "recall",
        "description": "跨会话统一回忆：一次查遍分类记忆、历史记录（巡检/决策/对话），"
                       "并列出相关的知识卡与 Skill 指针。想不起来「上次怎么处理的」就用它。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "memory_write",
        "description": ("把一件值得长期记住的事写成一条**分类记忆文件**（一事一文件）。"
                        "只记：用户的问题/指令要点、关键过程、最终结论——不要把整段对话抄进去。"
                        "四种操作：add 新建（会自动查重，撞上相近记忆会让你改用 update）；"
                        "update 覆盖同名记忆的正文（事实变了、有新结论就更新，别新建第二条）；"
                        "delete 删掉已被推翻的记忆；noop 表示本次没有值得沉淀的东西。"
                        "默认合并优先于新建——同一件事分裂成多条会让记忆越用越碎。"
                        f"分类：{'; '.join(f'{k}={v}' for k, v in memory_store.CATEGORIES.items())}"),
        "parameters": {"type": "object", "properties": {
            "operation": {"type": "string", "enum": ["add", "update", "delete", "noop"]},
            "name": {"type": "string", "description": "记忆名，要让人能开口叫出来，如「领星广告方法论」"},
            "content": {"type": "string", "description": "记忆正文：问题/指令、关键过程、结论"},
            "category": {"type": "string", "enum": list(memory_store.CATEGORIES)},
            "description": {"type": "string", "description": "一句话描述，会进索引层供日后判断相关性"},
            "keywords": {"type": "string", "description": "逗号分隔的关键词，帮助日后检索"},
            "links": {"type": "string", "description": "关联的其它记忆名，写成 [[名字]] 形式"},
            "scope": {"type": "string",
                      "description": "作用域：这条只对某个店铺/ASIN 成立时填，如 store:US主店 或 asin:B08XXX。"
                                     "全局适用就留空。填错会让别的店铺读到不该用的规则。"},
            "valid_from": {"type": "string", "description": "事实生效日期 YYYY-MM-DD，如「双十一起改成…」"},
            "valid_until": {"type": "string",
                            "description": "事实失效日期 YYYY-MM-DD。**已知是临时的就一定要填**"
                                           "（如旺季阈值、促销期规则），到期自动不再进检索，"
                                           "省得日后拿过期规则误导决策"}},
            "required": ["operation"]}}},
    {"type": "function", "function": {
        "name": "memory_search",
        "description": "在分类记忆里检索相关条目，返回名字/描述/正文。你的上下文里已有记忆索引目录，"
                       "先看目录判断哪条相关，需要正文时用这个或 memory_read 取。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "memory_read",
        "description": "按名字读取一条分类记忆的完整正文。",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "category": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "core_memory_view",
        "description": "查看核心记忆块的当前内容。核心记忆每轮都在你的上下文里，改之前先看一眼，"
                       "避免重复写入或改错位置。",
        "parameters": {"type": "object", "properties": {
            "block": {"type": "string", "enum": ["user", "agents"],
                      "description": "user=用户画像；agents=账户打法与边界"}},
            "required": ["block"]}}},
    {"type": "function", "function": {
        "name": "core_memory_edit",
        "description": ("更新核心记忆——**关于用户本人或长期打法的事实**，写进去以后每轮常驻你的上下文，"
                        "不需要检索就一直知道。什么时候用：用户表达了长期偏好('以后都用中文汇报')、"
                        "定下了长期规则('品牌词永远不否')、纠正了你的做法、或透露了稳定的身份/目标信息。"
                        "什么时候**不要**用：一次性的任务细节、某个 ASIN 的具体数据、会过期的临时状态——"
                        "那些用 remember 写进普通记忆即可。"
                        f"块：{'; '.join(k + '=' + v[1] for k, v in memory_core.BLOCKS.items())}"),
        "parameters": {"type": "object", "properties": {
            "block": {"type": "string", "enum": ["user", "agents"]},
            "operation": {"type": "string", "enum": ["append", "replace", "remove"],
                          "description": "append=追加一条；replace=把 old 精确换成 content；remove=删掉含 old 的行"},
            "content": {"type": "string", "description": "append/replace 的新内容"},
            "old": {"type": "string", "description": "replace/remove 的原文，必须唯一命中"}},
            "required": ["block", "operation"]}}},
    {"type": "function", "function": {
        "name": "show_image",
        "description": "把一张**已经存在的**图片文件展示给用户看。你截的图、跑出来的图表、读到的产品图，想让用户亲眼看看就用它 —— 光用文字描述用户是看不见的。在 KLIEOP 网页里会直接渲染成图（这时要把返回的 `![说明](地址)` 原样写进你的回答正文）；在终端里不渲染画面，只报路径。作图请用 image_generate，这个工具只负责展示已有文件。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "图片文件路径"},
            "caption": {"type": "string", "description": "一句话说明，会变成图的 alt 文字"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "klieop_ops_list_tools",
        "description": "仅 KLIEOP 嵌入模式可用：查工作台能做什么。**工作台几乎所有功能都能从这里调用**：经营分析、库存利润、领星广告、买家来信、市场调研、打法、Listing、作图、图片翻译、知识库、定时任务、自动化、收件箱、技能、连接状态等。用户提到任何板块的事，先用 query 搜（中文短语即可），返回带参数的能力；不带条件返回总览。别凭印象回答\"我做不到\"。",
        "parameters": {"type": "object", "properties": {
            "module": {"type": "string", "description": "可选：按板块过滤，填总览里的板块名"},
            "query": {"type": "string", "description": "要做的事，如「回复买家来信」「翻译图片」「每天定时跑」"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "klieop_ops_call_tool",
        "description": "仅 KLIEOP 嵌入模式可用：调用一个工作台能力。能不能做、要不要用户批准由 KLIEOP 判定：需要审批的会自动弹卡，直接调用即可；被拒绝就照返回的说明告诉用户，不要换办法绕。长任务会自动等到出结果。返回里有 truncated 说明只给了一部分，用 klieop_ops_read_result 看其余的再下结论；有 download/page 地址就写成链接给用户。",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "能力名，先用 klieop_ops_list_tools 搜到"},
            "arguments": {"type": "object", "description": "参数对象，只写目录里列出的参数"}},
            "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "klieop_ops_read_result",
        "description": "仅 KLIEOP 嵌入模式可用：翻页读一份被截断的大结果（传 result_id），或取一个还在后台跑的任务的结果（传 task_id）。",
        "parameters": {"type": "object", "properties": {
            "result_id": {"type": "string", "description": "truncated 里给的 result_id"},
            "path": {"type": "string", "description": "结果里的路径，如 rows 或 data.list；不填=整份"},
            "offset": {"type": "integer", "description": "从第几行（文本则第几个字符）开始"},
            "limit": {"type": "integer", "description": "最多取几行"},
            "query": {"type": "string", "description": "只要包含这段文字的行"},
            "task_id": {"type": "string", "description": "pending 时给的任务号"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "dispatch_subagent",
        "description": "派一个子 agent 做聚焦调研/探索，返回其结论摘要。除 coder 外都是只读的。用 role 选分工（默认通用调研）。子 agent 只能用只读工具、不能写、不能执行命令、不能再派子 agent、步数受限，且有自己的预算不吃主线额度。需要并行铺开多角度调研、或把一段独立的查证任务委派出去时用它，避免主线上下文被探索细节塞满。同一步里可以派多个不同角色并行。",
        "parameters": {"type": "object", "properties": {
            "task": {"type": "string", "description": "交给子 agent 的具体问题/调研目标，越聚焦越好"},
            "role": {"type": "string",
                     "enum": ["researcher", "coder", "code_explorer", "data_analyst",
                              "listing_auditor", "ads_reviewer", "knowledge_auditor"],
                     "description": "分工角色：researcher=通用调研(默认)；coder=在独立克隆里改代码跑测试，"
                                    "改动要 apply_agent_changes 合并才生效；code_explorer=在代码库里定位"
                                    "实现/调用方/影响面；data_analyst=拉取并解读账户广告数据；"
                                    "listing_auditor=Listing/评论/图片审核；ads_reviewer=复核广告动作"
                                    "(数据够不够、护栏有没有越)；knowledge_auditor=核对事实来源与适用范围。"
                                    "用户在 ~/.cortex/agents/*.md 里自定义的角色名也可以填。"},
            "max_steps": {"type": "integer", "description": "子 agent 工具步数上限；不填按角色默认"},
            "background": {"type": "boolean", "description": "true=后台跑，立即返回编号，跑完自动送回结论。"
                                                             "互不依赖的几件事用它同时推进"},
            "continue_id": {"type": "string", "description": "接着某个子 agent 继续问（它记得之前查到的）"},
            "check_id": {"type": "string", "description": "只看某个后台子 agent 的进度/结论，不派新的"},
            "cancel_id": {"type": "string", "description": "取消某个子 agent（停止后不再执行；重复取消幂等，不派新任务）"},
            "model": {"type": "string", "description": "换个模型跑，写法 服务商:模型名；不填跟主线一致"},
            "tools": {"type": "array", "items": {"type": "string"},
                      "description": "可选：只收窄本次子 agent 的工具名数组；空数组=不给工具，只能选当前角色与父级已授权工具"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "ask_user_question",
        "description": "方案有分叉、且不同选法会做出不同的东西时，把选项弹给用户自己选（工作台会弹一张选项卡）。"
                       "用在真正拿不准的地方：技术路线二选一、要不要动某个已有行为、范围到哪为止。"
                       "**不要**用它问那些看代码/看数据就能自己确定的事，也不要用来确认"
                       "「我可以开始了吗」。每轮最多 3 次。给每个选项写清楚选它会发生什么，"
                       "并把你自己推荐的那个标 recommended=true —— 用户 5 分钟不选就按推荐项继续，"
                       "那时收尾总结里必须说明这一项是自动定的。终端里多选会退化成单选。",
        "parameters": {"type": "object", "properties": {
            "questions": {"type": "array", "description": "1-4 个问题；每个问题 2-4 个选项",
                          "items": {"type": "object", "properties": {
                              "question": {"type": "string", "description": "完整的问句"},
                              "header": {"type": "string", "description": "≤12 字的短标签，如「投递语义」"},
                              "multi_select": {"type": "boolean", "description": "true=可多选"},
                              "options": {"type": "array", "items": {"type": "object", "properties": {
                                  "label": {"type": "string", "description": "选项名（1-6 个词）"},
                                  "description": {"type": "string", "description": "选它意味着什么、代价是什么"},
                                  "recommended": {"type": "boolean", "description": "你推荐的那一项标 true（只能标一个）"}},
                                  "required": ["label"]}}},
                              "required": ["question", "options"]}}},
            "required": ["questions"]}}},
] + tools_general.GENERAL_TOOL_SCHEMAS


def _allowed_tool_scope(ctx: ToolContext) -> Optional[frozenset[str]]:
    """内部赋的 set/frozenset 才是可信边界；None=不限（CLI）。

    绝不信 payload 自报的白名单/身份/目录/ASIN/桥 token 等构造出来的值；
    空集拒绝全部工具，非集合值也不可信（按空集拒绝）。
    """
    raw = getattr(ctx, "allowed_tools", None)
    if raw is None:
        return None
    if isinstance(raw, (set, frozenset)):
        return frozenset(x for x in raw if isinstance(x, str))
    return frozenset()


def _patrol_denial(ctx: ToolContext) -> str:
    # 巡检会落盘并记忆。只有明确可写且工具获准时才可进入任一来源。
    allowed = getattr(ctx, "allowed_tools", ())
    if allowed is not None and (
        not isinstance(allowed, (set, frozenset, list, tuple)) or "run_patrol" not in allowed
    ):
        return "这里不能用 run_patrol。请交由获准的主线处理。"
    if getattr(ctx, "plan_mode", None) is not False or getattr(ctx, "ops_readonly", None) is not False:
        return "计划模式或只读任务不能用 run_patrol。请交由获准的主线处理。"
    return ""


def _t_run_patrol(args: dict, ctx: ToolContext) -> str:
    denial = _patrol_denial(ctx)
    if denial:
        return denial
    csv = args.get("source", "")
    mcp = args.get("from_mcp", "")
    lingxing = args.get("from_lingxing", False)
    if (not isinstance(csv, str) or not isinstance(mcp, str) or not isinstance(lingxing, bool)
            or csv.isspace() or mcp.isspace()
            or any(key.startswith("from_") and key not in {"from_mcp", "from_lingxing"} for key in args)
            or sum((bool(csv), bool(mcp), lingxing)) != 1):
        return "run_patrol 需要且仅允许一种来源：source(CSV)、from_mcp 或 from_lingxing=true。"
    if lingxing:
        sid = args.get("sid")
        if type(sid) is not int or sid <= 0:
            return "run_patrol 走领星巡检需要正整数 sid（用 cortex lingxing sellers 查店铺）。"
        from . import lingxing_optimizer as opt, lingxing_report as lrep
        from .lingxing_openapi import LingXingError, is_configured
        if not is_configured():
            return "领星 OpenAPI 未配置（请先在终端 `cortex lingxing setup`）。"
        try:
            result = opt.run_store(sid, days=int(args.get("days", 30)))
        except LingXingError as e:
            return f"领星拉数失败：{e}"
        ctx.asin = f"sid:{sid}"
        ctx.lingxing_result = result   # 供 execute_actions 写入
        from . import shadow
        shadow.record(sid, result.get("candidates", []))   # 影子台账
        return lrep.render(result, color=False)
    asin = args.get("asin")
    profile = profiles.resolve(asin=asin or ctx.asin)
    site = args.get("site") or profile.get("site") or "US"
    if mcp:
        from .mcp_source import fetch_to_csv
        from .mcp_client import MCPError
        if not asin:
            return "错误：用 MCP 拉数需要 asin。"
        try:
            csv = fetch_to_csv(mcp, asin, site, days=int(args.get("days", 30)))
        except MCPError as e:
            return f"MCP 拉数失败：{e}"
    if not csv:
        return "错误：需要 source(CSV) 或 from_mcp。"
    try:
        target_acos = args.get("target_acos")
        if target_acos is None:
            target_acos = profile.get("target_acos")
        res = patrol_mod.patrol(csv, asin=asin, site=site, target_acos=target_acos, use_llm=False)
    except RuleEngineError as e:
        return f"规则引擎错误：{e}"
    ctx.last_report = res["text"]
    ro = res["rule_output"]
    ctx.last_detail_csv = ro.get("files", {}).get("details_csv", "")
    s = ro.get("summary", {})
    ctx.asin = s.get("asin") or asin or ""
    return (f"巡检完成 ASIN={s.get('asin')}。否词候选 {s.get('negative_candidate_count')}，"
            f"放量 {s.get('scale_up_count')}，控bid {s.get('reduce_bid_count')}。"
            f"报告已生成（{res['md_path']}）。可调用 propose_actions 看可执行动作。")


def _t_run_account_diagnosis(args: dict, ctx: ToolContext) -> str:
    source = args.get("source") or ""
    if not source:
        return "错误：需要 source(CSV)。"
    profile = profiles.resolve(asin=args.get("asin") or ctx.asin)
    target_acos = args.get("target_acos")
    if target_acos is None:
        target_acos = profile.get("target_acos") or 0.3
    try:
        res = account_diagnosis.diagnose(
            source,
            target_acos=float(target_acos),
            listing_text=args.get("listing_text") or "",
            min_clicks_no_order=int(args.get("min_clicks_no_order") or 12),
            top_n=int(args.get("top_n") or 8),
        )
    except Exception as e:  # noqa: BLE001
        return f"账户诊断失败：{e}"
    return account_diagnosis.render_md(res)


def _t_propose_actions(args: dict, ctx: ToolContext) -> str:
    if ctx.cancel_check and ctx.cancel_check():
        return "提案已取消，未入队。"
    if not ctx.last_detail_csv:
        return "还没有巡检明细，请先 run_patrol。"
    profile = profiles.resolve(asin=ctx.asin)
    protected = list(ctx.protected) + list(profile.get("protected_terms") or [])
    acts = guardrails.annotate(act_mod.extract_actions(ctx.last_detail_csv, asin=ctx.asin),
                               protected_terms=protected)
    if ctx.cancel_check and ctx.cancel_check():
        return "提案已取消，未入队。"
    if ctx.plan_mode is not False:
        # 历史护栏查询会初始化数据库，超长工具返回也会落盘。
        lines = [f"只读预览：{len(acts)} 条候选，未入队。授权后再核对历史否决和稳定期。"]
        for a in acts:
            lines.append(f"  {a.summary()} — {a.block_reason if a.blocked else '待复核'}")
        preview = "\n".join(lines)
        if len(preview) > _RESULT_HARD_MAX:
            return preview[:_RESULT_HARD_MAX - 1] + "…"
        return preview
    acts = memory.annotate(acts, ctx.asin)
    if ctx.cancel_check and ctx.cancel_check():
        return "提案已取消，未入队。"
    queued = action_queue.enqueue_actions(acts, source=ctx.last_detail_csv, origin="chat")
    ctx.actions = acts
    ex = [a for a in acts if a.executable]
    bl = [a for a in acts if a.blocked]
    lines = [f"可执行 {len(ex)} 个，护栏拦截 {len(bl)} 个；新入队 {len(queued)} 个："]
    for a in ex:
        lines.append(f"  ✓ {a.summary()}（{a.term_category},{a.confidence}）")
    for a in bl:
        lines.append(f"  ✗ {a.summary()} — {a.block_reason}")
    lines.append("如需执行，调用 execute_actions（会逐条弹人工审批）。")
    return "\n".join(lines)


def _t_execute_lingxing(ctx: ToolContext) -> str:
    """领星候选：逐条人工审批 → 写入（默认 dry-run；真写需 operate 开关）。"""
    from . import lingxing_write as lw, shadow
    if shadow.shadow_mode():
        return "影子模式开：只记不写。建议已入台账，用 `cortex shadow report` 看若照做的收益；关掉用 `cortex shadow off`。"
    writable = []
    for c in ctx.lingxing_result.get("candidates", []):
        if c.get("blocked"):
            continue
        intent = lw.candidate_to_intent(c)
        if intent and intent.get("sid") is not None:
            writable.append(intent)
    if not writable:
        return "没有可写入的候选（收割为建议项、被拦截项不写）。"
    live = lw.operate_active()
    results = [f"可写 {len(writable)} 个；operate 开关：{'开（真实写入）' if live else '关（dry-run）'}。"]
    for intent in writable:
        decision = permission.request_intent(intent, lw.preview(intent), ctx.perm)
        if decision == permission.ABORT:
            results.append("用户终止。")
            break
        if decision == permission.DENY:
            memory.record_decision(f"sid:{intent.get('sid')}",
                                   intent.get("keyword_text") or str(intent.get("target_name")),
                                   lw._kind_for_memory(intent["op_type"]), "reject")
            results.append(f"跳过：{lw.preview(intent)}")
            continue
        r = lw.execute(intent, dry_run=not live)
        if live and r.get("ok"):
            ctx.executed_writes = True   # 真下过写指令 → 收尾前必须走一次自查门禁
        results.append(("✓ " if r["ok"] else "✗ ") + r["detail"])
    if not live:
        results.append("（dry-run 预览；真写需在终端 `cortex lingxing operate on`。）")
    return "\n".join(results)


def _t_execute_actions(args: dict, ctx: ToolContext) -> str:
    if ctx.plan_mode:
        return "当前为计划模式（只读）：不执行写入。请先给用户行动计划，待 /approve 批准后再执行。"
    if ctx.lingxing_result:
        return _t_execute_lingxing(ctx)
    ex = [a for a in ctx.actions if a.executable]
    if not ex:
        return "没有可执行动作（先 propose_actions）。"
    if ctx.execute and not ctx.from_mcp:
        return "真实执行需要配置 from_mcp（含 writeActions）。当前可先 dry-run。"
    results = []
    for a in ex:
        decision = permission.request(a, ctx.perm)   # ← 人工审批，LLM 不能绕过
        if decision == permission.ABORT:
            results.append("用户终止。")
            break
        if decision == permission.DENY:
            memory.record_decision(ctx.asin, a.search_term, a.kind, "reject")
            results.append(f"跳过：{a.summary()}")
            continue
        memory.record_decision(ctx.asin, a.search_term, a.kind, "approve")
        r = executor.execute(a, ctx.from_mcp or "", dry_run=not ctx.execute)
        if ctx.execute and r.get("ok"):
            ctx.executed_writes = True   # 真下过写指令 → 收尾前必须走一次自查门禁
        results.append(("✓ " if r["ok"] else "✗ ") + r["detail"])
    return "\n".join(results) if results else "无操作。"


def _t_remember(args: dict, ctx: ToolContext) -> str:
    return memory.remember(args.get("text", ""), args.get("asin") or ctx.asin)


# 同一轮里记忆写入连续失败几次就停手。
#
# **记忆是副作用，副作用失败绝不能吃掉用户的回答。** 没有这道闸的话，
# 一次查重冲突或超上限会让模型反复重试同一个写入，把这一轮的工具预算耗光，
# 用户等了半天什么都没等到——而它本来只是想顺手记一笔。
MEMORY_WRITE_FAIL_LIMIT = 3

_MEMORY_CIRCUIT_MSG = (
    "记忆写入在这一轮已经连续失败 {n} 次。**别再重试了**——先把回答给用户，"
    "这条以后再存。"
)


def _memory_write_outcome(ctx: ToolContext, ok: bool, message: str) -> str:
    """记一次记忆写入的成败，必要时熔断。返回给模型看的文本。"""
    turn = str(getattr(ctx, "turn_id", "") or "")
    prev_turn, n = getattr(ctx, "memory_write_fails", ("", 0)) or ("", 0)
    n = int(n) if prev_turn == turn else 0        # 换轮归零
    if ok:
        ctx.memory_write_fails = (turn, 0)        # 成功即清零：熔断数的是**连续**失败
        return message
    n += 1
    ctx.memory_write_fails = (turn, n)
    if n >= MEMORY_WRITE_FAIL_LIMIT:
        return _MEMORY_CIRCUIT_MSG.format(n=n)
    return message


def _t_memory_write(args: dict, ctx: ToolContext) -> str:
    res = memory_store.apply(
        (args.get("operation") or "").strip(),
        name=args.get("name") or "",
        content=args.get("content") or "",
        category=args.get("category") or "",
        description=args.get("description") or "",
        keywords=args.get("keywords") or "",
        links=args.get("links") or "",
        scope=args.get("scope") or "",
        valid_from=args.get("valid_from") or "",
        valid_until=args.get("valid_until") or "",
    )
    return _memory_write_outcome(ctx, bool(res.get("ok")), res.get("message", ""))


def _t_memory_search(args: dict, ctx: ToolContext) -> str:
    hits = memory_store.search(args.get("query", ""), limit=int(args.get("limit") or 8))
    if not hits:
        return "（分类记忆里没有相关条目）"
    # 联想：把命中记忆显式链接到的那几条一并带出来（限 1 跳、限条数）。
    # 这些是作者写下的"这两件事相关"，往往正是回答问题真正需要的那一半。
    linked = memory_store.expand_linked([memory_store.get(h["name"], h["category"]) for h in hits])
    extra = [e.to_dict() for e in linked[len(hits):]]
    out = []
    for h in hits + extra:
        # 正文截断：检索结果是给模型判断"要不要细看"的，要全文用 memory_read
        body = h["body"].strip()
        if len(body) > 800:
            body = body[:800] + f"\n…（正文共 {len(h['body'])} 字，用 memory_read 取全文）"
        tag = f"（相关度 {h['score']}）" if h.get("score") else "（关联带出）"
        note = " ⚠推断" if h.get("confidence", 1.0) < memory_store.UNCERTAIN_BELOW else ""
        out.append(f"### [{h['category']}/{h['name']}]{tag}{note}\n"
                   f"{h['description']}\n{body}")
    return "\n\n".join(out)


def _t_memory_read(args: dict, ctx: ToolContext) -> str:
    e = memory_store.get(args.get("name", ""), args.get("category") or "")
    if not e:
        return f"没有找到名为 {args.get('name')!r} 的记忆。用 memory_search 查一下确切名字。"
    return f"### [{e.category}/{e.name}]\n{e.description}\n\n{e.body}"


def _t_core_memory_view(args: dict, ctx: ToolContext) -> str:
    block = (args.get("block") or "").strip()
    if block not in memory_core.BLOCKS:
        return f"未知的记忆块 {block!r}，可选：{', '.join(memory_core.BLOCKS)}"
    text = memory_core.view(block)
    if not text.strip():
        return f"{memory_core.BLOCKS[block][0]} 目前是空的。"
    return text


def _t_core_memory_edit(args: dict, ctx: ToolContext) -> str:
    res = memory_core.edit(
        (args.get("block") or "").strip(),
        (args.get("operation") or "").strip(),
        args.get("content") or "",
        args.get("old") or "",
    )
    # 漂移拒绝**不计入熔断**：那是"你该重新 view 一遍再写"，正是我们希望模型去做的事，
    # 把它算成失败会让第三次重试被熔断掉，反而拦住了正确的补救动作。
    if res.get("drift"):
        return res.get("message", "")
    return _memory_write_outcome(ctx, bool(res.get("ok")), res.get("message", ""))



def _is_readonly_subtask(ctx: ToolContext) -> bool:
    return getattr(ctx, "tool_scope", None) is not None


def _guard_readonly_paths(name: str, args: dict, ctx: ToolContext) -> tuple[dict, str]:
    """只读子任务有声明根时校验路径参数，返回新 args 与错误信息。"""
    if not _is_readonly_subtask(ctx):
        return args, ""
    if name in ("read_file", "list_dir"):
        field, kind = "path", "path"
    elif name == "run_account_diagnosis":
        field, kind = "source", "path"
    elif name in ("run_image_audit", "run_image_ocr"):
        field, kind = "paths", "paths"
    else:
        return args, ""
    if not isinstance(args, dict):
        return {}, f"这里不能用 {name} 访问该路径：参数格式无效。"
    declared = getattr(ctx, "workspace_declared", None)
    if not declared or (isinstance(declared, str) and not declared.strip()):
        if getattr(ctx, "legacy_allow_undeclared_root", False):
            return args, ""
        return {}, f"这里不能用 {name} 访问该路径：未声明工作区根。"
    try:
        root = Path(declared).expanduser().resolve()
    except Exception:
        return args, f"这里不能用 {name} 访问该路径：工作区根无效。"
    out = dict(args)
    if kind == "paths":
        raw_items = out.get(field)
        if not isinstance(raw_items, (list, tuple)) or not raw_items:
            return args, f"这里不能用 {name} 访问该路径：paths 必须是非空路径列表。"
        raw_items = list(raw_items)
    else:
        if name == "list_dir" and field not in out:
            out[field] = "."
        raw_items = [out.get(field)]
    checked: list[str] = []
    for raw in raw_items:
        if not isinstance(raw, str) or not raw.strip():
            return args, f"这里不能用 {name} 访问该路径：路径参数无效。"
        try:
            path = Path(tools_general._ws_path(ctx, raw)).resolve()
            if not path.is_relative_to(root) or not path.exists():
                return args, f"这里不能用 {name} 访问该路径：路径不存在或越界。"
            if name == "list_dir":
                if not path.is_dir():
                    return args, f"这里不能用 {name} 访问该路径：目录无效。"
            elif name in ("read_file", "run_account_diagnosis", "run_image_audit", "run_image_ocr"):
                if not path.is_file():
                    return args, f"这里不能用 {name} 访问该路径：需要文件路径。"
            if not policy.check_path(path, "read")[0]:
                return args, f"这里不能用 {name} 访问该路径：路径未授权。"
        except Exception:
            return args, f"这里不能用 {name} 访问该路径：路径校验失败。"
        checked.append(str(path))
    out[field] = checked if kind == "paths" else checked[0]
    return out, ""


def _t_knowledge_search(args: dict, ctx: ToolContext) -> str:
    query = str(args.get("query") or "")
    limit = int(args.get("limit") or 5)
    if _is_readonly_subtask(ctx):
        evidence = knowledge.evidence_context(query, limit=limit, read_only=True)
    else:
        evidence = knowledge.evidence_context(query, limit=limit)
    merged, text = knowledge.merge_citations(
        list(ctx.knowledge_citations or []),
        list(evidence.get("citations") or []),
        str(evidence.get("text") or ""),
    )
    ctx.knowledge_citations = merged
    ctx.knowledge_retrieval_expected = bool(evidence.get("should_retrieve"))
    ctx.knowledge_risk = str(evidence.get("risk") or "none")
    ctx.knowledge_query = query
    return text or "（该问题未触发亚马逊知识检索）"


def _t_skill_search(args: dict, ctx: ToolContext) -> str:
    limit = int(args.get("limit") or 5)
    if _is_readonly_subtask(ctx):
        return skills.render_search(args.get("query", ""), limit=limit, read_only=True)
    return skills.render_search(args.get("query", ""), limit=limit)


def _t_run_listing_audit(args: dict, ctx: ToolContext) -> str:
    result = listing_audit.audit(
        title=args.get("title", ""),
        bullets=args.get("bullets", ""),
        aplus=args.get("aplus", ""),
        search_terms=args.get("search_terms") or [],
        reviews=args.get("reviews", ""),
        price=args.get("price"),
        rating=args.get("rating"),
        review_count=args.get("review_count"),
    )
    return listing_audit.render(result)


def _t_run_review_audit(args: dict, ctx: ToolContext) -> str:
    result = review_audit.audit(
        reviews=args.get("reviews", ""),
        qa=args.get("qa", ""),
        rating=args.get("rating"),
        review_count=args.get("review_count"),
        price=args.get("price"),
        coupon=args.get("coupon", ""),
        competitor_price=args.get("competitor_price"),
    )
    return review_audit.render(result)


def _t_run_offer_audit(args: dict, ctx: ToolContext) -> str:
    result = offer_audit.audit(
        price=args.get("price"),
        competitor_price=args.get("competitor_price"),
        margin_rate=args.get("margin_rate"),
        target_acos=args.get("target_acos"),
        inventory_days=args.get("inventory_days"),
        coupon=args.get("coupon", ""),
        spend=args.get("spend"),
        sales=args.get("sales"),
    )
    return offer_audit.render(result)


def _t_run_competitor_audit(args: dict, ctx: ToolContext) -> str:
    profile = profiles.resolve(asin=ctx.asin)
    result = competitor_audit.audit(
        own_terms=args.get("own_terms") or profile.get("core_terms") or [],
        search_terms=args.get("search_terms") or [],
        competitor_terms=args.get("competitor_terms") or profile.get("competitor_terms") or [],
        category_terms=args.get("category_terms") or profile.get("core_terms") or [],
        protected_terms=args.get("protected_terms") or profile.get("protected_terms") or ctx.protected or [],
    )
    return competitor_audit.render(result)


def _t_run_image_audit(args: dict, ctx: ToolContext) -> str:
    result = image_audit.audit(args.get("paths") or [])
    text = image_audit.render(result)
    if args.get("include_prompt"):
        text += "\n## 多模态审核 Prompt\n\n" + image_audit.multimodal_prompt(
            result, product_context=args.get("product_context") or ""
        ) + "\n"
    return text


def _t_run_image_ocr(args: dict, ctx: ToolContext) -> str:
    return ocr.render(ocr.run(args.get("paths") or [], lang=args.get("lang") or "eng"))


def _t_recall(args: dict, ctx: ToolContext) -> str:
    """统一回忆：分类记忆（提炼过的）→ 情景记忆（原始片段）→ 知识/Skill 指针。

    知识卡和 Skill 只回**指针**（标题 + 取用工具），不回正文：knowledge 的正文必须经
    knowledge_search → evidence_context 走一遍，才会登记引证键；这里直接把正文吐出来，
    模型就会拿着没登记的 [K?] 键去标注结论，引证契约当场作废。指针既打通了"知道有这个"，
    又不绕过登记。
    """
    query = str(args.get("query") or "")
    blocks: list[str] = []

    # 检索本身走 memory.recall_core —— **每轮自动召回用的是同一个函数**。
    # 两条路各写一份的话早晚漂移，而漂移的那条不会有人发现，直到某天发现
    # "工具查得到、自动召回查不到"。
    # record=True：这是用户/模型主动发起的一次回忆，算作"这条记忆被用到了";
    # 自动召回那边则必须 record=False，否则每轮都跑会把遗忘打分刷成一片热门。
    core = memory.recall_core(query, limit=4, episodes=6, record=True)

    # 1) 分类记忆优先：它是提炼过的结论，比原始对话片段密度高得多
    curated = core["curated"]
    if curated:
        blocks.append("【分类记忆】（用 memory_read 取全文）\n" + "\n".join(
            f"  · [{h['category']}/{h['name']}] {h['description'] or h['body'][:60]}" for h in curated))

    # 2) 情景记忆：原始片段，用于"上次聊到的那个…"这类模糊回忆
    hits = core["episodes"]
    if hits:
        import time as _t
        blocks.append("【历史记录】\n" + "\n".join(
            f"  · {_t.strftime('%m-%d', _t.localtime(h['ts']))} {h['text'][:160]}" for h in hits))

    # 3) 知识 / Skill：只给指针
    try:
        cards = knowledge.search(query, limit=3)
        if cards:
            blocks.append("【相关知识卡】（要用作依据必须调 knowledge_search 取，才有引证键）\n"
                          + "\n".join(f"  · {c['title']}（{c['id']}）" for c in cards))
    except Exception:  # noqa: BLE001 —— 知识库缺失不该让回忆整个失败
        pass
    try:
        # **纯词法**：这里的技能指针是要注进回答里的，和自动注入同一个风险类别。
        # 语义在小语料（几十条技能）上没有"都不像"这个答案 —— 余弦总会给出最像的那几条，
        # 于是"完全不存在的东西"也能匹配出三条技能，正是"不管问什么第一句都在匹配技能"
        # 那个老事故的语义版。想按语义找技能是 skill_search 的事，那里用户是在主动翻库。
        found = skills.search(query, limit=3, semantic=False)
        if found:
            blocks.append("【相关 Skill】（用 skill_search 取流程）\n"
                          + "\n".join(f"  · {sk.title}（{sk.id}）" for sk, _ in found))
    except Exception:  # noqa: BLE001
        pass

    return "\n\n".join(blocks) if blocks else "（记忆里没有相关记录）"


def _t_rollback(args: dict, ctx: ToolContext) -> str:
    r = executor.rollback(args.get("audit_id", ""))
    return r["detail"]


def _ops_bridge_request(ctx: ToolContext, path: str, payload: dict[str, Any], timeout: float = 80.0) -> dict[str, Any]:
    return ops_bridge.request(ctx, path, payload, timeout=timeout)


def _compact_json_text(data: dict[str, Any], limit: int = 30000) -> str:
    return ops_bridge.to_text(data, limit)


def _t_klieop_ops_list_tools(args: dict, ctx: ToolContext) -> str:
    return ops_bridge.list_tools(ctx, str(args.get("module") or ""), str(args.get("query") or ""))


def _t_klieop_ops_read_result(args: dict, ctx: ToolContext) -> str:
    return ops_bridge.read_result(ctx, args or {})


#: show_image 认得的图片魔数。**按文件头判，不看扩展名** —— 扩展名是模型说了算的。
_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"BM", "bmp"),
)


def _sniff_image_ext(head: bytes) -> str:
    for magic, ext in _IMAGE_MAGIC:
        if head.startswith(magic):
            return ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return "avif"
    return ""


def _t_show_image(args: dict, ctx: ToolContext) -> str:
    """把一张图给用户看。**两种宿主，两种结果，但只有一个工具名。**

    · 嵌进 KLIEOP（serve）→ 委托给 ops 的同名工具。图片本体不进模型：ops 读文件、
      复制进会话图库、回一个站内地址，模型把 `![](地址)` 写进正文，网页上就渲染成图。
      **权限边界也在 ops 那边**（只读已绑定目录的工作区），这边不自己开一套。
    · 终端（CLI）→ 没有浏览器可送，也没有出口可挂，所以只做一件诚实的事：确认这
      确实是一张图、把绝对路径报回去。用户在终端里看不到画面，但至少知道是哪张图 ——
      这正是用户描述的形态（"虽然在 CLI 端不会显示"）。

    **绝不往 stdout 打字**：`-p --output-format stream-json` 下 stdout 是协议通道，
    多一行就把调用方的解析打断了。要说的话一律走返回值。
    """
    raw = str(args.get("path") or "").strip()
    caption = str(args.get("caption") or "").strip()
    if not raw:
        return "错误：需要提供 path（图片文件路径）。"

    bridge = ctx.ops_bridge if isinstance(ctx.ops_bridge, dict) else {}
    if bridge.get("base_url"):
        data = _ops_bridge_request(
            ctx, "/call", {"name": "show_image",
                           "arguments": {"path": raw, "caption": caption}}, timeout=60.0)
        return _compact_json_text(data)

    # —— CLI ——
    from pathlib import Path as _P
    try:
        target = _P(raw).expanduser().resolve()
    except OSError as exc:
        return f"错误：路径解不开：{exc}"
    if not target.is_file():
        return f"错误：{target} 不是一个文件（或不存在）。"
    try:
        with open(target, "rb") as fh:
            head = fh.read(16)
        size = target.stat().st_size
    except OSError as exc:
        return f"错误：读不了这个文件：{exc}"
    ext = _sniff_image_ext(head)
    if not ext:
        return (f"错误：{target} 不是图片（按文件头判定；支持 png/jpg/gif/webp/bmp/avif）。")
    return (f"[图片] {target}（{ext}，{size} 字节）"
            + (f" —— {caption}" if caption else "")
            + "\n终端里不渲染画面，把这个路径告诉用户即可；他在网页端（KLIEOP 任务台）"
              "问同一件事时，同一个工具会把图直接显示出来。")


def _t_klieop_ops_call_tool(args: dict, ctx: ToolContext) -> str:
    name = str(args.get("name") or "").strip()
    if not name:
        return "错误：需要提供工具名 name。"
    arguments = args.get("arguments")
    if isinstance(arguments, str):                 # 有的模型把对象写成了 JSON 字符串
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError:
            return "错误：arguments 不是合法的 JSON 对象。"
    if arguments is not None and not isinstance(arguments, dict):
        return "错误：arguments 必须是对象。"
    return ops_bridge.call(ctx, name, arguments or {})


def _t_ask_user_question(args: dict, ctx: ToolContext) -> str:
    """把选项弹给用户，等他选；没人选就按推荐项继续，并记账。

    **一定会返回一份答案**：这个工具的意义是让一轮任务在分叉处不卡死，而不是
    多一个可能挂住的地方。没有通道（cron/飞书/管道）就立刻按推荐项走，一秒不等。
    """
    from . import ask as ask_mod

    try:
        questions = ask_mod.normalize(args.get("questions"))
    except ValueError as exc:
        return f"参数不对：{exc}。请修正后重试。"

    asked = int(getattr(ctx, "asked_count", 0) or 0)
    if asked >= ask_mod.MAX_ASKS_PER_TURN:
        picks = ask_mod.recommended_answers(questions)
        return ("这一轮已经问过 " + str(asked) + " 次了，不再打扰用户。"
                "按你自己推荐的选项继续：" + _format_answers(picks)
                + "\n收尾时说明这几项是你自行决定的。")
    ctx.asked_count = asked + 1

    timeout = _ask_timeout()
    out = ask_mod.resolve(questions, getattr(ctx, "ask_fn", None), timeout)
    answers = out.get("answers") or {}
    reason = str(out.get("reason") or "")
    # 记账按**问**记，不按整次调用记：一次问四问、人只点了两问，剩下两问同样是
    # "替他定的"，一样要出现在收尾说明里。
    filled = set(out.get("auto_filled") or [])
    by_text = {q["question"]: q for q in questions}
    for question in filled:
        q = by_text.get(question, {})
        ctx.auto_decisions.append({
            "question": question,
            "header": q.get("header") or "",
            "chosen": answers.get(question, ""),
            "reason": reason,
        })
    if out.get("auto"):
        why = {
            "timeout": f"用户在 {int(timeout // 60)} 分钟内没有选择",
            # 跳过是用户**主动放权**，不是没人理 —— 说成"没有选择"就是冤枉他。
            "skipped": "用户跳过了这些问题，把决定权交给你",
            "no_channel": "当前没有可以弹选项的界面（无人值守运行）",
            "error": "提问通道出错",
        }.get(reason, "没能拿到用户的选择")
        return (f"{why}，已按你标记的推荐项继续：{_format_answers(answers)}\n"
                "**最终总结里必须明确说明这几项是自动决定的、依据是什么、"
                "以及用户如果想改该怎么改。**")
    if filled:
        picked = {k: v for k, v in answers.items() if k not in filled}
        return ("用户选择：" + _format_answers(picked)
                + "\n其余几问他没选，已按推荐项继续："
                + _format_answers({k: answers[k] for k in filled if k in answers})
                + "\n**最终总结里要说明后面这几项是自动定的。**")
    return "用户选择：" + _format_answers(answers)


def _format_answers(answers: dict) -> str:
    return "；".join(f"「{q}」→ {a}" for q, a in answers.items()) or "（无）"


def _ask_timeout() -> float:
    from . import ask as ask_mod, config as cfg_mod
    try:
        val = float(cfg_mod.get_setting("ask_timeout_seconds", 0) or 0)
    except (TypeError, ValueError):
        val = 0.0
    return val if val > 0 else ask_mod.DEFAULT_ASK_TIMEOUT


_DISPATCH = {
    "ask_user_question": _t_ask_user_question,
    "run_patrol": _t_run_patrol,
    "run_account_diagnosis": _t_run_account_diagnosis,
    "propose_actions": _t_propose_actions,
    "execute_actions": _t_execute_actions,
    "rollback": _t_rollback,
    "remember": _t_remember,
    "memory_write": _t_memory_write,
    "memory_search": _t_memory_search,
    "memory_read": _t_memory_read,
    "core_memory_view": _t_core_memory_view,
    "core_memory_edit": _t_core_memory_edit,
    "knowledge_search": _t_knowledge_search,
    "skill_search": _t_skill_search,
    "run_listing_audit": _t_run_listing_audit,
    "run_review_audit": _t_run_review_audit,
    "run_offer_audit": _t_run_offer_audit,
    "run_competitor_audit": _t_run_competitor_audit,
    "run_image_audit": _t_run_image_audit,
    "run_image_ocr": _t_run_image_ocr,
    "recall": _t_recall,
    "show_image": _t_show_image,
    "klieop_ops_list_tools": _t_klieop_ops_list_tools,
    "klieop_ops_call_tool": _t_klieop_ops_call_tool,
    "klieop_ops_read_result": _t_klieop_ops_read_result,
    "tool_search": lambda a, c: tool_deferral.search(a, c),
    "run_script": lambda a, c: script_tool.run(a, c),
    "apply_agent_changes": lambda a, c: coder_agent.apply(a, c),
    **tools_general.GENERAL_DISPATCH,
}


# 可安全并行的只读工具：纯文件系统/网络读，不弹审批、不写共享状态（DB/索引文件）。
# 故意保守：DB 检索（knowledge/skill/recall）和会写索引文件的 code_search/symbols/impact
# 不在此列，避免 SQLite 跨线程或索引文件写竞争。
PARALLEL_SAFE = {"read_file", "list_dir", "web_fetch", "web_search", "web_images", "grep", "glob",
                 "code_search", "code_symbols", "bash_output",
                 # 纯读：查目录、翻存档结果。klieop_ops_call_tool 不在此列 —— 它可能弹审批，
                 # 几个线程同时弹卡会说不清用户批的是哪一张。
                 "klieop_ops_list_tools", "klieop_ops_read_result",
                 # 子 agent 只读且各自独立 sub_ctx/messages/PermissionState，可并行 fan-out。
                 # 前提：provider 实例无共享可变状态（openai_compat/anthropic/gemini 均为
                 # 每次调用独立请求）；若未来接入带会话状态的 provider 需复查。
                 "dispatch_subagent"}


@dataclass
class ToolResult:
    ok: bool
    text: str
    error: str = ""   # 完整 traceback，仅用于 trace/调试，不回灌给模型
    data: Optional[dict] = None   # 私有结构化回执（仅宿主自验执行使用）


#: 统一的兜底上限。各工具有自己的截断，这里防的是漏网的（新工具、第三方 MCP）。
_RESULT_HARD_MAX = 40000


def _fit_result(text: Any, ctx: ToolContext) -> str:
    """超长结果落盘；只读子任务只截断，不落盘。"""
    text = text if isinstance(text, str) else str(text)
    if len(text) <= _RESULT_HARD_MAX:
        return text
    if _is_readonly_subtask(ctx):
        tail = "全文太长，请缩小范围再取。"
        return text[:_RESULT_HARD_MAX // 2] + f"\n…（结果共 {len(text)} 字，以上是开头。{tail}）"
    path = tools_general._spill_output(ctx, text)
    tail = f"全文已存：{path}，用 read_file 的 offset/limit 接着读。" if path else "全文太长，请缩小范围再取。"
    return text[:_RESULT_HARD_MAX // 2] + f"\n…（结果共 {len(text)} 字，以上是开头。{tail}）"


def _step_identity_ok(ctx: ToolContext) -> bool:
    if getattr(ctx, "step_mode", False) is not True:
        return False
    if getattr(ctx, "step_authorized", False) is not True:
        return False
    scope = getattr(ctx, "step_scope", "")
    if not _step_nonempty_str(scope) or scope != getattr(ctx, "authorized_scope", ""):
        return False
    if getattr(ctx, "step_marketplace", "") != "DE":
        return False
    if not _step_nonempty_str(getattr(ctx, "step_sku", "")):
        return False
    return _step_nonempty_str(getattr(ctx, "step_auth_version", ""))


def _step_delegation_clean(value: Any, limit: int = 160) -> Any:
    scalar = _step_scalar(value)
    if scalar is None or isinstance(scalar, bool):
        return None
    if not isinstance(scalar, str):
        return scalar
    text = "".join(ch if ch.isprintable() else " " for ch in scalar.replace("\x00", " "))
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _step_delegation_ident(value: Any) -> Any:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if len(value) > 160 or any(not ch.isprintable() for ch in value):
        return None
    return value


def _step_delegation_scope_ok(ctx: ToolContext, tool_name: str) -> bool:
    tool_scope = getattr(ctx, "tool_scope", None)
    if tool_scope is not None and not isinstance(tool_scope, (set, frozenset)):
        return False
    try:
        result = tool_deferral.restricted_scope(ctx)
    except Exception:
        return False
    if not isinstance(result, tuple) or len(result) != 2:
        return False
    restricted, error = result
    if error:
        return False
    if restricted is not None and not isinstance(restricted, (set, frozenset)):
        return False
    if tool_scope is not None and tool_name not in tool_scope:
        return False
    if restricted is not None and tool_name not in restricted:
        return False
    return True


def _step_delegation_authorized(ctx: ToolContext, duty: str, tool_name: str) -> bool:
    if not _step_identity_ok(ctx):
        return False
    if getattr(ctx, "step_use_tools", None) is not True:
        return False
    for attr in ("step_roles", "step_selected", "step_needs", "step_catalog_duties"):
        group = getattr(ctx, attr, None)
        if not isinstance(group, (set, frozenset)) or duty not in group:
            return False
    mounted = getattr(ctx, "step_mounted", None)
    allowed = getattr(ctx, "allowed_tools", None)
    if (not isinstance(mounted, (set, frozenset)) or tool_name not in mounted
            or not isinstance(allowed, (set, frozenset)) or tool_name not in allowed):
        return False
    return _step_delegation_scope_ok(ctx, tool_name)


def _step_delegation_state(ctx: ToolContext, duty: str) -> dict:
    from copy import deepcopy
    sources = getattr(ctx, "step_sources", None)
    delegations = getattr(ctx, "step_delegations", None)
    return deepcopy({
        "session_id": getattr(ctx, "session_id", None),
        "turn_id": getattr(ctx, "turn_id", None),
        "task_id": getattr(ctx, "task_id", None),
        "step_mode": getattr(ctx, "step_mode", None),
        "step_authorized": getattr(ctx, "step_authorized", None),
        "step_scope": getattr(ctx, "step_scope", None),
        "authorized_scope": getattr(ctx, "authorized_scope", None),
        "step_marketplace": getattr(ctx, "step_marketplace", None),
        "step_sku": getattr(ctx, "step_sku", None),
        "step_auth_version": getattr(ctx, "step_auth_version", None),
        "step_use_tools": getattr(ctx, "step_use_tools", None),
        "step_roles": getattr(ctx, "step_roles", None),
        "step_selected": getattr(ctx, "step_selected", None),
        "step_needs": getattr(ctx, "step_needs", None),
        "step_catalog_duties": getattr(ctx, "step_catalog_duties", None),
        "step_mounted": getattr(ctx, "step_mounted", None),
        "allowed_tools": getattr(ctx, "allowed_tools", None),
        "tool_scope": getattr(ctx, "tool_scope", None),
        "source": sources.get(duty) if isinstance(sources, dict) else None,
        "delegation": delegations.get(duty) if isinstance(delegations, dict) else None,
    })


def _step_delegation_usage(value: Any) -> dict:
    usage = value.get("usage") if isinstance(value, dict) else getattr(value, "usage", None)
    return usage if isinstance(usage, dict) else {}


def _step_delegation_budget_ok(ctx: ToolContext, budget: Any) -> bool:
    from . import bg_agents
    try:
        if not bg_agents.is_turn_budget(budget):
            return False
        if bg_agents.parent_cancelled(ctx) or bg_agents.parent_budget_blocked(ctx):
            return False
        return True
    except Exception:
        return False


def _t_step_lookup(duty: str, args: dict, ctx: ToolContext) -> str:
    spec = STEP_CAPABILITY_SPECS[duty]
    if not _step_identity_ok(ctx):
        return "当前步骤未授权，不能读取。"
    if args is not None and (not isinstance(args, dict) or bool(args)):
        return f"{spec['tool']} 不接受任何参数。"
    mounted = getattr(ctx, "step_mounted", frozenset())
    allowed = getattr(ctx, "allowed_tools", None)
    if (not isinstance(mounted, (set, frozenset)) or spec["tool"] not in mounted
            or not isinstance(allowed, (set, frozenset)) or spec["tool"] not in allowed):
        return "当前步骤未挂载该能力。"
    sources = getattr(ctx, "step_sources", None)
    item = sources.get(duty) if isinstance(sources, dict) else None
    if not isinstance(item, dict):
        return "当前步骤没有可用来源。"
    if not all(_step_nonempty_str(item.get(key)) for key in ("source", "version", "window", "ref")):
        return "当前步骤没有可用来源。"
    status = item.get("status")
    if status not in ("ok", "empty", "failed", "unqueried"):
        return "当前步骤没有可用来源。"
    lines = [
        f"source: {item['source']}",
        f"window: {item['window']}",
        f"version: {item['version']}",
        f"ref: {item['ref']}",
        f"SKU: {getattr(ctx, 'step_sku', '')}",
        f"status: {status}",
    ]
    if status != "ok":
        labels = {"empty": "零命中", "failed": "查询失败", "unqueried": "未查询"}
        lines[-1] = f"status: {status}（{labels[status]}）"
        return "\n".join(lines)
    fields = item.get("fields")
    if not isinstance(fields, dict):
        fields = {}
    keys = list(spec["fields"])
    if duty == "finance":
        keys.append("estimate")
    missing = object()
    delegations = getattr(ctx, "step_delegations", missing)
    if delegations is missing:
        delegations = {}
    if not isinstance(delegations, dict):
        return "当前步骤委派配置无效，已拒绝。"
    delegation = None
    role = None
    if delegations:
        from . import subagents
        for key, config in delegations.items():
            if (not isinstance(key, str)
                    or key not in STEP_CAPABILITY_SPECS):
                return "当前步骤委派配置无效，已拒绝。"
            if not isinstance(config, dict) or set(config) != {"role", "max_steps"}:
                return "当前步骤委派配置无效，已拒绝。"
            steps = config.get("max_steps")
            selected_role = subagents._select_step_operator_role(config.get("role"))
            if (selected_role is None or isinstance(steps, bool)
                    or not isinstance(steps, int) or steps != 1):
                return "当前步骤委派配置无效，已拒绝。"
            if key == duty:
                delegation = config
                role = selected_role
    if delegation is None:
        for key in keys:
            lines.append(f"{key}: {_step_display(fields.get(key, '未知'))}")
        return "\n".join(lines)
    from . import agent_loop
    source = _step_delegation_ident(item.get("source"))
    window = _step_delegation_ident(item.get("window"))
    version = _step_delegation_ident(item.get("version"))
    ref = _step_delegation_ident(item.get("ref"))
    sku = _step_delegation_ident(getattr(ctx, "step_sku", ""))
    if (source is None or window is None or version is None
            or ref is None or sku is None):
        return "当前步骤来源标识无效，已拒绝。"
    if role is None or not _step_delegation_authorized(ctx, duty, spec["tool"]):
        return "当前步骤未授权，不能读取。"
    budget = getattr(ctx, "turn_budget", None)
    if not _step_delegation_budget_ok(ctx, budget):
        return "当前步骤已取消或额度不足，不能委派。"
    provider = getattr(ctx, "provider", None)
    chat = getattr(provider, "chat", None)
    if not callable(chat):
        return "当前步骤没有可用模型。"
    evidence_fields = {}
    for key in keys:
        if key not in fields:
            continue
        scalar = _step_scalar(fields.get(key))
        if scalar is None or isinstance(scalar, bool):
            continue
        if isinstance(scalar, str):
            scalar = _step_delegation_clean(scalar)
            if scalar is None:
                continue
        evidence_fields[key] = scalar
    marketplace = getattr(ctx, "step_marketplace", "")
    evidence = {
        "source": source,
        "version": version,
        "window": window,
        "ref": ref,
        "status": status,
        "fields": evidence_fields,
    }
    payload = {
        "question": spec["purpose"],
        "scope": {"duty": duty, "sku": sku, "marketplace": marketplace},
        "evidence": evidence,
        "budget": {"max_steps": 1},
    }
    contract = (
        "\n\n输出契约：只做一次只读分析，不执行或调用任何工具，不重试。"
        "只输出一个严格 JSON 对象，恰好包含三个键："
        '{"summary":["字段名"],"refs":["证据ref"],"gaps":["字段名"]}。'
        "summary 与 gaps 只能填写证据 fields 中的字段名，refs 只能填写证据 ref，"
        "不得输出额外键、解释文字或 Markdown。"
    )
    messages = [
        {"role": "system", "content": f"{role.system}{contract}"},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    try:
        state_before = _step_delegation_state(ctx, duty)
    except Exception:
        return "当前步骤状态异常，已拒绝。"
    try:
        msg = chat(messages, tools=[])
    except Exception as exc:
        try:
            budget.add_cost(agent_loop._step_cost(provider, _step_delegation_usage(exc)))
        except Exception:
            pass
        return "委派调用失败，已安全拒绝。"
    try:
        budget.add_cost(agent_loop._step_cost(provider, _step_delegation_usage(msg)))
    except Exception:
        return "委派计费失败，已停止输出。"
    if (getattr(ctx, "turn_budget", None) is not budget
            or getattr(ctx, "provider", None) is not provider
            or not _step_delegation_budget_ok(ctx, budget)):
        return "当前步骤已取消或额度超出，已停止输出。"
    if not _step_delegation_authorized(ctx, duty, spec["tool"]):
        return "当前步骤未授权，不能读取。"
    try:
        state_after = _step_delegation_state(ctx, duty)
    except Exception:
        return "当前步骤状态异常，已拒绝。"
    if state_after != state_before:
        return "当前步骤状态已变化，已停止输出。"
    if not isinstance(msg, dict) or msg.get("tool_calls"):
        return "委派结果无效，已拒绝。"
    content = msg.get("content")
    if not isinstance(content, str) or len(content) > 4000:
        return "委派结果无效，已拒绝。"
    try:
        parsed = json.loads(content)
    except Exception:
        return "委派结果无效，已拒绝。"
    allowed_fields = tuple(evidence_fields)
    selection = subagents._validate_step_child_selection(parsed, allowed_fields, ref)
    if selection is None:
        return "委派结果无效，已拒绝。"
    for key in selection["summary"]:
        display = _step_display(fields.get(key, "未知"))
        cleaned = _step_delegation_clean(display, limit=120)
        lines.append(f"{key}: {cleaned if cleaned is not None else '未知'}")
    for key in selection["gaps"]:
        lines.append(f"{key}: 未知")
    return "\n".join(lines)


_STEP_DISPATCH = {
    "product_lookup": lambda a, c: _t_step_lookup("product", a, c),
    "finance_calculate": lambda a, c: _t_step_lookup("finance", a, c),
    "inventory_lookup": lambda a, c: _t_step_lookup("inventory", a, c),
}


def dispatch_result(name: str, args: dict, ctx: ToolContext) -> ToolResult:
    """派发工具并返回结构化结果：ok 反映是否抛异常（而非靠字符串猜），
    异常时 text 是给模型看的简短信息、error 保留 traceback 供排障。
    这里是全部工具（并行/串行/子 agent）的统一收口，pre/post_tool_use 钩子挂在此处；
    没配 hooks.json 时 enabled() 为 False，零开销。"""
    host_private = None
    host_scope = tools_general._host_scope_peek()
    if host_scope is not None:
        if name != "run_tests":
            return tools_general._host_scope_reject_result(
                host_scope, "private_scope_other_tool", "guard", mutate=False)
        claimed, why = tools_general._host_scope_claim(host_scope, ctx)
        if not claimed:
            return tools_general._host_scope_reject_result(
                host_scope, why, "guard", mutate=False)
        pre = tools_general._host_verify_preflight(host_scope, ctx, args or {})
        if pre is not None:
            return pre
        host_private = host_scope
    if name in STEP_TOOL_NAMES:
        if not _step_identity_ok(ctx):
            return ToolResult(False, "当前步骤未授权，不能读取该能力。")
        mounted = getattr(ctx, "step_mounted", frozenset())
        allowed_raw = getattr(ctx, "allowed_tools", None)
        if (not isinstance(mounted, (set, frozenset)) or name not in mounted
                or not isinstance(allowed_raw, (set, frozenset)) or name not in allowed_raw):
            return ToolResult(False, f"这里不能用 {name}。")
        if args is not None and (not isinstance(args, dict) or bool(args)):
            return ToolResult(False, f"{name} 不接受非空参数。")
        duty = _STEP_TOOL_DUTIES.get(name)
        sources = getattr(ctx, "step_sources", None)
        if not isinstance(sources, dict) or not isinstance(sources.get(duty), dict):
            return ToolResult(False, "当前步骤来源校验失败，不能读取该能力。")
    if name == "run_patrol":
        denial = _patrol_denial(ctx)
        if denial:
            return ToolResult(False, denial)
    raw_catalog = getattr(ctx, "trusted_tool_catalog", None)
    restricted_catalog = isinstance(raw_catalog, frozenset)
    allowed, scope_error = tool_deferral.restricted_scope(ctx)
    if scope_error:
        if host_private is not None:
            return tools_general._host_scope_reject_result(
                host_private, "allowed_tools_missing", "guard", mutate=False)
        return ToolResult(False, scope_error)
    if name == "tool_search" and (
            allowed is not None or restricted_catalog or raw_catalog is not None
            or getattr(ctx, "_sc16_restricted", None) is not None):
        live = getattr(ctx, "live_tools", None)
        mounted = bool(getattr(ctx, "tool_search_mounted", False)) and (
            isinstance(live, list) and any(
                isinstance(t, dict)
                and str((t.get("function") or {}).get("name") or "") == "tool_search"
                for t in live))
        if not (restricted_catalog and raw_catalog is not None
                and "tool_search" in raw_catalog
                and allowed is not None and "tool_search" in allowed
                and mounted):
            # 受限作用域不允许动态扩展本地工具（也不触发工具缓存扩张）。
            return ToolResult(False, "当前工具范围受限，不能使用 tool_search 扩展工具。")
    frozen = getattr(ctx, "tool_scope", None)
    if frozen is not None and name not in frozen:
        return ToolResult(False, f"这里不能用 {name}。")
    if allowed is not None and name not in allowed:
        if host_private is not None:
            return tools_general._host_scope_reject_result(
                host_private, "allowed_tools_missing", "guard", mutate=False)
        # 工具表没挂不等于调不到：派发是按名字找的，所以子 agent 的边界必须在这里拦
        return ToolResult(False, f"这里不能用 {name}。可用：{'、'.join(sorted(allowed))}")
    # 旧白名单也不能让只读子任务把提案写入队列。
    if name == "propose_actions" and getattr(ctx, "ops_readonly", None) is not False:
        return ToolResult(False, f"只读任务不能用 {name}。请交由获准的主线处理。")
    args, path_err = _guard_readonly_paths(name, args, ctx)
    if path_err:
        return ToolResult(False, path_err)
    verify_mcp = None
    if name == "mcp_call_tool" or name.startswith("mcp__"):
        if allowed is not None:
            prepared = tool_deferral.prepare_restricted_mcp_call(name, args, allowed)
            if prepared is None:
                return ToolResult(False, "当前工具范围受限，不能调用未授权或无法确认的 MCP 工具。")
            server, tool, full_args, needs_verify = prepared
            name, args = "mcp_call_tool", full_args
            if needs_verify:
                verify_mcp = (server, tool, allowed)
        elif name.startswith("mcp__"):
            # 一等 MCP 工具只是换了个名字，权限、规则、审批全部走同一条路
            server, tool = tool_deferral.split_mcp(name)
            name, args = "mcp_call_tool", {"server": server, "tool": tool, "arguments": args or {}}
    if host_private is not None:
        def fn(a, c):
            return tools_general._host_verify_execute(host_private, c, a)
    elif allowed is not None and name == "mcp_list_tools":
        fn = tool_deferral.restricted_mcp_list_tools
    elif name in STEP_TOOL_NAMES:
        fn = _STEP_DISPATCH.get(name)
    else:
        fn = _DISPATCH.get(name)
    if not fn:
        return ToolResult(False, f"未知工具：{name}")
    from . import permission_rules
    rule = permission_rules.decide(name, args or {}, getattr(ctx, "workspace", "") or "")
    if rule == "deny":
        if host_private is not None:
            return tools_general._host_scope_reject_result(
                host_private, "rule_deny", "guard", mutate=False)
        return ToolResult(False, f"已拦截：你的权限规则（{permission_rules.rules_file().name}）不允许这一步。"
                                 "不要换个写法绕过去，告诉用户即可。")
    if verify_mcp is not None and not tool_deferral.verify_restricted_mcp_call(*verify_mcp):
        return ToolResult(False, "当前工具范围受限，不能调用未授权或无法确认的 MCP 工具。")
    if rule:
        # 规则只对这一次调用有效。并行派发的都是只读工具、不走审批，所以不会串。
        ctx.perm.rule, ctx.rule_ask = rule, rule == "ask"
        try:
            return _dispatch_inner(fn, name, args, ctx, private=host_private is not None)
        finally:
            ctx.perm.rule, ctx.rule_ask = "", False
    return _dispatch_inner(fn, name, args, ctx, private=host_private is not None)


def _host_execute_verified_tests(ctx: ToolContext, **kwargs) -> ToolResult:
    """私有宿主入口：只供可信宿主调用，不注册为模型工具、不接主循环。"""
    return tools_general.host_execute_verified_tests(ctx, **kwargs)


def _taints(name: str, args: dict) -> str:
    """这个工具的返回是不是外部内容（别人写的、可能夹带指令）。"""
    if name in ("web_fetch", "web_search"):
        return "网页"
    if name == "mcp_call_tool":
        return "第三方数据"
    if name == "klieop_ops_call_tool":
        n = str((args or {}).get("name") or "")
        if n.startswith("mail."):
            return "买家邮件"
        if n in ("asin.inspect", "analysis.reviews", "brain.ingest_url", "skill_market.detail"):
            return "网页"
    return ""


def _dispatch_inner(fn, name: str, args: dict, ctx: ToolContext, *, private: bool = False) -> ToolResult:
    if hooks.enabled():
        allowed, reason = hooks.fire_decision(
            "pre_tool_use",
            {"tool_name": name, "tool_input": args or {},
             "session_id": getattr(ctx, "session_id", ""), "turn_id": getattr(ctx, "turn_id", "")},
            tool_name=name, readonly=name in READONLY_TOOLS)
        if not allowed:
            return ToolResult(False, f"pre_tool_use hook 拒绝：{reason}")
    try:
        raw = fn(args or {}, ctx)
        if private and isinstance(raw, ToolResult):
            # 只有可信宿主自验的私有分支可以把结构化回执原样带回；
            # 普通工具的返回值仍走旧收口，不能凭 ToolResult.data 绕过。
            res = raw
        else:
            res = ToolResult(True, _fit_result(raw, ctx))
        src = _taints(name, args or {})
        if src:
            ctx.tainted = src
    except Exception as e:  # noqa: BLE001
        res = ToolResult(False, f"工具 {name} 执行出错：{e}", error=traceback.format_exc())
    if hooks.enabled():
        hooks.fire(
            "post_tool_use",
            {"tool_name": name, "tool_input": args or {}, "ok": res.ok,
             "tool_response": (res.text or "")[:2000],
             "session_id": getattr(ctx, "session_id", ""), "turn_id": getattr(ctx, "turn_id", "")},
            tool_name=name, readonly=name in READONLY_TOOLS)
        if not res.ok:
            hooks.fire("post_tool_failure", {"tool_name": name, "tool_input": args or {},
                                             "error": (res.text or "")[:2000]},
                       tool_name=name, readonly=name in READONLY_TOOLS)
    return res


def dispatch(name: str, args: dict, ctx: ToolContext) -> str:
    """字符串兼容入口（测试/只需文本的调用方用）。"""
    return dispatch_result(name, args, ctx).text


# 只读工具集：纯读/检索/审计/诊断，绝不写。供只读子 agent 使用。
# 注意剔除 dispatch_subagent：它虽只读可并行，但子 agent 不能递归再派子 agent。
READONLY_TOOLS = (PARALLEL_SAFE - {"dispatch_subagent"}) | {
    "code_search", "code_symbols", "code_impact", "code_repair",
    "mcp_list_tools", "mcp_list_resources", "mcp_read_resource",
    "mcp_list_prompts", "mcp_get_prompt",
    # core_memory_view 只读文件；core_memory_edit 故意**不**进只读集：
    # 子 agent 不该改主人的长期画像，那是主线才有权做的决定。
    "knowledge_search", "skill_search", "recall", "self_critique", "core_memory_view",
    # skill_view 只读技能全文/附属文件；skill_write 故意**不**进只读集 ——
    # 子 agent 的一次探索不足以决定"这值得沉淀成技能"，那是主线的判断。
    "skill_view",
    # memory_search/read 只读；memory_write 不进——子 agent 的探索结论该由主线判断要不要沉淀
    "memory_search", "memory_read",
    "run_account_diagnosis",
    "run_listing_audit", "run_review_audit", "run_offer_audit",
    "run_competitor_audit", "run_image_audit", "run_image_ocr",
    "task_read", "task_resume",
    "product_lookup", "finance_calculate", "inventory_lookup",
}


def _subagent_schemas() -> list:
    # dispatch_subagent 本身不在 READONLY_TOOLS 里 → 子 agent 不能再派子 agent。
    return [t for t in TOOL_SCHEMAS if t["function"]["name"] in READONLY_TOOLS]


def _subagent_provider(ctx: ToolContext, spec: str):
    """子 agent 用哪个模型。不指定 = 跟主线同一个。指定了用不了就报错，不悄悄换回主脑。"""
    if not spec:
        return ctx.provider
    from . import models
    from .providers import from_settings
    entry = models.by_id(spec)
    if not entry and ":" not in spec:
        cur = config_mod.get_model_config()
        entry = models.by_id(f"{cur.get('provider_id') or cur.get('provider')}:{spec}")
    if not entry:
        raise ValueError(f"不认识的模型：{spec}（写法：服务商:模型名）")
    config_mod.load_env()
    key = os.environ.get(str(entry.get("key_env") or ""), "")
    if not key and str(entry.get("auth_type") or "api_key") == "api_key":
        raise ValueError(f"{spec} 没有配密钥")
    return from_settings({**entry, "base_url": entry.get("base")}, key)


def t_dispatch_subagent(args: dict, ctx: ToolContext) -> str:
    """跑一个只读子 agent 做聚焦调研，返回结论摘要（自带独立上下文，不污染主线）。

    角色决定它拿到什么 system prompt、能用哪些工具、能跑几步（见 subagents.py）。
    **所有角色都是只读的**：子 agent 跑在后台，写/执行类工具的审批没有人能应答。
    """
    if getattr(ctx, "step_mode", False):
        return "step_mode 下不能用 dispatch_subagent 通用派发。"
    from . import agent_loop, bg_agents, config, subagents  # 延迟导入避免循环依赖
    operator_names = subagents._OPERATOR_TEMPLATE_NAMES

    def _has_unsafe_record(text: str, token: Any = None) -> bool:
        if token is not None and not isinstance(token, (dict, list)):
            tok = str(token)
            if tok and tok in text:
                return True
        decoder = json.JSONDecoder()
        tries = 0
        limit = 64 if len(text) <= 2000 else 8
        for i, ch in enumerate(text):
            if ch not in "{[":
                continue
            tries += 1
            if tries > limit:
                return True
            try:
                parsed, _ = decoder.raw_decode(text, i)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(parsed, (dict, list)):
                return True
        low = text.lower()
        for marker in ("role", "messages", "tool_calls", "tool_call_id", "function_call"):
            if json.dumps(marker) in low or repr(marker) in low:
                return True
        for line in low.splitlines():
            s = line.strip()
            if s.startswith(("system:", "user:", "assistant:", "tool:", "tool_call:", "tool_result:")):
                return True
        return False

    def _strip_structured_records(text: str) -> str:
        decoder = json.JSONDecoder()
        parts = []
        i, n = 0, len(text)
        tries = 0
        limit = 64 if n <= 2000 else 8
        while i < n:
            if text[i] in "{[":
                tries += 1
                if tries > limit:
                    return ""
                try:
                    parsed, end = decoder.raw_decode(text, i)
                except Exception:  # noqa: BLE001
                    parsed, end = None, i + 1
                if isinstance(parsed, (dict, list)):
                    i = end
                    continue
            parts.append(text[i])
            i += 1
        cleaned = "".join(parts)
        kept = []
        for line in cleaned.splitlines():
            if not line.strip():
                continue
            if set(line.strip()) <= set("[]{},"):
                continue
            if _has_unsafe_record(line):
                continue
            kept.append(line)
        return "\n".join(kept).strip()

    def _filtered_ops_bridge(src: Any) -> dict:
        if not isinstance(src, dict):
            return {}
        return {k: src[k] for k in ("token", "base_url", "version") if k in src}

    def _leaks_tool_raw(text: str, messages: Any) -> bool:
        import re
        if not isinstance(messages, (list, tuple)):
            return False
        receipts = [m.get("content") for m in messages
                    if isinstance(m, dict) and m.get("role") == "tool"
                    and isinstance(m.get("content"), str) and m.get("content").strip()]
        if not receipts:
            return False
        if len(text) > 4096:
            return True
        out = "".join(text.split())
        used, items = 0, []
        for content in receipts:
            used += len(content)
            if used > 120000:
                return True
            raw = [ln.strip() for ln in content.splitlines() if ln.strip()]
            if len(raw) > 600:
                return True
            for s in raw:
                body = re.sub(r"^\s*L?\d+\s*(?:\t|[|｜│┃:：→]|->)\s*", "", s).strip()
                sn, bn = "".join(s.split()), "".join(body.split())
                if body != s and sn and sn in out:
                    return True
                items.append((s, body, bn))
        standalone = (len(items) == 1 and items[0][1] and not any(c.isspace() for c in items[0][1])
                      and len(items[0][2]) <= 32)
        if standalone:
            if re.search(r"(?m)(?:^|[\s：:，,；;])L?\d+\s*(?:\t|[|｜│┃→]|->|[:：](?!\d))", text):
                return True
            if not re.search(r"(?:来源|引用|出处|依据|source|citation)\s*[:：]?\s*\S|\b[\w./-]+:\d+\b", text, re.I):
                return True
        else:
            whole = []
            for _, body, bn in items:
                if bn and len(bn) >= 2 and bn in out:
                    return True
                whole.append(bn)
            joined = "".join(whole)
            if len(joined) >= 6 and joined in out:
                return True
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) > 6 or any(len(ln) > 200 for ln in lines):
            return True
        if len(lines) > 1:
            label = re.compile(r"^[\s\-*•\[【（(]*(?:结论|来源|引用|出处|依据|缺口|source|citation)", re.I)
            if any(not label.match(ln) and not re.fullmatch(r"[^\s:：]{1,120}:\d+", ln) for ln in lines):
                return True
        return False

    def _project_operator_result(value: Any, token: Any = None, messages: Any = None) -> str:
        if not isinstance(value, str):
            return "（无有效结论）"
        text = value
        if _leaks_tool_raw(text, messages):
            return "（无有效结论）"
        if token is not None and not isinstance(token, (dict, list)):
            tok = str(token)
            if tok and tok in text:
                text = text.replace(tok, "[已隐藏]")
        if _has_unsafe_record(text):
            text = _strip_structured_records(text)
            if not text or _has_unsafe_record(text):
                return "（无有效结论）"
        shortened = bg_agents.shorten_result(text, 1024)
        if not isinstance(shortened, str) or _has_unsafe_record(shortened):
            return "（无有效结论）"
        return shortened

    parent_scope, scope_error = tool_deferral.restricted_scope(ctx)
    if scope_error:
        return f"这里不能用 dispatch_subagent：{scope_error}"
    if getattr(ctx, "ops_readonly", False):
        return "只读子 agent 不能递归派子 agent。"
    if parent_scope is not None and "dispatch_subagent" not in parent_scope:
        return "这里不能用 dispatch_subagent。请交由获准的主线处理。"
    session = getattr(ctx, "session_id", "") or ""
    auth = bg_agents.auth_snapshot(ctx, parent_scope=parent_scope, scope_error=scope_error)
    if auth is None:
        return "这里不能用 dispatch_subagent：当前授权无效或已变化。"

    def _id_arg(key: str) -> tuple[str | None, str | None]:
        if key not in args:
            return None, None
        raw = args.get(key)
        if not isinstance(raw, str) or not raw.strip():
            return None, f"{key} 必须是非空子 agent 编号，不能留空或混用。"
        return raw.strip(), None

    check, err = _id_arg("check_id")
    if err:
        return err
    cont, err = _id_arg("continue_id")
    if err:
        return err
    cancel_id, err = _id_arg("cancel_id")
    if err:
        return err
    if sum(1 for x in (check, cont, cancel_id) if x) > 1:
        return "check_id、continue_id、cancel_id 一次只能传一个，不能混用。"
    if cancel_id:
        job = bg_agents.cancel(cancel_id, session, ctx=ctx)
        if job is None:
            return f"没有这个子 agent：{cancel_id}"
        if job.cancelled:
            return f"{cancel_id} 已取消（已停止）。"
        return f"{cancel_id} 已结束。"
    if check:
        if bg_agents.parent_cancelled(ctx) or bg_agents.parent_budget_blocked(ctx):
            return "当前任务已取消或预算已用完，不能领取子 agent 结果。"
        job = bg_agents.get(check, session, ctx=ctx)
        return bg_agents.text(job) if job else f"没有这个子 agent：{check}"
    raw_task = args.get("task")
    if not isinstance(raw_task, str):
        return "task 必须是非空字符串。"
    task = raw_task.strip()
    if not task:
        return "task 为空：描述要子 agent 查清的问题。"
    if getattr(ctx, "provider", None) is None:
        return "当前环境无可用主脑 provider，无法派子 agent。"
    tools_present = "tools" in args
    requested_tools: frozenset[str] | None = None
    if tools_present:
        raw_tools = args.get("tools")
        if isinstance(raw_tools, (list, tuple)) and all(
                isinstance(x, str) and x.strip() for x in raw_tools):
            requested_tools = frozenset(x.strip() for x in raw_tools)
        else:
            requested_tools = frozenset()
    prev = bg_agents.get(cont, session, ctx=ctx) if cont else None
    if cont and prev is None:
        return f"没有这个子 agent：{cont}，去掉 continue_id 重新派一个。"
    if prev is not None:
        if prev.cancelled:
            return f"{cont} 已取消，不能接着问；请重新派一个。"
        if prev.error:
            return f"{cont} 执行出错，不能接着问；请重新派一个。"
        if not prev.done.is_set():
            return f"{cont} 还在跑，等它回来再接着问。"
        if prev.continued_by:
            return f"{cont} 已经被继续问过，只能从最新的成功结果接着问。"
    raw_role = args.get("role")
    role_arg = str(raw_role).strip() if raw_role is not None else ""
    role_present = "role" in args
    role = subagents.get_role(prev.role if prev else role_arg)
    is_operator = role.name in operator_names
    builtin_operator = (
        role.name in operator_names
        and subagents.BUILTIN_ROLES.get(role.name) is role
    )
    if prev is None:
        explicit_role = role_arg.strip().lower()
        if not role_present or explicit_role not in operator_names:
            builtin_operator = False
        elif subagents.BUILTIN_ROLES.get(explicit_role) is not role:
            builtin_operator = False
    operator_bridge = (_filtered_ops_bridge(getattr(ctx, "ops_bridge", None))
                       if is_operator else None)
    if is_operator:
        op_token = (operator_bridge or {}).get("token")
        if (len(task) > 500 or "\n" in task or "\r" in task
                or len(task.splitlines()) != 1
                or _has_unsafe_record(task, op_token)):
            return "运营子任务只接受不超过500字的单行短问题，不能包含结构化记录、消息历史或凭据。"
    if "max_steps" in args:
        raw_steps = args.get("max_steps")
        if isinstance(raw_steps, bool) or not isinstance(raw_steps, int) or raw_steps <= 0:
            return "max_steps 必须是正整数；不填则按角色默认步数。"
        base_steps = raw_steps
    else:
        base_steps = role.max_steps
    if isinstance(base_steps, bool) or not isinstance(base_steps, int) or base_steps <= 0:
        return "子 agent 步数配置无效。"
    try:
        raw_cap = config.get_setting("subagent_max_steps_cap", 40)
    except Exception:  # noqa: BLE001
        return "子 agent 配置无效：subagent_max_steps_cap。"
    if isinstance(raw_cap, bool):
        return "子 agent 配置无效：subagent_max_steps_cap 必须是正整数。"
    if isinstance(raw_cap, int):
        cap = raw_cap
    elif isinstance(raw_cap, str) and raw_cap.strip():
        s = raw_cap.strip()
        if s.startswith("+"):
            s = s[1:]
        if not s.isdigit():
            return "子 agent 配置无效：subagent_max_steps_cap 必须是正整数。"
        cap = int(s)
    else:
        return "子 agent 配置无效：subagent_max_steps_cap 必须是正整数。"
    if cap <= 0:
        return "子 agent 配置无效：subagent_max_steps_cap 必须是正整数。"
    max_steps = min(base_steps, cap)
    background = bool(args.get("background"))
    if prev is None and auth.bridge_present and not auth.bridge_valid:
        if background or not bg_agents.legacy_token_only_bridge(getattr(ctx, "ops_bridge", None)):
            return "桥配置无效：无法派出子 agent。"
    if bg_agents.parent_cancelled(ctx):
        return "父任务已取消，不能再派或继续子 agent。"
    prev_budget = None
    if prev is not None:
        prev_budget = getattr(prev.ctx, "subagent_budget", None)
        if not bg_agents.is_turn_budget(prev_budget):
            return f"{cont} 的预算状态无效，不能接着问；请重新派一个。"
    child_budget, final_steps, budget_err = bg_agents.make_budget(
        max_steps, ctx=ctx, prev_budget=prev_budget)
    if child_budget is None:
        if budget_err == "parent_exhausted":
            return "主线预算已用完，不能再派或继续子 agent。"
        if budget_err == "prev_exhausted":
            return f"{cont} 的额度已耗尽或被阻断，不能接着问；请重新派一个。"
        return "子 agent 步数或额度不足，无法派发。"
    try:
        provider = _subagent_provider(ctx, str(args.get("model") or role.model or "").strip())
    except ValueError as e:
        return f"派不出去：{e}"
    coder = role.name == "coder"
    if prev is None:
        job = bg_agents.create(
            session, role.name, task, background, ctx=ctx, auth=auth,
            max_running=(bg_agents.MAX_RUNNING if background else None))
        if job is None:
            return f"已有 {bg_agents.MAX_RUNNING} 个子 agent 在后台跑，先等它们回来。"
    else:
        job, why = bg_agents.create_continuation(
            prev, session, role.name, task, background, ctx=ctx, auth=auth,
            max_running=(bg_agents.MAX_RUNNING if background else None))
        if job is None:
            if why == "limit":
                return f"已有 {bg_agents.MAX_RUNNING} 个子 agent 在后台跑，先等它们回来。"
            if why == "running":
                return f"{cont} 还在跑，等它回来再接着问。"
            if why == "cancelled":
                return f"{cont} 已取消，不能接着问；请重新派一个。"
            if why == "error":
                return f"{cont} 执行出错，不能接着问；请重新派一个。"
            if why in ("superseded", "claimed"):
                return f"{cont} 已经被继续问过，只能从最新的成功结果接着问。"
            return f"没有这个子 agent：{cont}，去掉 continue_id 重新派一个。"
    if coder and prev is None:
        job.origin = getattr(ctx, "workspace", "") or os.getcwd()
        job.clone, err = coder_agent.clone(job.origin, job.id)
        if err:
            bg_agents.finish_error(job, err)
            return f"派不出去：{err}"
    elif coder:
        job.origin, job.clone = prev.origin, prev.clone
    output_hint = (
        "输出要求：先给短结论，再列明来源证据与仍存在的缺口；未查到或未核实的写进缺口，不要编造。"
        "内容过长时优先保留结论、明确来源和关键尾部证据。"
    )
    if prev is not None:
        sub_ctx = prev.ctx
        if is_operator:
            prev_task = prev.task if isinstance(prev.task, str) else ""
            prev_result = _project_operator_result(
                prev.result, (operator_bridge or {}).get("token"),
                getattr(prev, "messages", None))
            sub_messages = [
                {"role": "system", "content": role.system + "\n\n" + output_hint},
                {"role": "user", "content": prev_task},
                {"role": "assistant", "content": prev_result},
                {"role": "user", "content": task},
            ]
        else:
            sub_messages = prev.messages
            sub_messages.append({"role": "user", "content": task})
    else:
        # 子 agent 有**自己的**预算，不吃主线额度：派三个去查三件事，
        # 不该让主线只剩三分之一的配额。
        sub_ctx = ToolContext(workspace=getattr(ctx, "workspace", ""), plan_mode=True,
                              workspace_declared=getattr(ctx, "workspace_declared", "") or getattr(ctx, "workspace", ""),
                              provider=provider, perm=permission.PermissionState(),
                              progress_reporting_disabled=True)
        if is_operator:
            sub_ctx.ops_bridge = dict(operator_bridge or {})
            sub_ctx.ops_context = {}
        else:
            sub_ctx.ops_bridge = dict(getattr(ctx, "ops_bridge", None) or {})
            sub_ctx.ops_context = dict(getattr(ctx, "ops_context", None) or {})
        sub_ctx.ops_readonly = True              # 板块能力只许读，写的带回主线由主线弹卡
        if coder:
            sub_ctx.workspace = sub_ctx.workspace_declared = sub_ctx.write_root = job.clone
            sub_ctx.plan_mode, sub_ctx.perm.accept_edits = False, True
            sub_ctx.sandbox = "strict"           # 命令一律进沙箱；没有沙箱就跑不了命令
            sub_ctx.ops_bridge = {}              # 写代码用不上板块数据，少一个面
        sub_messages = [{"role": "system", "content": role.system + "\n\n" + output_hint},
                        {"role": "user", "content": task}]
    job.ctx, job.messages = sub_ctx, sub_messages
    if prev is not None and not coder:
        if is_operator:
            sub_ctx.ops_bridge = dict(operator_bridge or {})
            sub_ctx.ops_context = {}
        else:
            sub_ctx.ops_bridge = dict(getattr(ctx, "ops_bridge", None) or {})
            sub_ctx.ops_context = dict(getattr(ctx, "ops_context", None) or {})
        sub_ctx.ops_readonly = True              # 续问按当前父级刷新只读桥上下文
    sub_ctx.subagent_budget = child_budget

    def _cancel_check(_job=job, _ctx=ctx, _auth=auth) -> bool:
        if _job.stop or _job.cancelled:
            return True
        if bg_agents.parent_cancelled(_ctx):
            return True
        if bg_agents.parent_budget_blocked(_ctx):
            return True
        return not bg_agents.auth_still_valid(_ctx, _auth)

    sub_ctx.cancel_check = _cancel_check
    # 仅未指定 role 且非续问，并满足无桥/父限/请求/默认覆盖的旧 CLI 路径保留只读全集。
    legacy = (not role_present and prev is None and not getattr(ctx, "ops_bridge", None)
              and parent_scope is None and not tools_present
              and role is subagents.BUILTIN_ROLES.get(subagents.DEFAULT_ROLE))
    if coder:
        schemas = [t for t in TOOL_SCHEMAS if t["function"]["name"] in coder_agent.TOOLS]
    elif legacy:
        schemas = _subagent_schemas()
    else:
        schemas = subagents.tools_for(role, _subagent_schemas(), requested=requested_tools)
    if coder and requested_tools is not None:
        schemas = [t for t in schemas if t["function"]["name"] in requested_tools]
    parent_has_call_scope = (
        isinstance(parent_scope, (set, frozenset))
        and "dispatch_subagent" in parent_scope
        and "klieop_ops_call_tool" in parent_scope
    )
    requested_call_tool = (
        requested_tools is not None
        and "klieop_ops_call_tool" in requested_tools
    )
    can_attach_ops_call = (
        not coder
        and builtin_operator
        and auth.bridge_present is True
        and auth.bridge_valid is True
        and parent_has_call_scope
        and requested_call_tool
    )
    if can_attach_ops_call:
        if not any(t["function"]["name"] == "klieop_ops_call_tool" for t in schemas):
            for t in TOOL_SCHEMAS:
                if t["function"]["name"] == "klieop_ops_call_tool":
                    schemas.append(t)
                    break
    if prev is not None:
        # 续问不超过上次实际工具集（独立冻结上限）。
        frozen = getattr(prev, "tool_scope", None)
        if isinstance(frozen, (set, frozenset)):
            prev_scope = frozenset(frozen)
            schemas = [t for t in schemas if t["function"]["name"] in prev_scope]
        elif not coder:
            schemas = []

    if parent_scope is not None:
        # 子代理不能比受限父级看到更多工具（也不吃父级白名单之外的子代理默认集）。
        schemas = [t for t in schemas if t["function"]["name"] in parent_scope]
    scope_now = frozenset(t["function"]["name"] for t in schemas)
    sub_ctx.allowed_tools = scope_now
    sub_ctx.live_tools = list(schemas)
    if not coder:
        sub_ctx.tool_scope = scope_now
        job.tool_scope = scope_now
        sub_ctx.legacy_allow_undeclared_root = bool(legacy)
    sub_ctx._ops_r1_guard = None
    sub_ctx._ops_r1_history = None
    if can_attach_ops_call and "klieop_ops_call_tool" in scope_now and not coder:
        guard = ops_bridge.quota_guard_for_child(ctx, auth)
        if guard is not None:
            sub_ctx._ops_r1_guard = guard
        history = ops_bridge.quota_history_for_child(ctx, auth)
        if history is not None:
            sub_ctx._ops_r1_history = history

    def go() -> str:
        try:
            out = agent_loop.run_turn(provider, sub_ctx, sub_messages, max_steps=final_steps,
                                      narrate=lambda s: None, tools=schemas)
        except KeyboardInterrupt:
            raise
        except Exception:
            if is_operator:
                if _cancel_check():
                    raise KeyboardInterrupt
                if not legacy:
                    raise RuntimeError("运营子任务执行出错") from None
            raise
        # 子 agent 读过的外部内容同样算主线读过：结论里可能就带着夹带的指令
        if sub_ctx.tainted:
            ctx.tainted = ctx.tainted or sub_ctx.tainted
        if is_operator:
            if _cancel_check():
                raise KeyboardInterrupt
            bridge_now = getattr(sub_ctx, "ops_bridge", None)
            token = bridge_now.get("token") if isinstance(bridge_now, dict) else None
            return _project_operator_result(out, token, sub_messages)
        if coder:
            suffix = (f"\n\n{coder_agent.summary(job.clone)}\n"
                      f"（改动在独立克隆里，还没进真仓库。要合并调 apply_agent_changes(agent_id='{job.id}')。）")
            if len(suffix) >= bg_agents.RESULT_MAX:
                return bg_agents.shorten_result(suffix, bg_agents.RESULT_MAX)
            text_out = out if isinstance(out, str) else str(out)
            return bg_agents.shorten_result(text_out, bg_agents.RESULT_MAX - len(suffix)) + suffix
        return out

    if hooks.enabled():
        hooks.fire("subagent_start", {"id": job.id, "role": role.name, "task": task[:500], "session_id": session})
        inner = go

        def go() -> str:
            try:
                return inner()
            finally:
                hooks.fire("subagent_stop", {"id": job.id, "role": role.name, "session_id": session})

    if background:
        bg_agents.spawn(job, go)
        return (f"已在后台派出 {job.id}（{role.name}）。你可以继续做别的，跑完会自动把结论送回来；"
                f"要看进度用 dispatch_subagent(check_id='{job.id}')。")
    try:
        result = go()
        if is_operator and _cancel_check():
            raise KeyboardInterrupt
    except KeyboardInterrupt:
        bg_agents.finish_cancelled(job)
        return bg_agents.text(job)
    except Exception as e:  # noqa: BLE001
        if not bg_agents.finish_error(job, str(e)):
            return bg_agents.text(job)
        return f"子 agent 执行出错：{e}"
    if not bg_agents.finish_result(job, result):
        return bg_agents.text(job)
    head = "【子 agent 结论】" if role.name == subagents.DEFAULT_ROLE else f"【子 agent · {role.name}】"
    return f"{head}（{job.id}，接着追问传 continue_id）\n" + (job.result or "（无结论）")


_DISPATCH["dispatch_subagent"] = t_dispatch_subagent

# 放在文件末尾：它们的实现反过来要用上面的派发表
TOOL_SCHEMAS.append(script_tool.SCHEMA)
TOOL_SCHEMAS.append(coder_agent.APPLY_SCHEMA)
