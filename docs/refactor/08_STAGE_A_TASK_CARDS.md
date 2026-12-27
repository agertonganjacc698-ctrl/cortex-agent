# 08　Stage A 验收合同与文件边界

**执行顺序、依赖、授权与状态只看 [TASK.md](../../TASK.md)。**本文按主题查 58 项验收要求，表序不代表排期。包、分层模块、CSV 离线提案、19 条基础 Eval、旧服务和旧测试均为已有资产，无需重新建壳。旧卡、静态调用数量、单次复演或行数达标均不授权删文件、切换生产、打标或启动 Stage B。

## 读卡与交接

- 每卡只做一个目标，列出的文件含测试且为改动上限。其余路径只读。需更多文件时先拆卡评审。只读卡（SC41、SC43、SC44、SC46、SC48）的路径只作核查。遇到缺陷或缺少正反例时先暂停，另立修复或测试片，回到原卡重验。
- C 指 Cortex 根目录。只验本仓，模拟宿主与替换 Agent，不依赖外部仓库、真实接入或 Codex 适配。先核实文件与版本，按[根规约](../../AGENTS.md)执行五步流并确认方案。
- **逐卡复测**按[05 第一节](05_EVALS_AND_MIGRATION.md)运行门禁、行内测试文件和 G 组命令。正反场景须补齐，未全部存在。用同一夹具复现并核验本端实际输出与模拟消费结果，不以测试文件存在或仅收集通过。复测列最后一项为失败处理。回退保留数据、审计和安全限制，禁止自动重放。
- 依据见[01 取舍表](01_CUT_AND_KEEP_MATRIX.md)与[02 架构](02_TARGET_ARCHITECTURE.md)。下文计数针对合成输入。外部接口用本机桩，禁止读取真实会话、调用收费服务或写店铺。

## 独立子片 · 不计入 58 个主项

每片按队列单独登记与验收。下列文件上限只适用于该子片，不能合并借用。子片通过后仍须在父卡重验。SC17-止写沿用 SC17 行的文件边界和既有迁移共测。

| 子片 | 文件上限 | 正反验收 | 复测与失败处理 |
|---|---|---|---|
| SC28-止重发 | `cortex_agent/executor.py`、`tests/test_mcp_write.py` | 按 [SC28 假执行器对照](../tasks/SC28.md) 验证成功去重、发前失败、回执丢失、审计失败、并发和重启。结果未知只回查，禁止换键重发 | G4 及 G7 的未决状态，保留原单并阻断有风险的执行路径 |
| A01-自验执行（E） | `cortex_agent/agent_tools.py`、`cortex_agent/tools_general.py`、`tests/test_parity_rest.py` | 仅私有入口。可信单一宿主、本次原始批准、实挂工具和同根隔离缺一拒绝。固定绝对解释器与 argv，无 shell、裸跑或挂载回退。保持显式只读行为和工具定义，不给 coder 增权 | [05 自验专项](05_EVALS_AND_MIGRATION.md) 与 G0/G3/G4/G5。回退 E0，旧路径持续封锁 |
| A01-自验收尾（F） | `cortex_agent/verify.py`、`cortex_agent/agent_loop.py`、`tests/test_reasoning_and_verify.py` | 先静证旧直达断开再接 E。读前限根，保留行为门、静审高危反馈和守卫预算。拒绝、异常、未跑及证据不足均不得宣称通过。核双循环和前后台收尾 | [05 自验专项](05_EVALS_AND_MIGRATION.md) 与 G0/G3/G4/G5。回退 F0，保留 E，继续封锁风险 |
| A02-轻探活 | `cortex_agent/service.py`、`tests/test_service_readiness.py` | 仅对明确请求就绪判断的调用返回轻量结果。核对本监听器直接响应与回环请求，首次及重复轻探均不加载模型、不建库、不触发索引、巡检或调度。未探测能力标未知。保留旧版完整深检 | G1，恢复原深检，禁止虚报就绪 |
| A02-调用方 | `cortex_agent/self_manage.py`、`tests/test_self_manage.py`、`tests/test_service_readiness.py` | 用临时回环监听器核实启动前检、等待轮询、免等待和已运行分支实际发出的请求及收到的字段。旧服务兼容返回完整快照须单列。拒绝错身份、重定向、鉴权失败和超时绕过 | G1，恢复旧调用路径，禁止重复启动 |

## 运行时与模型对照

M 卡遵循 [G0](05_EVALS_AND_MIGRATION.md)。先将旧接线正例固定在旧版夹具，再为目标版补正反例，不放松旧断言。旧行为、路径桩和真实效果分栏记录。缺少可比条件就标未验，不另建引擎。

每片动手前先按[可行性与复用](09_FEASIBILITY_AND_REUSE.md)对照相同输入、授权、质量、成本与失败样本。先查已有契约和实现，再查成熟上游与配置。只做已有能力确需的最小适配。缺证或无成熟适配则缩小范围或暂停评审，不让 AI 自研框架、引擎、鉴权或沙箱。记录证据即可，不把安装或引入依赖当作默认步骤。

| 编号 | 文件上限 | 正反验收 | 复测与失败处理 |
|---|---|---|---|
| M01 | `tests/test_service_routing.py`、`tests/test_use_tools_off.py`、`tests/test_runtime_parity.py` | 冻结 G0 题目、权限、可达证据、判据和预算。用“你好”复核 [F04a](../tasks/F04a-assessment.md) 的非流式 62、流式 0 个工具定义。固定双入口、桥接身份、工具开关与跨题缓存对照。历史数量仅作差距记录，缺实验臂如实列出 | G0+G1，冻结失败不比较 |
| A01 | `scripts/check_constitution.py`、`tests/test_service_readiness.py` | 以本仓现有工程模块为正例，纠正按文件名禁工程的旧规则。新增分层越界、逆向依赖、超行和扩大豁免仍须报错。禁止靠改名通过 | G1+G5，未对齐停后续改动 |
| A02 | `cortex_agent/service.py`、`cortex_agent/serve_workers.py`、`tests/test_serve_workers.py` | 复跑两张探活子片。分开计量进入服务循环前的初始化、轻探、完整深检和首个任务。授权后台按需只启动一次，外部同类服务运行时让位，取消可停。另记索引同步与记忆清理的文件、线程和耗时，需改 memory.py 则停下另批 | G1，恢复安全启动策略并停重复工作 |
| A03 | `cortex_agent/service.py`、`cortex_agent/context.py`、`tests/test_context_sessions.py` | 按 G0 逐轮捕获双入口模型实收的消息与工具，分别记录定义和实际分派。问候只带必要规则与相关对话，周转率定义零店铺数据，德国站断货须有目标 SKU、库存和销量窗口，缺在途日期明示未知。工具切换归 SC14 | G1+G2，停错误注入 |
| A04 | `cortex_agent/service.py`、`cortex_agent/agent_tools.py`、`tests/test_task_scope.py` | 按 05 同题夹具验证五层展开，逐次查授权摘要、命中定义、必要字段与引用。跨域取证不因首个关键词被锁死。历史换角、换店、撤权不沿用私有标记，授权内证据可展开 | G2+G3，隔离旧缓存 |
| A05 | `cortex_agent/agent_loop.py`、`cortex_agent/context.py`、`tests/test_midturn_compaction.py` | 同轮按步重选工具、证据与预算，无关历史和跨店标记为零。超限先去可选例子、无关历史、次要全文与非必要工具。保留安全、来源、取消及待回查，仍超限则停止 | G2+G3，拒绝缺约束请求 |
| A07 | `cortex_agent/agent_tools.py`、`cortex_agent/patrol.py`、`tests/test_plan_mode.py` | 对照 CSV、MCP 临时 CSV 和模拟领星巡检。只读返回结果或明确拒绝。核查 `rule_engine` 创建输出目录、临时文件、记忆和 `shadow.record` 写调用，新增均须为零，旧报告内容与摘要不变。另验获准留档。超出清单先另批子片，见 [A07](../tasks/A07.md) | G3+G4，关隐写路径 |
| A08 | `cortex_agent/agent_tools.py`、`cortex_agent/action_queue.py`、`tests/test_action_queue.py` | 比较提案前后队列和审计。只读预览不入队，授权入队仅一次，取消和重复调用不新增任务 | G3+G4，停入队并核账 |
| A06 | `cortex_agent/subagents.py`、`cortex_agent/agent_tools.py`、`tests/test_subagent_parallel.py` | 按需选授权模板，不固定拆解。子任务只收子问题、范围、证据与额度，只回摘要、引用和缺口。并发任务埋不同标记，禁止整段历史转发、横向泄漏或越权回传 | G2+G3，停派发 |
| M02 | `cortex_agent/guard_level.py`、`cortex_agent/agent_loop.py`、`tests/test_progress_narration.py` | 原第 4 条工具结果含提醒的断言留在旧夹具。目标提示单标来源，不改工具事实或用户原话。分别对照计划、回看和利润题下一步建议，允许反驳与改道。只减冗余，保留用户要求的计划、进度和强制检查 | G0+G3，无法单独开关则只记差异 |
| M03 | `cortex_agent/agent_tools.py`、`cortex_agent/thinking.py`、`tests/test_thinking.py` | 从可信建任务处标明来源，禁止仅凭静默、缺路由或用户自报识别子任务。旧夹具保留静默模拟正例。对照静默主轮问候与工作题、真实子任务及并发、下一轮的解析和最终请求。尊重显式设置与默认值，未知内部来源保守兼容，子任务与未知来源均不得改写共享主线设置 | G0+G1，保留已验配置 |
| M04 | `cortex_agent/providers/chain.py`、`tests/test_robustness.py`、`tests/test_thinking.py` | 对照直连、双成员首选与首事件前失败转备，检查实际成员最终参数。支持时传递显式及自适应值，并保持本地默认 high，`auto` 按提供方语义处理（本次 OpenAI 兼容样例省略），未知不伪造支持，已有输出或副作用禁止切换 | G0+G6，缺必需能力即停 |
| A09 | `cortex_agent/agent_tools.py`、`cortex_agent/agent_loop.py`、`tests/test_tool_dispatch_result.py` | 核对退出码、产物读回和动作状态。`ToolResult.ok` 为真但缺产物或返回业务错误不得报成功。异步受理保持待处理，写入未知不重发 | G4，标记未核实 |
| A10 | `tests/test_rule_engine.py`、`cortex_agent/evals/test_rules_ads.py` | 固定同一 CSV 和画像，对照 `rule_engine` 与 `amazon.rules_ads` 的分组、保护词、动态门槛和时间窗。记录不可比字段，未解释差异不合并 | G4，保留双链 |
| A11 | `tests/test_shadow.py`、`cortex_agent/evals/test_shadow.py` | 用同一后续报表区分旧影子机会估算与新规则效果判定。断言未到期、无效、LOSS 优先和跨活动不串账，禁止把模拟节省计作实绩 | G4，隔离口径 |
| A12 | `cortex_agent/git_workflow.py`、`tests/test_git_workflow.py` | 隔离本地仓核对分支、差异和获批本地写。预览与拒绝不改引用、索引或工作区，不连远端 | G5，保留只读 |
| A13 | `cortex_agent/code_review.py`、`cortex_agent/code_agent.py`、`tests/test_code_review.py` | 合成差异触发审查，正常改动不误报。核对 PR 草稿包含测试及风险，未获授权不推送、不开 PR、不合并或发布 | G5，停在草稿 |
| A14 | `tests/test_code_agent.py`、`tests/test_service_readiness.py`、`tests/test_serve_workers.py` | 同环境对照冷启动、普通请求与首次授权工程调用。检查加载与工具轨迹、峰值内存和耗时。普通请求无工程执行，授权调用可用，缺非必要依赖时主服务仍可探活 | G1+G5+G6，回退加载策略 |

M03 复跑 M01 和 G0 的 `tests/test_service_routing.py`，不修改该文件。若需改动 `skill_reflect.py` 等其他静默调用点，先按三文件上限另拆片评审，不并入 M03。

## 契约迁移前件

每行是独立 C 测试片，文件清单只含所列测试，路径相对 `tests/`。各片先复核引用与收集节点，缺其他断言或夹具就先补列独立前件。任何追加片都须列出仓、依赖、全部变更路径（含测试共 ≤3）、正反例、复测和失败处理。前件文件不能顺带并入已满三文件的主卡。

- 固定上一兼容版本和本卡目标版本或能力声明，分别建旧、目标夹具。旧版运行原正例，目标要有越权拒绝和授权运营、工程正例。由外部固定的契约选择夹具，禁止依据被测返回值调整期望、跳过、放宽或只改旧断言。后续卡沿用前件，逐次记录能力差异。
- 前件以旧实装保真、目标桩正反对照及当前实现差距记录交接。故意向普通请求泄漏工程工具或从获批请求移除必要工具时均须检出。桩通过只验测试设计。每次均执行 [05](05_EVALS_AND_MIGRATION.md) 的逐片门禁、行内测试、迁移共测和 G3–G6。切换时同批验证固定旧版与目标实装，核实加载路径、声明、发现、实际分派和副作用。旧正例丢失或目标不符均不切换，保留前版并关闭不安全入口。

| 测试 ID 与目标 | 测试片范围 | 旧版证据与目标实测 |
|---|---|---|
| T14 → SC14 | `test_runtime_parity.py` | 保留工具发现、次轮缓存、嵌入与独立模式的旧正例。用目标桩检出问候多带工具、越权发现及授权诊断缺工具。复用 M01 输入，实装切换由 SC14 验 |
| T16 → SC16 | `test_runtime_parity.py` | 保留同会话加载与去重，目标授权范围内次轮命中，撤权或换店后发现、缓存、直接调用均拒绝 |
| T17 → SC17 | `test_subagent_roles.py` | 旧空交集回退只留旧夹具。目标显式空集不得取默认工具，五运营角色可按授权读 |
| T36 → SC36 | `test_retrieval_service.py`、`test_service_code_workspace.py` | 保留 `code_agent=True`、manifest 与 OpenAPI 中 `/v1/code/bundle` 的正例。能力声明不授予执行权，授权工作区可读，越界拒绝 |
| T37 → SC37 | `test_parity_rest.py`、`test_subagent_roles.py` | 保留 `coder` 与 `apply_agent_changes` 的隔离正例。`code_explorer` 无写权限，应用前拒绝基线漂移，五类运营角色不获工程权限 |
| T38a → SC38 | `test_subagent.py`、`test_runtime_parity.py`、`test_parity_rest.py` | 保留 `code_search`、工程发现与次轮授权缓存和沙箱 `run_tests` 正例。普通模式不能命中旧缓存，运营检索仍可用 |
| T38b → SC38 | `test_code_edit_tools.py`、`test_code_nav_tools.py` | 保留修改与导航正例。按各自权限逐一测六个工程工具的发现和直接执行，未授权文件无变化，业务汇总仍可用 |
| T40 → SC40 | `test_code_agent.py`、`test_service_readiness.py` | 保留授权 CLI 工程命令、帮助与冷启动正例，普通问答不附工程上下文，未批不得写。A14 另验加载成本 |

## SC01 核对范围

仅在本仓对照 `cortex_agent/service.py` 的 HTTP 分派和 `manifest()`。按方法和去查询串的模板去重，动态段统一为 `{id}`。2026-12-26 工作树有 140 条实现、128 条声明、95 条宿主匹配。这些历史数字仅供定位。将下表七项固化为本仓历史请求夹具，记录当前差异和版本，不按历史总数验收。

| 方法 | 当时已被宿主引用但未列入 manifest 的路径 |
|---|---|
| DELETE | `/v1/chat/sessions/{id}` |
| GET | `/v1/chat/sessions/{id}/live`、`/v1/chat/permissions/pending`、`/v1/config/search` |
| POST | `/v1/chat/permission`、`/v1/chat/rewind`、`/v1/config/search` |

历史另有五项声明差异，含 `/v1/health`（与 `/health` 同一分支）和四项渠道路由，不能据此下线。SC19 用本地桩核对 `/api/cortex-agent-bridge` 下的 tools、prepare、call、task、result、release。

## 冻结消费者基线

| 编号 | 文件上限 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|
| SC01 | `tests/test_service_readiness.py` | 冻结上述七项历史请求、路由和声明。夹具验证已实现未声明项可识别，模拟缺路由报差异 | G1，基线不清停止迁移 |
| SC02 | `cortex_agent/service.py`、`tests/test_service_readiness.py` | 对照七项夹具，仅补仍实现且漏列的声明。原有响应与错误不变，动态路径、别名、方法及权限分别验，错误方法不得误匹配 | G1，保留原服务和差异清单 |

## 个人记忆与临时上下文

| 编号 | 文件上限 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|
| SC04 | `cortex_agent/service.py`、`tests/test_memory_serve_wiring.py` | 仿定时请求带桥并留报告和知识，个人情景索引与反思调度由`2/1`降到`0/0`，画像标记零。授权个人对话仍可召回 | G2，关闭受影响的私有路径 |
| SC06 | `cortex_agent/context.py`、`cortex_agent/memory_reflect.py`、`tests/test_memory_reflect.py` | 压缩和异步反思复核用途。定时与批处理无隐式写，授权人工整理仍可用 | G2，暂停后台反思 |
| SC09 | `cortex_agent/service.py`、`cortex_agent/agent_tools.py`、`tests/test_task_scope.py` | 现有用例仅证项目选择。补测流式与非流式，按既有可信授权限定工具，不假设新增字段。同目录名、同 ASIN 或自报身份不能授权，范围缺失拒绝私有请求 | G2，仅公开或显式共享 |
| SC10 | `cortex_agent/service.py`、`cortex_agent/memory.py`、`tests/test_memory_auto_recall.py` | 两账号两店交叉请求无旧店私有标记，授权内可查可确认。显式授权的旧共享入口仍可用，禁记忆时手动工具也不能读写 | G2，隔离存疑记忆 |
| SC11 | `cortex_agent/service.py`、`cortex_agent/sessions.py`、`tests/test_context_sessions.py` | 连续三轮固定证据、技能和页面，模型输入同版标记各从`1/2/3`变为`1/1/1`。已给检索结果不重查，零命中不扩域。保留原话、工具配对与回退，不可辨旧记录隔离重开 | G1+G2，旧历史只读 |
| SC13 | `cortex_agent/skills.py`、`cortex_agent/service.py`、`tests/test_skills.py` | 内置、用户和挂载技能按来源、`ID`、版本选一次。手选优先，同版宿主正文不重复，换版失效，用户格式不改 | G2，退回手选原件 |

## 按需工具、子任务和预算

| 编号 | 文件上限 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|
| SC14 | `cortex_agent/service.py`、`cortex_agent/tool_deferral.py`、`tests/test_use_tools_off.py` | 复跑 G0 工具矩阵。默认问候双入口零定义、零调用，显式禁工具全题生效。概念问答无运行器、研发或无关写入口，授权跨域任务仍能发现所需工具，发现不授予执行权。ACOS 有桥 25、无桥 9 仅为旧样本 | G0+G3，保留授权正例，关闭越权路径 |
| SC16 | `cortex_agent/agent_tools.py`、`cortex_agent/tool_deferral.py`、`tests/test_tool_dispatch_result.py` | 发现、缓存与 MCP 别名限授权交集，分派再验动作权限和审批。换店、换任务、撤权后旧命中失效，空集保持空，允许合法跨板块请求 | G3，拒绝失效工具 |
| SC17 | `cortex_agent/subagents.py`、`cortex_agent/agent_tools.py`、`tests/test_subagent_roles.py` | 保留`researcher`、`data_analyst`、`listing_auditor`、`ads_reviewer`、`knowledge_auditor`。五角色逐项测只读、无递归、无记忆写，显式空集不扩权。`data_analyst` 巡检和提案已复现隐写，止写子片先隔离或拒绝有写风险的调用。T17、SC16、A05、A07、A08 均通过后，仅在 SC17 正式切换时按项复验纯读再开放。缺证继续关闭，保留获准主线 | G3，阻断越权分派 |
| SC18 | `cortex_agent/bg_agents.py`、`cortex_agent/agent_tools.py`、`tests/test_subagent_parallel.py` | 独立问题可并发并返回短结论和证据。可查进度、追问、取消。恢复重验主体、店铺、桥及预算，取消后无新调用 | G1+G3，停新派发并留痕 |
| SC19 | `cortex_agent/ops_bridge.py`、`cortex_agent/agent_tools.py`、`tests/test_ops_bridge_v2.py` | 子任务默认`R0`，主线明确分配额度才可用`R1`。独立复核同快照不重复取费，`R2`以上与未知风险拒绝 | G3，退至R0 |
| SC22 | `cortex_agent/serve_workers.py`、`cortex_agent/schedule.py`、`tests/test_schedule_store.py` | 模拟任务归属，宿主管理的任务本端不重复触发。独立`CLI`原计划可读、可暂停恢复，归属未知不执行 | G2+G6，停重复触发并保留数据 |

## 通用外部执行与资金防线

| 编号 | 文件上限 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|
| SC23 | `cortex_agent/tools_general.py`、`cortex_agent/sandbox.py`、`tests/test_exec_sandbox.py` | 保留`run_command`和`run_python`，允许临时任意合法`Shell`、`Python`、脚本调用非预置外部`CLI`和网络`API`。见下方回环样例。缺必要隔离、越界路径与未授权目的拒绝 | G4，关闭不安全分支 |
| SC24 | `cortex_agent/script_tool.py`、`cortex_agent/tools_general.py`、`tests/test_runtime_parity.py` | 保留`run_script`只读回调。两次读取只回汇总，嵌套`run_python`、写入或递归被拒。`bwrap`不可用需验证门控和隔离要求，不静默放宽 | G4，不满足则拒绝运行 |
| SC25 | `cortex_agent/tools_general.py`、`cortex_agent/agent_tools.py`、`tests/test_tools_general.py` | 后台进程绑定账户、会话、所有者、任务和工作区。`bash_output`可读增量，`kill_bash`可按审批停止。跨会话或跨账户均拒绝枚举、增量读取和停止，超时取消后核实真实进程 | G4，停新建并核查存量 |
| SC26 | `cortex_agent/tools_general.py`、`cortex_agent/ops_bridge.py`、`tests/test_ops_bridge_v2.py` | 宿主拒绝、额度耗尽或待回查时，直接命令、脚本、`MCP`与外部`CLI`均不得重发同一动作。无预置工具的获准操作仍可用 | G3+G4，留原单回查 |
| SC27 | `cortex_agent/cli.py`、`cortex_agent/permission.py`、`tests/test_approval_tiers_and_context.py` | 独立`CLI`可按本地授权运行临时脚本并读停后台。不继承宿主凭据，不自动全放行。验证审批拒绝后零副作用 | G4+G6，保留本地只读 |
| SC28 | `cortex_agent/agent_tools.py`、`cortex_agent/executor.py`、`tests/test_approval_flow.py` | 复验 SC28-止重发。审批认领、会话领星和 MCP 分别验同单防重与未知回查。模拟已授权宿主工单，本端不另立单，缺授权拒绝，独立路径仍可预演与核账。幅度、保护词、库存、时效在写开关前检查，重复点击只执行一次，超时待回查。补 G7 未决状态交接 | G4+G7，关闭写开关 |

## 本端交付与工程授权

[SC28](../tasks/SC28.md) 在 `tests/test_approval_flow.py` 补取消、待处理和结果未知三类交接断言。SC35 在 `tests/test_tools_general.py` 补合成八表 XLSX 与替换交接，按 [G7](05_EVALS_AND_MIGRATION.md) 核对模拟宿主实际收到的材料。用授权临时脚本生成八张工作表，复开核对表名和字段、`MEDIA:` 引用、模拟下载和取消。缺页、路径越界、失效链接或仅有私有路径均不通过。两片各自验证停用 Cortex 后替换 Agent 桩零回调、零重放，不要求宿主迁移。

| 编号 | 文件上限 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|
| SC35 | `cortex_agent/tools_general.py`、`tests/test_read_file_range.py`、`tests/test_tools_general.py` | 拆开工程索引与业务文件依赖，授权读写、列目录、`glob`和`grep`可用。验证八表与可读交接，路径越界失败 | G4+G5+G7，保留旧文件兼容读 |
| SC36 | `cortex_agent/service.py`、`tests/test_service_code_workspace.py`、`tests/test_service_readiness.py` | 验证 `/v1/code/bundle`、`/v1/code/apply-loop`、源码索引与工作区契约。模拟修复请求，授权正例返回证据。无权、越界或缺批准无写入、改派或收费 | G1+G5，停越权路径 |
| SC37 | `cortex_agent/subagents.py`、`cortex_agent/agent_tools.py`、`tests/test_subagent_roles.py` | `code_explorer` 只读，`coder` 仅获准克隆内可写。`apply_agent_changes` 另验主线同意、基线和目标，批准后仅应用所审差异。拒绝或冲突不改原树 | G3+G5，隔离候选差异 |
| SC38 | `cortex_agent/tools_general.py`、`cortex_agent/agent_tools.py`、`tests/test_code_nav_tools.py` | 授权工程模式逐项验证 `code_search`、`code_symbols`、`code_impact`、`code_apply_patch`、`run_tests`、`code_repair`。只读不得修改，普通模式不可调用，运营运行器可用 | G4+G5，冻结异常分派 |
| SC39 | `cortex_agent/agent_loop.py`、`cortex_agent/tool_deferral.py`、`tests/test_agent_discipline.py` | 工程模式按步骤提供七工具与必要上下文，普通模式不加载。检验模式切换后提示、别名、缓存和直接调用，工程历史可按权限读 | G3+G5，清失效缓存 |
| SC40 | `cortex_agent/cli.py`、`cortex_agent/cli_code.py`、`tests/test_code_agent.py` | 保留 CLI 通用开发、审查和 Git 路径，授权隔离正例可用，未批准不落盘。运营 CLI、真实终端和流式均可用 | G5+G6，回退入口 |

## 兼容验证与逐项核销

| 编号 | 文件上限 | 交付与正反验收 | 复测 · 失败处理 |
|---|---|---|---|
| SC41 | `tests/test_session_import.py`、`tests/test_session_stats.py`、`tests/test_context_sessions.py` | 只读核查旧会话升级、分页、引用和用量。重复导入不覆盖，损坏记录不得伪造恢复，回退版本仍能读取旧副本 | G6，停止数据迁移 |
| SC43 | `tests/test_vision_tiers.py`、`tests/test_knowledge_retrieval_fusion.py`、`tests/test_packaging_builtin_model.py` | 只读复用 A02 数据。同机 CPU、同多语样本对照有无模型，分测首检索和首图识别、从启动到首个正确结果、峰值与稳定内存、实际包体、召回、引用及视觉降级。保留显式共享检索和视觉兜底，缺等价性或收益不移除 | G6 及 SC43 专项，缺证保留现有实现 |
| SC44 | `tests/test_mcp_chat_tools.py`、`tests/test_mcp_resources_prompts.py`、`tests/test_skills.py` | 只读检查直连、中转、外部启动器、授权资源和技能挂载。撤权后无调用，孤立`HTTP`零命中不足以下线 | G3+G6，保留协议兼容 |
| SC45 | `scripts/check_constitution.py`、`tests/test_service_readiness.py` | 全仓终验覆盖旧实现、工程模式、调用契约和全部回归，不放松新分层目录、体量与依赖限制。缺测试、零收集、扩大豁免、仅新层通过均不得成功 | G1+G8，演练不签发 |
| SC46 | 只读验收 | 只读逐项核销旧豁免，核对工程与运营入口、导入、授权、回归和回退证据。保留合法兼容实现，未解释的豁免阻断终验 | G5+G6，列缺口 |
| SC48 | 只读验收 | 逐项核查全部 58 项和所有已批准子片的验收证据，包括零代码改动项、G0 缺口、19 项业务场景、本仓回归及模拟交接。演练回到上一可用版本，复核授权、会话、账本与未决动作无重放。任一缺证不得签发 | G8，不打标不开下一阶段 |

## SC23–SC27 通用执行直接复验

- 在隔离目录放两个合成 CSV，各一行表头和一条记录，指标分别为 3 和 6。授权主线用 `run_command` 调临时 Shell 或非预置 CLI，再用 `run_python` 复算 4 个物理行、2 条记录、合计 9。用 `run_script` 做两次只读回调，模型仅收到汇总，嵌套 `run_python` 被拒。
- 模拟回环 API 单次返回的合计字段为 37。计划模式断言请求数 0，获准的通用运行器断言请求数 1、合计 37。记录网络目标、作用域、任务号、预算和退出状态。额外模拟无沙箱、越权、超时及后台读停。仅复用合成样例，真实权限隔离和业务结果仍需验证。

## 兼容与签发

SC46 为逐项审查。需物理删除时先报单项路径、无必要引用证据、旧测试处置和回退方案，另获明确批准后再单独拆片，每片至多三个文件，复跑对应组与本仓契约测试。禁止整批删除旧模块或 `tests/`，未完成必需迁移时停止终验。保留兼容项须有明确理由、责任人与复测条件。

SC48 仅输出脱敏验收记录和剩余风险。全部通过后另获明确批准才可本地打 `v2.0-clean-baseline`，不得自动发布或启动 Stage B。

## 另列方向的验收边界

以下均无自动实施权。F04 的评估、契约、原型与决策范围见 [F04](../tasks/F04.md)。每项先过 [09 复用评估](09_FEASIBILITY_AND_REUSE.md)，比较同题结果、成本、许可、维护和回退。仅在成熟方案可配置或能最小适配且收益明确时提请立项。获准后再拆出文件范围明确的独立切片，每片至多三文件。记录脱敏输入版本、操作结果和回放证据，不收集凭据、私有推理或跨任务隐私。

| 候选 | 前提与交付 | 通过条件与阻断 |
|---|---|---|
| F01 Workflow | 按 [03 样例](03_AMAZON_CHAIN_SPEC.md) 在成熟方案中组合已注册节点，参数化店铺、窗口、权限、预算与版本，正式流程归宿主治理 | 同题回放旧版与候选，验证保护词、补偿、中断恢复、幂等和费用。升级后重测，旧版停派、清缓存、核在途并可回退。缺节点或未审不得发布 |
| F02 能力构建与进化 | 按 [06](06_DUAL_LOOPING_SYSTEM.md) 区分八类资产和进化 L1–L4。先查重复任务与净收益，再验证隔离候选、独立审批、版本发现与撤销 | 用失败样本、成本和 7–14 天获准业务观察复核。模型升级重跑 G0，缺日志或未到期不算成功。失效候选按审批撤回并复验回退。内核、权限、自身变更必须独立审核及人类明确批准，禁止自改生产 |
| F03 可选外部 Agent | 以 G7 为基线，先验已有开放契约。另获环境与接入授权后，才可验证 Codex 等可选接入 | 无 Cortex 回调、无重放、授权材料可复核。缺实测只保留模拟结论，外部不可用不得丢失宿主成果 |
| F04 Rust 组件与原生嵌入 | 只读评估比较 Python、成熟组件及不改方案。冻结七类可移植契约，另批后只测单组件，无须先建 Workflow | 固定负载比较冷启动、峰值内存、尾延迟、事件、授权和副作用。禁双写。等价且净收益明确才提请混合或迁移，生产切换须全验和另批，保留独立 CLI 和开放接入。未达标保留 Python |
