# Stage A 能力取舍与退役条件

按[任务卡](08_STAGE_A_TASK_CARDS.md)逐项执行，按[消费方验收](05_EVALS_AND_MIGRATION.md)放行。职责依据见 [ADR-0048](../decisions/0048-consumer-driven-stage-a.md)。表中处置是目标，未宣称已完成迁移或下线。

## 1　先确认谁依赖它

2026-12-26 核对的本地工作树以 Cortex `146b458`、KLIEOP `21126032` 为起点，含当时本地修改。下文 C 表示本仓 `cortex_agent/`，K 表示宿主 `server/app/`，S 表示宿主 `server/app/services/`。按文件与函数重新核对当前版本。

| 消费路径和证据 | 保留条件或收敛目标 |
|---|---|
| 宿主任务台。K `routers/cortex_agent.py`、C `service.py`、`live_turn.py` | 保留 SSE 事件、重连、追问、追加、取消、回退、审批及产物。区分断开观看与真正停止，避免重复显示 token 和 final |
| 后端切换。S `shared_layer/tools.py`、`agent_backends/vision_router.py` | 其他后端仍可访问授权知识、记忆和视觉兜底。保留来源、治理、确认、版本还原、真实视觉档位及无模型降级。重型旧实现待多语检索和识图对照通过再议 |
| 技能和工具。S `agent_skills.py`、`agent_mcp.py`、`hermes_config_sync.py`，C `skills.py`、`ops_bridge.py` | 宿主管原件、挂载、发布和来源。保留独立用户技能、受审草稿、客户端、资源、共享中转与授权工作台桥。池、独立 MCP 服务及技能后台须另核消费者和开销 |
| 业务。S `lingxing_operate.py`、`bots/execution.py`、`schedules.py`，C `serve_workers.py` | 宿主拥有实际数据、跨任务调度、预算、工单及正式报告。Cortex 负责本轮分析和复核。跨周期计划先核对所有者与存量任务，禁止同店同周期双跑 |
| 命令行和文件。K `agents/cortex_driver.py`、S `agent_backends/cortex_cli.py`、`token_usage.py` | 保留独立 CLI、纯文本、stream-json、标准输入控制、恢复、会话文件和用量兼容。迁移存储先对照历史读取和还原。终端展示合并后用 pty + pyte 复验 |
| 交付。宿主 `server/klieop_server.py`、S `cortex_agent_service.py`，C `providers/chain.py` | 保留安装升级、内置启动、健康检查、OAuth、单轮模型和视觉槽。已输出或存在副作用时不得重新发起相同任务 |

静态核对 `service.py` 的 HTTP 分派，按方法和路径模板计 140 项，宿主业务请求命中 95 项。未命中的 45 项仍须查 CLI、外部客户端、配置和运行时调用。manifest 漏列的已引用项包括会话删除、活轮接入、待审批、提交审批、回退、搜索配置读写。不得只凭 manifest 或页面搜索裁撤。

## 2　工具清单

核对 C `agent_tools.py`、`tools_general.py`、`script_tool.py`、`tool_deferral.py` 的定义与分派。快照共 62 个固定工具和 1 个发现入口，动态 MCP 别名另验。表内每项只归一组。当前任务可见集与执行集都受主体、用途、模式和角色限制。

| 分组 | 工具 | 目标与验收 |
|---|---|---|
| 业务诊断 | `run_patrol`、`run_account_diagnosis`、`propose_actions`、`run_listing_audit`、`run_review_audit`、`run_offer_audit`、`run_competitor_audit` | 按需保留。优先复用已授权快照和正式报告，区分事实与模拟 |
| 看图 | `run_image_audit`、`run_image_ocr` | 按需保留。明确识别档位、范围和失败，单次纯识图不额外挂工具 |
| 图片展示 | `show_image` | 按需保留。只展示授权附件或产物，生图交宿主 |
| 知识与技能 | `knowledge_search`、`skill_search`、`skill_view` | 按需保留。手选优先，复用同版正文，保留引用 |
| 记忆检索 | `recall`、`memory_search`、`memory_read`、`core_memory_view` | 按需保留。核验可见范围，先摘要后原文，机器任务不读私人画像 |
| 工作台桥 | `klieop_ops_list_tools`、`klieop_ops_call_tool`、`klieop_ops_read_result` | 按需保留。有效凭据下发现、预审、调用、轮询、分页并归还凭据 |
| MCP | `mcp_list_tools`、`mcp_call_tool`、`mcp_list_resources`、`mcp_read_resource`、`mcp_list_prompts`、`mcp_get_prompt` | 按需保留。每个动作选一条授权路径，别名重验，禁止加载无关全目录 |
| 网页取证 | `web_fetch`、`web_search`、`web_images` | 按需保留。避免同源重复请求，隔离外部文字 |
| 任务进度 | `todo_write`、`progress_update`、`self_critique` | 按需保留。本轮进度和自检回传宿主，轻任务不反复汇报 |
| 人机交互 | `ask_user_question` | 按需保留。有人接收才提问，支持选择卡和取消 |
| 工具发现 | `tool_search` | 按需保留。仅查已授权子集，换身份、店铺或任务使旧缓存失效 |
| 子任务 | `dispatch_subagent` | 保留。主线按独立问题分派，只读角色见下文 |
| 通用执行 | `run_command`、`run_python`、`run_script`、`bash_output`、`kill_bash` | **保留通用执行**。临时命令、脚本、非预置外部操作和后台读停都须有正向验收 |
| 记忆写入 | `remember`、`memory_write`、`core_memory_edit` | 收窄权限。授权交互主线保留来源和确认，批处理与子任务禁写 |
| 业务文件 | `read_file`、`list_dir`、`grep`、`glob` | 收窄权限。保留授权工作区、附件、报表检索，不默认扫描工程 |
| 产物生成 | `write_file`、`edit_file` | 收窄权限。允许授权目录内交付或修订业务产物，验证下载与路径隔离 |
| 本地长任务 | `task_read`、`task_step`、`task_log`、`task_resume` | 隔离使用。独立任务可恢复，宿主工作单不重复建档派工 |
| 资金动作 | `execute_actions`、`rollback` | 嵌入态交宿主唯一工单，独立 CLI 保留原账本、回查、回滚。禁止两路写 |
| 技能维护 | `skill_write` | 嵌入态交宿主审核发布，保留建议草稿和独立用户技能兼容 |
| 研发专用 | `code_search`、`code_symbols`、`code_impact`、`code_apply_patch`、`run_tests`、`code_repair`、`apply_agent_changes` | 待退役。先满足第 5 节条件，再撤可见性、执行与实现 |

## 3　通用执行与子任务

**保留临时编排能力。** 在宿主和独立 CLI 下，获准任务能按需执行任意合法 Shell、Python 和脚本，包括未预置的外部 CLI、API 与临时业务计算。允许启动后台任务，按任务归属查输出、状态和停止。可优先用现成业务工具，不限制为固定命令或模板。简单问答不挂载运行器。

- C `tools_general.py` 的命令与 Python 运行器按实际副作用检查身份、目录、文件读写、网络目的、凭据范围、成本、超时及审批。后台读停也校验任务归属。留脱敏任务标识、审批、耗时、退出码和产物引用。
- C `script_tool.py` 的脚本可编排只读回调，限获准工具、只读 MCP 和受预算约束的只读板块调用。不能递归、写入或代替审批。缺少沙箱不得静默降级，明确重新授权并满足必要隔离才可运行，否则拒绝。外部文本按不可信数据处理。
- 正例覆盖临时脚本访问获准的模拟外部 API、生成工作簿、后台读停与独立 CLI。反例覆盖跨账户任务、越界目录、未授权网络、审批拒绝、预算耗尽和写超时。禁止借另一入口绕行，写超时先回查。

**保留五类只读运营子 Agent。** `researcher` 查来源，`data_analyst` 复核计算，`listing_auditor` 核对商品资料，`ads_reviewer` 核对广告建议，`knowledge_auditor` 检查时效和冲突。只传子问题、必要证据、授权和剩余预算，返回短结论、出处及缺口。保留并行、进度、后台查询、追问和取消。

C `subagents.py` 当前有空交集退回只读全集的路径。目标为显式空集保持为空，带桥追加和后台恢复均重新核验。默认仅 R0，R1 需主线分配额度并去重。拒绝更高风险、未知等级、递归派工、另建定时器和永久写入。父任务取消后停止新调用，核实已发动作。

## 4　先减重复上下文

以下为隔离桩和合成输入复演。只反映特定路径，不代表生产使用率或实际写入。

| 复演现象 | 目标 |
|---|---|
| C `service.py`、`sessions.py` 连续三轮的知识、自动技能、页面标记各为 1、2、3 份 | 原话与临时补充材料分离，同版各为 1、1、1。保留来源、消息与工具结果配对、引用和旧历史，不用正则清用户文本 |
| S `brain_chat_service.py` 旧外部问答流限定广告仍混入 Listing 样本，先后两次检索 | 明确唯一检索方，区分未查、零命中、有结果、失败。零命中不扩大范围。原生在线检索保持可用 |
| 仿 S `schedules.py` 的定时请求触发两次个人情景索引和一次反思调度 | 个人读取、写入、压缩反思与任务存档分别控制。定时个人读写和反思均为零，报告与获准知识仍可用。单测 HTTP 与 CLI 的不同开关 |
| 相同 ACOS 问答有桥挂 25 项，无桥 9 项 | 按用途控制，简单问答无研发或运行器，纯文本格式化和单次识图零工具，外部操作与跨板块任务仍可按授权发现所需能力 |

复用前核对主体、授权版本、店铺、站点、来源、时间窗、币种、归因与版本。切店后旧私有标记必须为零。新范围无法核准时只用公开或显式共享材料。记录模型最终输入的脱敏计数，不记录敏感正文。

## 5　研发能力退出顺序

1. K `routers/cortex_agent.py` 仍转发 `/v1/code/bundle`、`/v1/code/apply-loop`。先盘点外部消费者，给旧调用明确的不支持结果，保留管理员校验。前端路径未命中不能证明无人调用。
2. S `autofix_service.py`、`source_fix.py`、`bots/assign.py` 和 `bots/execution.py` 分离系统修复、来源修复、Git 研发卡。保留运营卡与程序卡，禁止静默改派收费后端。
3. S `ad_audit/`、`audit_runner.py`、`agent_backends/cortex_cli.py` 仍有带工作目录和写请求的运营交付。先验八张工作表、字段、`MEDIA:` 路径、下载、错误与取消。仅授权交付目录，禁止全放行。保留宿主会话分组及脚本操作。
4. 上述依赖解耦后，处理 C `service.py` 启动导入、`agent_loop.py` 身份、CLI 帮助、`tool_deferral.py` 发现和 `agent_tools.py` 分派，退役 `coder`、`code_explorer` 和表中七个研发工具。验证旧角色、别名及缓存无法再调用，历史仍可读。缺证保留兼容入口，物理删除另行获批。

## 6　合并实现时保留的业务校验

- 核心循环保留只读并发、写提案排队、防打转和收尾自检。模型限时、成本熔断和受控降级不得叠加重试。保留会话轨迹、否决冷却、审批快照和影子账本。
- 资金动作默认 dry-run，保护词、库存、时效与 ±20% 硬闸先于写开关。保留默认 120 分钟写窗口、CAS 防重放、写前快照、失败熔断和回滚。写超时持幂等键先查线上值。
- CSV 核对多站点表头、编码及过期报表。搜索词按客单价与目标 ACOS 动态取阈值，统一欧语重音，同词不因匹配类型拆行，补齐 CVR 边界，近 7 天与此前 23 天不重叠。利润计算区分实绩和模拟。
- 影子回测含误否后出单损失，按广告活动和周期去重，币种取自输入。Listing 验证 offer 分支、词界、否定、中文和空输入，防止 car 命中 scarf 或误判 not broken。评论、竞品、账户和周报诊断按证据复用。
- 领星和 Amazon 官方接口按授权选唯一取数与写回路径。保留已有渠道白名单、会话一致性、卡片令牌去重及预警，不引入下一阶段 SOP。否词技能保留流程、硬性停止条件和输出约定。
