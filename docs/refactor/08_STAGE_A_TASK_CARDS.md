# 08　Stage A 现行任务卡

**本表是唯一执行顺序，全部为待办。** 包、分层模块、CSV 离线提案、19 条基础 Eval、旧服务和旧测试均为已有资产，无需重新建壳。旧卡、静态调用数量、单次复演或行数达标均不授权删文件、切换生产、打标或启动 Stage B。

## 读卡与交接

- 按编号串行，依赖列标明直接前件。每卡只限一仓一个目标，列出的文件含测试且为改动上限。其余路径只读。需更多文件时先拆卡评审。只读卡（含 SC41–SC44）的路径只作核查。遇到缺陷或缺少正反例时先暂停，另立修复或测试片，回到原卡重验。
- C 以 Cortex 根目录为基准，K 以 KLIEOP 的 `server/` 为基准，K 卡须先进入宿主独立队列。先核实文件与版本，按[根规约](../../AGENTS.md)执行五步流并确认方案。
- **逐卡复测**按[05 第一节](05_EVALS_AND_MIGRATION.md)运行门禁、行内测试文件和 G 组命令。正反场景须补齐，未全部存在。用同一夹具复现并核验实际消费侧，不以测试文件存在或仅收集通过。复测列最后一项为失败处理。回退保留数据、审计和安全限制，禁止自动重放。
- 依据见[01 取舍表](01_CUT_AND_KEEP_MATRIX.md)与[02 架构](02_TARGET_ARCHITECTURE.md)。下文计数针对合成输入。外部接口用本机桩，禁止读取真实会话、调用收费服务或写店铺。

## 契约迁移前件

以下均为待办。按主序走到对应卡前，完成上一卡后逐行执行。每行是独立 C 测试片，文件清单只含所列测试，路径相对 `tests/`。SC38 两片依表序执行。各片先复核引用与收集节点，缺其他断言或夹具就先补列独立前件。任何追加片都须列出仓、依赖、全部变更路径（含测试共 ≤3）、正反例、复测和失败处理。前件文件不能顺带并入已满三文件的主卡。

- 固定上一兼容版本和本卡目标版本或能力声明，分别建旧、目标夹具。旧版运行原正例，目标要有明确拒绝和授权运营正例。由外部固定的契约选择夹具，禁止依据被测返回值调整期望、跳过、放宽或只改旧断言。后续卡沿用前件，逐次记录能力差异。
- 前件以旧实装保真、目标桩正反对照及当前实现差距记录交接。故意把禁用能力放回桩时须检出。桩通过只验测试设计。每次均执行 [05](05_EVALS_AND_MIGRATION.md) 的逐片门禁、行内测试、迁移共测和 G3–G6。切换时同批验证固定旧版与目标实装，核实加载路径、声明、发现、实际分派和副作用。涉及退役须先获明确批准。未批、旧正例丢失或目标不符均不切换，保留前版并关闭不安全入口。

| 执行时点 | 测试片范围 | 旧版证据与目标实测 |
|---|---|---|
| 前件 SC14 | `test_runtime_parity.py` | 原 31–53 行覆盖工具发现和次轮缓存、嵌入与独立模式。目标简单问答不挂运行器，拒绝越权发现，已授权账户诊断仍可发现 |
| 前件 SC16 | `test_runtime_parity.py` | 保留同会话加载与去重，目标授权范围内次轮命中，撤权或换店后发现、缓存、直接调用均拒绝 |
| 前件 SC17 | `test_subagent_roles.py` | 旧空交集回退只留旧夹具。目标显式空集不得取默认工具，五运营角色可按授权读 |
| 前件 SC36 | `test_retrieval_service.py`、`test_service_code_workspace.py` | 原 233、288、317 行锁定 `code_agent=True`、manifest 与 OpenAPI 的 `/v1/code/bundle`。目标声明 `code_agent=False`，不再发布可执行编码操作。保留的兼容壳只返回不支持，两份声明一致，健康检查与会话读取成功 |
| 前件 SC37 | `test_parity_rest.py`、`test_subagent_roles.py` | 原 165–207、271 行覆盖 `coder` 与 `apply_agent_changes`。目标拒绝两个研发角色、克隆与应用请求，无落盘，五运营角色可派发 |
| 前件 SC38 甲 | `test_subagent.py`、`test_runtime_parity.py`、`test_parity_rest.py` | 原 39、31–32、675 行分别覆盖 `code_search`、研发发现与次轮加载、沙箱内 `run_tests`。目标拒绝旧工具与缓存重放，保留只读检索、账户诊断和运行器隔离检查 |
| 前件 SC38 乙 | `test_code_edit_tools.py`、`test_code_nav_tools.py` | 保留原修改与导航正例。目标六工具逐一不可发现、不可直接执行，文件无变化，授权工作区仍能读业务文件和计算汇总 |
| 前件 SC40 | `test_code_agent.py`、`test_service_readiness.py` | 保留旧 CLI 与旧启动正例，准备缺全部编码模块的隔离夹具，验证研发命令被拒与服务、运营 CLI 可用。完整传递依赖检查在 SC40 改动完成后、SC41 前执行 |

## SC01 核对范围

从 `cortex_agent/service.py` 的 HTTP 分派追至 `manifest()` 与 K 的 `app/services/cortex_agent_service.py`、`app/routers/cortex_agent.py`。按方法和去查询串的模板去重，动态段统一为 `{id}`。2026-12-26 工作树有 140 条实现、128 条声明、95 条宿主匹配。记录来源与版本，差异须解释，数量本身不锁死。

| 方法 | 当时已被宿主引用但未列入 manifest 的路径 |
|---|---|
| DELETE | `/v1/chat/sessions/{id}` |
| GET | `/v1/chat/sessions/{id}/live`、`/v1/chat/permissions/pending`、`/v1/config/search` |
| POST | `/v1/chat/permission`、`/v1/chat/rewind`、`/v1/config/search` |

另核对五项未命中宿主业务请求的声明差异，含 `/v1/health`（与 `/health` 同一分支）和四项渠道路由，不能据此下线。反向桥核对 `/api/cortex-agent-bridge` 下的 tools、prepare、call、task、result、release。

## 冻结消费者基线

| 卡号 · 状态 | 仓 · 依赖 | 交付文件 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|---|
| SC01 待办 | C · 无 | `tests/test_service_readiness.py` | 冻结上述七项、路由、声明和宿主请求。夹具验证已实现未声明项可识别，模拟缺路由报差异 | G1，基线不清停止迁移 |
| SC02 待办 | C · SC01 | `cortex_agent/service.py`、`tests/test_service_readiness.py` | 补齐已消费声明。原有响应与错误不变，动态路径、别名、方法及权限分别验，错误方法不得误匹配 | G1，保留原服务和差异清单 |
| SC03 待办 | K · SC02 | `app/tests/test_cortex_agent_integration.py`、`tests/test_console_bridge.py` | 冻结原生与外部会话分流、六项反向桥及七项宿主依赖。断流可接回，取消能停，旧凭据与错账号失败 | G1+G7，保留原适配器 |

## 个人记忆与临时上下文

| 卡号 · 状态 | 仓 · 依赖 | 交付文件 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|---|
| SC04 待办 | C · SC03 | `cortex_agent/service.py`、`tests/test_memory_serve_wiring.py` | 仿定时请求带桥并留报告和知识，个人情景索引与反思调度由`2/1`降到`0/0`，画像标记零。授权个人对话仍可召回 | G2，关闭受影响的私有路径 |
| SC05 待办 | K · SC04 | `app/services/schedules.py`、`tests/test_schedules.py` | 明传无人值守来源并禁个人记忆。核对报告、引用、所有者和取消。旧端不支持限制时不得带私有输入 | G2，暂停受影响任务 |
| SC06 待办 | C · SC05 | `cortex_agent/context.py`、`cortex_agent/memory_reflect.py`、`tests/test_memory_reflect.py` | 压缩和异步反思复核用途。定时与批处理无隐式写，授权人工整理仍可用 | G2，暂停后台反思 |
| SC07 待办 | K · SC06 | `app/services/brain_chat_service.py`、`app/services/ai_synthesis_service.py`、`app/tests/test_brain.py` | 旧外部问答双检改一次。限定广告时`Listing`标记零，空结果不重查，失败说明缺口，原生在线仍可检索 | G2，关二次补充并保留引用 |
| SC08 待办 | K · SC07 | `app/services/agent_console.py`、`app/routers/cortex_agent.py`、`tests/test_console_account_identity.py` | 服务端绑定可信主体、店铺、任务和权限版本。伪造页面文字无效，老端缺能力协商只给共享内容 | G1+G2，不传私有材料 |
| SC09 待办 | C · SC08 | `cortex_agent/service.py`、`cortex_agent/agent_tools.py`、`tests/test_task_scope.py` | 原生流与非流校验范围并传到工具。同名目录、同`ASIN`不能替代主体证明，缺可信范围拒绝私有请求 | G2，仅公开或显式共享 |
| SC10 待办 | C · SC09 | `cortex_agent/service.py`、`cortex_agent/memory.py`、`tests/test_memory_auto_recall.py` | 两账号两店交叉请求无旧店私有标记，授权内可查可确认。禁记忆时手动工具也不能读写 | G2，隔离存疑记忆 |
| SC11 待办 | C · SC10 | `cortex_agent/service.py`、`cortex_agent/sessions.py`、`tests/test_context_sessions.py` | 连续三轮固定证据、技能和页面，模型输入同版标记各从`1/2/3`变为`1/1/1`。保留原话、工具配对与回退，不可辨旧记录隔离重开 | G1+G2，旧历史只读 |
| SC12 待办 | K · SC11 | `app/services/shared_layer/tools.py`、`app/services/shared_layer/port.py`、`tests/test_shared_layer.py` | 切换后端仍可授权检索和写记忆。过期授权、错店和空集不得恢复旧权限 | G2+G3，暂停存疑私有共享 |
| SC13 待办 | C · SC12 | `cortex_agent/skills.py`、`cortex_agent/service.py`、`tests/test_skills.py` | 内置、用户和挂载技能按来源、`ID`、版本选一次。手选优先，同版宿主正文不重复，换版失效，用户格式不改 | G2，退回手选原件 |

## 按需工具、子任务和预算

| 卡号 · 状态 | 仓 · 依赖 | 交付文件 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|---|
| SC14 待办 | C · SC13 | `cortex_agent/service.py`、`cortex_agent/tool_deferral.py`、`tests/test_use_tools_off.py` | 比较`ACOS`问答有桥25、无桥9旧样本。问答无运行器、研发或无关写入口，跨板块仍可发现授权工具，记录工具数与字符数 | G3，回到最小只读集 |
| SC15 待办 | K · SC14 | `app/services/agent_backends/cortex.py`、`tests/test_agent_backends.py`、`tests/test_vision_router_fallback.py` | 单次识图与格式化零工具、无画像或自动技能。返回真实视觉档位，缺能力明示，外部后端可按授权兜底 | G3+G6，保留核实过的档位 |
| SC16 待办 | C · SC15 | `cortex_agent/agent_tools.py`、`cortex_agent/tool_deferral.py`、`tests/test_tool_dispatch_result.py` | 发现、分派、缓存、`MCP`动态别名同一交集。换店、换任务、撤权后旧命中失效，空集保持空，允许合法跨板块请求 | G3，拒绝失效工具 |
| SC17 待办 | C · SC16 | `cortex_agent/subagents.py`、`cortex_agent/agent_tools.py`、`tests/test_subagent_roles.py` | 保留`researcher`、`data_analyst`、`listing_auditor`、`ads_reviewer`、`knowledge_auditor`。五角色逐项测只读、无递归、无记忆写，显式空集不扩权 | G3，阻断越权分派 |
| SC18 待办 | C · SC17 | `cortex_agent/bg_agents.py`、`cortex_agent/agent_tools.py`、`tests/test_subagent_parallel.py` | 独立问题可并发并返回短结论和证据。可查进度、追问、取消。恢复重验主体、店铺、桥及预算，取消后无新调用 | G3+G7，停新派发并留痕 |
| SC19 待办 | C · SC18 | `cortex_agent/ops_bridge.py`、`cortex_agent/agent_tools.py`、`tests/test_ops_bridge_v2.py` | 子任务默认`R0`，主线明确分配额度才可用`R1`。独立复核同快照不重复取费，`R2`以上与未知风险拒绝 | G3，退至R0 |
| SC20 待办 | K · SC19 | `app/services/klieop_ops_tools.py`、`app/services/capabilities/grants.py`、`app/tests/test_capabilities.py` | 宿主核验主体、额度、批准和幂等键。同一业务只产一份报告或一张工单，重复及过期凭据无第二次动作，`R3`审批，`R4`不进对话 | G3+G4，冻结工单并核账 |
| SC21 待办 | K · SC20 | `app/services/schedules.py`、`app/services/automation_steps.py`、`tests/test_schedules.py` | 区分宿主模板、自定义委派和已有计划，同店同周期同动作仅一个调度方，续接不新建计划 | G2+G3，停新增计划并核存量 |
| SC22 待办 | C · SC21 | `cortex_agent/serve_workers.py`、`cortex_agent/schedule.py`、`tests/test_schedule_store.py` | 不重复触发宿主接管的任务。独立`CLI`原计划可读、可暂停恢复，归属未知不执行 | G2+G6，停重复触发并保留数据 |

## 通用外部执行与资金防线

| 卡号 · 状态 | 仓 · 依赖 | 交付文件 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|---|
| SC23 待办 | C · SC22 | `cortex_agent/tools_general.py`、`cortex_agent/sandbox.py`、`tests/test_exec_sandbox.py` | 保留`run_command`和`run_python`，允许临时任意合法`Shell`、`Python`、脚本调用非预置外部`CLI`和网络`API`。见下方回环样例。缺必要隔离、越界路径与未授权目的拒绝 | G4，关闭不安全分支 |
| SC24 待办 | C · SC23 | `cortex_agent/script_tool.py`、`cortex_agent/tools_general.py`、`tests/test_runtime_parity.py` | 保留`run_script`只读回调。两次读取只回汇总，嵌套`run_python`、写入或递归被拒。`bwrap`不可用需验证门控和隔离要求，不静默放宽 | G4，不满足则拒绝运行 |
| SC25 待办 | C · SC24 | `cortex_agent/tools_general.py`、`cortex_agent/agent_tools.py`、`tests/test_tools_general.py` | 后台进程绑定账户、会话、所有者、任务和工作区。`bash_output`可读增量，`kill_bash`可按审批停止。跨会话或跨账户均拒绝枚举、增量读取和停止，超时取消后核实真实进程 | G4，停新建并核查存量 |
| SC26 待办 | C · SC25 | `cortex_agent/tools_general.py`、`cortex_agent/ops_bridge.py`、`tests/test_ops_bridge_v2.py` | 宿主拒绝、额度耗尽或待回查时，直接命令、脚本、`MCP`与外部`CLI`均不得重发同一动作。无预置工具的获准操作仍可用 | G3+G4，留原单回查 |
| SC27 待办 | C · SC26 | `cortex_agent/cli.py`、`cortex_agent/permission.py`、`tests/test_approval_tiers_and_context.py` | 独立`CLI`可按本地授权运行临时脚本并读停后台。不继承宿主凭据，不自动全放行。验证审批拒绝后零副作用 | G4+G6，保留本地只读 |
| SC28 待办 | C · SC27 | `cortex_agent/agent_tools.py`、`cortex_agent/executor.py`、`tests/test_approval_flow.py` | 嵌入态使用宿主唯一工单，独立路径仍可预演与核账。幅度、保护词、库存、时效在写开关前检查，重复点击只执行一次，超时待回查 | G4，关闭写开关 |

## 先解耦宿主再退役研发能力

| 卡号 · 状态 | 仓 · 依赖 | 交付文件 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|---|
| SC29 待办 | K · SC28 | `app/services/ad_audit/__init__.py`、`app/services/ad_audit/prompts.py`、`app/tests/test_ad_audit.py` | 验证优化方案八表 `XLSX`、字段及 `MEDIA:` 回传，不能用其他导出格式替代。缺页、无效路径不得报成功 | G4，保留旧产物读取 |
| SC30 待办 | K · SC29 | `app/services/agent_backends/cortex.py`、`app/services/agent_backends/cortex_cli.py`、`tests/test_audit_runner.py` | 授权工作目录内交付和下载，支持外部脚本及取消，不依赖全放行或研发身份，禁止跨目录写 | G4+G7，不安全则停交付 |
| SC31 待办 | K · SC30 | `app/routers/cortex_agent.py`、`app/services/cortex_agent_service.py`、`tests/test_cortex_apply_admin.py` | 盘点 `/v1/code/bundle` 和 `/v1/code/apply-loop` 外部消费者，保留管理员校验，旧调用明确返回不支持，普通对话不受影响 | G5，身份不明保留兼容壳 |
| SC32 待办 | K · SC31 | `app/services/autofix_service.py`、`tests/test_autofix_git.py` | 系统修复按所选后端判别，运营后端明确不支持，研发后端按用户选择处理，不自动付费切换 | G5，停自动修复 |
| SC33 待办 | K · SC32 | `app/services/source_fix.py`、`app/routers/connections.py`、`tests/test_source_fix.py` | 来源修复的直接路由与界面同验，保留健康检查，禁止以运营运行器接管研发修复 | G5，只报告原因 |
| SC34 待办 | K · SC33 | `app/services/bots/assign.py`、`app/services/bots/execution.py`、`tests/test_bots_triggers_git.py` | `Git`研发卡不派给`Cortex`，运营卡和宿主程序卡可继续。旧卡重试不得绕行 | G3+G5，暂停存疑卡 |
| SC35 待办 | C · SC34 | `cortex_agent/tools_general.py`、`tests/test_read_file_range.py`、`tests/test_tools_general.py` | 拆开工程索引与业务文件依赖，授权读写、列目录、`glob`和`grep`可用。宿主会话分组不变，路径越界失败 | G4+G5，保留旧文件兼容读 |
| SC36 待办 | C · SC35 | `cortex_agent/service.py`、`tests/test_service_code_workspace.py`、`tests/test_service_readiness.py` | 解除服务对编码与工程模块的直接依赖，核对声明和兼容壳。旧代码和源码索引请求明确不支持，旧会话仍可读 | G1+G5，回退兼容服务并封闭研发入口 |
| SC37 待办 | C · SC36 | `cortex_agent/subagents.py`、`cortex_agent/agent_tools.py`、`tests/test_subagent_roles.py` | 退役`coder`、`code_explorer`与`apply_agent_changes`。清理克隆及注册依赖，旧角色不能回退为其他角色，五运营角色仍可派发 | G3+G5，保留只读运营名单 |
| SC38 待办 | C · SC37 | `cortex_agent/tools_general.py`、`cortex_agent/agent_tools.py`、`tests/test_code_nav_tools.py` | 退役`code_search`、`code_symbols`、`code_impact`、`code_apply_patch`、`run_tests`、`code_repair`。注册与直接分派同步验证，运营运行器仍可调用 | G4+G5，禁止旧入口执行 |
| SC39 待办 | C · SC38 | `cortex_agent/agent_loop.py`、`cortex_agent/tool_deferral.py`、`tests/test_agent_discipline.py` | 清理研发身份、默认提示、发现与旧缓存，七个工具均不可见不可调。历史事件可展示，业务工具仍可查 | G3+G5，清空失效授权并重验 |
| SC40 待办 | C · SC39 | `cortex_agent/cli.py`、`cortex_agent/cli_code.py`、`tests/test_code_agent.py` | 从命令、帮助与启动依赖退出研发和`Git`流程。历史请求给出明确提示，独立运营 CLI、真实终端和流式均可用。改后屏蔽全部编码模块，复验服务与 CLI 冷启动及传递导入 | G5+G6，保留无执行能力的兼容提示 |

## 兼容验证与逐项核销

| 卡号 · 状态 | 仓 · 依赖 | 交付文件 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|---|
| SC41 待办 | C · SC40 | `tests/test_session_import.py`、`tests/test_session_stats.py`、`tests/test_context_sessions.py` | 只读核查旧会话升级、分页、引用和用量。重复导入不覆盖，损坏记录不得伪造恢复，回退版本仍能读取旧副本 | G6，停止数据迁移 |
| SC42 待办 | K · SC41 | `tests/test_frozen_agent_serve.py`、`app/tests/test_agents_cortex.py`、`tests/test_token_usage_accounting.py` | 只读核验内置启动、经典`WebSocket`、`stream-json`、登录和历史用量。进程未停不能报升级成功，断连不误取消 | G6+G7，保留前一兼容包 |
| SC43 待办 | C · SC42 | `tests/test_vision_tiers.py`、`tests/test_knowledge_retrieval_fusion.py`、`tests/test_packaging_builtin_model.py` | 只读基准对照同机`CPU`、相同多语样本、无模型与有模型。记录召回、引用、视觉档位、包体、峰值内存、启动和任务耗时。缺等价性或收益不清不移除 | G6，保留已有实现 |
| SC44 待办 | C · SC43 | `tests/test_mcp_chat_tools.py`、`tests/test_mcp_resources_prompts.py`、`tests/test_skills.py` | 只读检查直连、中转、外部启动器、授权资源和技能挂载。撤权后无调用，孤立`HTTP`零命中不足以下线 | G3+G6，保留协议兼容 |
| SC45 待办 | C · SC44 | `scripts/check_constitution.py`、`tests/test_service_readiness.py` | 明确区分过渡与终验并检查遗留项及消费测试。模拟缺测试、空收集、扩大豁免或仅新层通过不得给终验成功 | G1，保留双套验证 |
| SC46 待办 | C · SC45 | 只读验收 | 只读逐项核销研发文件和旧豁免。列出残余导入、帮助、测试、用户数据、替代及回退证据。发现任一消费者未迁移则阻断该项 | G5+G6，保留未核销项 |
| SC47 待办 | K · SC46 | 只读验收 | 只读核验原生、外部、桌面、旧版本和独立安装联调。实测可下载、取消与回滚，权限拒绝后无替代调用，源码注入不算安装验证 | G7+G8，不切换部署 |
| SC48 待办 | C · SC47 | 只读验收 | 只读终验全部卡片、19项业务场景及两仓回归。演练回到上一可用版本，复核授权、会话、账本与未决动作无重放。任一缺证不得签发 | G8，不打标不开下一阶段 |

## SC23–SC27 通用执行直接复验

- 在隔离目录放两个合成 CSV，各一行表头和一条记录，指标分别为 3 和 6。授权主线用 `run_command` 调临时 Shell 或非预置 CLI，再用 `run_python` 复算 4 个物理行、2 条记录、合计 9。用 `run_script` 做两次只读回调，模型仅收到汇总，嵌套 `run_python` 被拒。
- 模拟回环 API 单次返回的合计字段为 37。计划模式断言请求数 0，获准的通用运行器断言请求数 1、合计 37。记录网络目标、作用域、任务号、预算和退出状态。额外模拟无沙箱、越权、超时及后台读停。仅复用合成样例，真实权限隔离和业务结果仍需验证。

## 退役与签发

SC46 为逐项审查。需物理删除时先报单项路径、无必要引用证据、旧测试处置和回退方案，另获明确批准后再单独拆片，每片至多三个文件，复跑对应组与消费者。禁止整批删除旧模块或 `tests/`，未完成必需迁移时停止终验。保留兼容项须有明确理由、责任人与复测条件。

SC48 仅输出脱敏验收记录和剩余风险。全部通过后另获明确批准才可本地打 `v2.0-clean-baseline`，不得自动发布或启动 Stage B。
