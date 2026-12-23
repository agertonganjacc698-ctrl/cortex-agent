# 01 旧仓 162 文件「留 / 合 / 砍」精准手术清单

> 基于对原仓库 `agertonganjacc698-ctrl/cortex-agent` 顶层目录与核心源码的实际审计整理。
> 原则：**只搬业务魂，不搬历史债**。标注「待源码核验」的模块在 Phase 1~2 迁移前须逐一打开确认再决定提取哪些函数。

---

## 一、直接切除（彻底移出新仓，0 迁移）

| 类别 | 原仓库涉及文件 / 目录 | 切除理由 |
| :--- | :--- | :--- |
| **写代码 Agent 全家桶** | `code_agent.py`, `coder_agent.py`, `code_review.py`, `engineering_context.py`, `git_workflow.py`, `patcher.py`, `plan_store.py`, `workspace.py`, `cli_code.py` | 严重偏离亚马逊运营定位；写代码直接使用 Codex / Claude Code / Pi |
| **离线向量与过度记忆** | `onnx_embedding.py`, `wordpiece.py`, `memory_vectors.py`, `memory_decay.py`, `memory_reflect.py`, `memory_eval.py`, `memory_lock.py`, `retrieval_embeddings.py`, `retrieval_index.py`, `retrieval.py` | 亚马逊运营依赖最新 14/30 天精准报表与硬规则，24MB ONNX 向量维护成本远大于收益 |
| **重型知识库治理引擎** | `knowledge.py`, `knowledge_evidence.py`, `knowledge_governance.py`, `knowledge_quality.py`, `knowledge_sync.py` | 前期过重，降级为 `config/knowledge/*.md` 静态参考卡 + Git 版本管理 |
| **复杂 MCP 网关/池** | `mcp_client.py`, `mcp_oauth.py`, `mcp_pool.py`, `mcp_server.py`, `mcp_source.py`, `mcp_status.py`, `mcp_write.py` | 本仓库先直连 CSV / 领星 / SP-API / 飞书；等稳定后再按需挂 1 个极简客户端 |
| **多余 UI 与双胞胎文件** | `tui.py`, `ui.py`, `chat_tui.py`, `chat_ui.py`, `chat_input.py`, `subagents.py`, `bg_agents.py`, `ocr.py`, `vision.py` | 4 个 UI 与 2 个子代理明显重复；新仓只留极简 CLI + `main.py` 本地 API |
| **Skill 生产平台** | `skill_authoring.py`, `skill_curator.py`, `skill_reflect.py`, `skill_usage.py` | 现阶段直接人工维护 5~7 张 25 行 Markdown 卡片即可，不需要自研 Skill 治理平台 |
| **仓库临时垃圾** | 根目录 18 个 `cortex_test_*` 目录 | 严禁入库，全面清除并加入 `.gitignore` |

---

## 二、合并并重构（修掉已实锤的源码硬伤）

| 目标新文件 | 合并自原仓库文件 | 必须修复的实锤问题 / 重构要求 |
| :--- | :--- | :--- |
| `core/loop.py` (≤200行) | `agent_loop.py` (1610行), `live_turn.py`, `thinking.py`, `critique.py`, `loop_guard.py` | 砍掉 `wrote_code` / `behavioral_task` / 6 道冗长门禁和 200 步上限；只保留只读并发 + 写入排队 + 防打转 + 收尾前 1 轮反思 |
| `core/policy.py` | `policy.py`, `guard_level.py`, `guardrails.py`, `permission.py`, `permission_rules.py`, `security.py`, `sandbox.py` | 原 10 个安全/权限文件平铺极度混乱，收拢为单一红线校验器（保护词、最大调幅、断货禁加预算） |
| `core/approval.py` | `approval_flow.py` (326行), `approvals.py`, `snapshots.py`, `audit.py` | **重点保留 `approval_flow.py` 的精华**：幅度硬闸前置、CAS 防重放、120 分钟 TTL 写开关、写前快照、失败熔断、一键回滚 |
| `core/store.py` | `sessions.py`, `stores.py`, `memory_store.py`, `traces.py` | 统一收拢进单个 SQLite（4 张表：会话轨迹、历史否决词、审批与快照审计、影子回测记录） |
| `core/llm.py` | `models.py`, `model_health.py`, `providers/`, `oauth_auth.py` | 砍掉繁杂 OAuth 适配，统一走 OpenAI 兼容协议 + 1 层 `fallback_model` 降级 |
| `amazon/rules_ads.py` | `rule_engine.py` (73行) + `rule_engine_scripts/analyze_search_term_decisions.py` (1139行) | **已提供重构示范代码**：去卡拉 OK 硬编码、按客单价动态算阈值、修 `match_type` 拆行、补平 CVR 盲区、改非重叠 7d vs 23d 环比、支持欧语重音 |
| `amazon/shadow.py` | `shadow.py` (127行) | 修复幸存者偏差（补齐**误否出单损失率**）、去重键补上 `campaign_id`、修复跨周期重复累加、去掉人民币 `¥` 硬编码 |
| `amazon/rules_listing.py` | `listing_audit.py` (118行) | 修复 `offer` 死代码分支、用词边界修复 `"car"` 命中 `"scarf"` 和 `"not broken"` 误报、修复中文整段未分词与空输入误导 |

---

## 三、保留精华 / 待源码核验后提取

| 目标新文件 | 原仓库对应来源 | 状态与核验动作 |
| :--- | :--- | :--- |
| `config/skills/*.md` | `skills_builtin/amazon/`（7 个目录） | **保留精华**：沿用 `negative_keyword_guard` 的 13 行 JSON + 25 行 MD 结构（Workflow + Hard Stops + Output） |
| `adapters/csv_loader.py` | `rule_engine_scripts/clean_search_term_report.py`, `datasources/` | **待源码核验**：审计字段映射、多站点表头兼容与编码容错后迁入 |
| `adapters/lingxing.py` | `lingxing_openapi.py`, `lingxing_report.py`, `lingxing_write.py`, `lingxing_cache.py` | **待源码核验**：剥离冗余缓存层，只保留报表拉取 + 带快照/回滚的写入接口 |
| `adapters/spapi.py` | `amazon_spapi.py`, `amazon_ads.py`, `amazon_auth.py` | **待源码核验**：仅在需要直连亚马逊官方 API 时按需启用 |
| `adapters/feishu.py` | `feishu_relay/`, `feishu_card.py`, `feishu_client.py` | **待源码核验**：保留飞书前 3 道闸（白名单、chat 一致性、卡片 token 去重）与预警推送 |
| `amazon/rules_listing.py` 扩展 | `review_audit.py`, `competitor_audit.py`, `offer_audit.py`, `account_diagnosis.py`, `weekly_review.py` | **待源码核验**：检查是否含硬编码阈值或重复逻辑，提炼纯确定性诊断函数后并入 `amazon/` |
| `main.py` | `cli.py`, `service.py`, `ops_bridge.py` | **待源码核验**：先确认 KLIEOP 宿主前端实际调用的 HTTP 接口清单，仅保留必要端点 |
