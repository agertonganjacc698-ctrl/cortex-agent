# 09　先验证必要性，再选择成熟方案

2026-12-26 · 适用于[目标架构](02_TARGET_ARCHITECTURE.md)、[验收](05_EVALS_AND_MIGRATION.md)和[验收范围](08_STAGE_A_TASK_CARDS.md)。顺序与状态只看 [TASK.md](../../TASK.md)。

**保留 Python，先解决相同问题从不同入口进入时携带的材料和工具不一致。** 当前证据支持 Stage A 在本仓复用路由与延迟发现，尚不足以引入第二套 Agent 框架、工作流引擎或全面改用 Rust。先评估 Rust 可行性，保留 Python 作为对照与回退。Stage B 单独启动。

## 一、先证明简单方案不够用

每张卡先写预期收益、能推翻它的反例和停止条件。按下表顺序核对，满足要求就停。记录选中的路径、证据与放弃其他方案的原因。

| 核对对象 | 可接受的结论与边界 |
|---|---|
| KLIEOP 已授权契约 | 有现成快照、节点或结果就消费，不访问宿主仓、不复制业务系统。缺权限即停 |
| 本仓实现 | 用既有规则、路由、工具或配置直接完成。已满足则仅补验证 |
| 模型原生能力 | 实际请求与回包证明适用才选用。不得叠加同一步搜索、压缩或重试，模型不能代替授权和执行验收 |
| 现有依赖与成熟官方实现 | 优先已有依赖，其次验证成熟 SDK 的版本、许可、平台、供应链与维护成本。未获批准不得新增依赖 |
| 必要适配或暂停 | 仅对可复现的契约差异做最小映射，保留原始状态与错误。禁止用适配层吞掉未知写入、复制审批账本或绕过隔离。无安全路径则缩减或暂停 |

例如，先测探活和首次使用，再判断是否要调整加载。Python 的本地检索、视觉后端、Git 协作和 MCP 服务暂缓深改，仍要验证授权、质量与现有消费者。暂缓不能成为放任只读隐写或遗漏回归的理由。

1. **先用已有契约。** KLIEOP 管业务事实、正式资产、授权和进化治理。优先复用获准快照、注册节点和本仓确定性规则。能直接算出的任务允许零次模型调用。宿主材料不足就说明缺口，不另建业务系统。
2. **再用最小推理。** 语义判断先测单 Agent。七种模式和十一类角色只是候选分类。仅权限隔离或独立取证要求才拆角色。对照单 Agent 的正确率、遗漏、泄漏、延迟和费用，无可复核净收益就不增加编排。隔离是硬要求时，禁止让单 Agent 合看受限材料，无法安全拆分则停止。
3. **先配置，后适配。** 查现有实现和成熟上游的公开接口。只允许经批准、由失败样例证明必要的最小适配，例如字段映射、事件转换与授权衔接。禁止让 AI 自研通用编排、工作流引擎、认证或沙箱。复用仍有适配和维护成本。无成熟安全路径则缩小范围、阻断或延期。
4. **工程能力按需显露。** 普通产品入口不挂工程提示、工具和角色。授权模式保留代码导航、隔离克隆、测试、审查与 PR 草稿。主线应用、分支与提交、推送、开 PR、合并和发布分别授权。不扩建远程开发平台。保留授权 Shell、Python、脚本与后台读停，不得借此绕过隔离、预算、收费确认、写开关或资金硬闸。

## 二、哪些判断已有证据

**本机复演**只证明特定输入和路径。**官方资料**只说明上游提供什么。**候选假设**须做同题实验。输入缩短不能证明回答更好。

### 首要失败项 · 只读子任务产生本地写入

断网、空 HOME、无桥凭据、`plan_mode=True`。用合成 12 行 CSV 和模型桩驱动实际 `dispatch_subagent` 派发给 `data_analyst`。在同一目录按下表顺序运行，未发生外部写入。

| 本轮调用 | 累计 Markdown 报告数 | 本轮 `memory.record_run` 调用次数 | 待处理队列条数 |
|---|---:|---:|---:|
| 不用工具 | 0 | 0 | 0 |
| `run_patrol` | 2 | 1 | 0 |
| `run_patrol` 后接 `propose_actions` | 2 | 1 | 3 |

只读假设已被推翻。报告累计数持平不能排除覆盖，调用记忆接口也不能证明持久化成功。A07–A08 应同时核对文件内容与写调用、记忆调用和队列变化，要求只读路径三项新增均为零，已有报告不得改写。缺少安全路径就拒绝。另验获准主线可留档、提案且不重复入队。

### 本机复演 · 首次模型请求

Python 3.12.13，断网模型桩，对照 `service.chat_stream` 和 `service.chat_run`。固定 `no_memory=True`、`persist=False`、`inject_retrieval=False`、`auto_skill=False`、`max_steps=2`。捕获首次模型请求，用 `context.snapshot` 记录「可见工具数 / 总估算 token」。最后一列只改变非流式的 `use_tools=False`。估算值不能当账单。

| 输入 | 流式 | 非流式 | 非流式禁工具 |
|---|---:|---:|---:|
| 你好，无桥 | 0 / 2216 | 62 / 11590 | 0 / 2216 |
| ACOS 是什么意思，无桥 | 9 / 3250 | 62 / 11594 | 0 / 2220 |
| 库存周转率怎么定义，无桥 | 62 / 11595 | 62 / 11595 | 0 / 2221 |
| 德国站这款会断货吗，无桥 | 62 / 11595 | 62 / 11595 | 0 / 2221 |
| ACOS 是什么意思，模拟桥 | 25 / 7681 | 25 / 7581 | 0 / 2658 |

`service.py` 中流式调用 `_tools_for` 传入 `route`，非流式未传。禁工具后系统部分估算无桥为 2215 token，模拟桥为 2653 token。两道库存题意图不同，却都携带 62 个工具。全关只作反事实对照。先复用现有路由，证明定义题不取私有数据、断货诊断能取授权库存、缺信息时不编造。

**缓存反例。** 在空目录中用 `tool_deferral.initial` 和 `search` 仅为会话甲加载 `code_search` 定义。随后以模拟桥和“库存周转率怎么定义”的路由调用 `service._tools_for`，甲返回 26 项且仍含该定义，新会话返回 25 项且不含。这里只证明描述跨题残留，未执行工具，不能推断已经越权。缓存命中后须按当步权限、角色和用途重新过滤，分派再验权。另一次连续三轮合成复演中，同版证据、技能和页面各出现 1、2、3 份。A03–A06 应同时检查历史回填和实际调用。

### 本机复演 · 先查已有能力

- 直调 `inventory_guard`，可售 50、日销 5 得 10 天，默认 14 天硬闸拦截 `adjust_budget` 增加 10% 的提案。零模型即可判断。尚未证明对话入口必经此检查。
- 本机 Pydantic 2.14.4 的 `ActionProposal.model_json_schema()` 列出 11 个必填字段。`Evidence.clicks` 输入字符串 `"12"` 默认转整数，`strict=True` 拒绝。先对照历史载荷和非法输入，按字段选择兼容策略，复用 [JSON Schema](https://docs.pydantic.dev/latest/concepts/json_schema/) 和[严格校验](https://docs.pydantic.dev/latest/concepts/strict_mode/)。
- `providers/codex_provider.py` 提供 Responses 模型调用。完整外部 Agent 的登录、审批、取消、事件和成果交接仍须另验。

### 仍需证伪的假设

| 问题 | 当前判定 | 通过或停止条件 |
|---|---|---|
| 需要多少角色 | 无固定最优数 | 同题对照零模型、单 Agent 和必要分工。隔离不达标即停，多角色无净收益就不扩编 |
| 换 Agent 能否接续 | 真实切换未证 | G7 核对来源、产物和未决状态，零回调、零重放。真实接入须另验 |
| 脚本能否跨平台隔离 | 缺 Linux bwrap 实测 | 各目标平台分别验证授权正例、越界拒绝与隔离缺失。未证实的平台不得静默放宽 |
| Workflow 能否恢复和退回 | 未验中断与回退 | 在副作用前后分别中断，回放和回退版本均不得重复提交，结果未知只回查 |
| 原生方案能否提速 | 缺同负载性能对照 | 冷暖启动、延迟分位与峰值内存达到预设目标，行为等价才考虑采用 |
| 是否实际节约 | 无实付或业务收益结论 | 对照账单、人工、维护、损失和获准的延迟反馈。样本不足或未到期不报净省 |

### 2026-12-27 补测 · 引导与推理参数

**档位同时改变了两类输入。** 沿用上文断网桩、无历史、禁记忆与自动检索、禁自动技能、最多两步。向两入口发送“分析我的广告报表并检查库存”。下表是 8 次隔离复演中首次请求的工具数与 `context.snapshot` 总估算 token，两入口在各格结果相同。

| 条件 | strict | light | 进度工具 |
|---|---:|---:|---|
| 无桥 | 62 / 11598 | 62 / 11473 | 两档均有 `progress_update` |
| 模拟桥 | 25 / 7585 | 24 / 6978 | 仅 strict 有 `progress_update` |

模拟桥下系统部分也从 2653 降至 2529。整档切换不能单独归因于下一步建议。`agent_loop.py` 的 `_nudge_progress_narration` 还会把提醒拼入工具结果，`test_silent_streak_asks_for_a_status_line` 固定了第 4 条结果含提醒的旧行为。M02 先保留旧夹具，再验证新提示单列来源、不污染工具事实。按 [G0](05_EVALS_AND_MIGRATION.md) 另做无建议、有效建议和可被反驳的错误建议对照。

**参数解析不等于最终发送。** 严格档、无桥，使用虚构的 OpenAI 兼容 `fixture-reasoner` 和 `backup-reasoner`。拦截 `_post` 与 `httpx.stream` 的最终载荷，不发外部请求。三种设置 × 三个输入路径（流式“你好”、上述工作题流式和非流式）× 三种连接方式（直连、双成员 ChainProvider 首选、首事件前模拟失败转备），共 27 组。下表记录 `reasoning_effort`。

| 设置和场景 | 纯函数解析 | 直连最终 | 链首选最终 | 链备用最终 |
|---|---|---|---|---|
| 显式 high，全部输入 | high | high | high | high |
| auto，全部输入 | auto | 省略 | 省略 | 省略 |
| adaptive，流式寒暄 | low | 省略 | 省略 | 省略 |
| adaptive，两入口工作题 | high | high | 省略 | 省略 |

工作题自适应档的链外层为 high，实际成员仍为 auto。M03 查 `thinking.apply_to` 遇 `progress_reporting_disabled` 的提前返回，分离主轮静默与子任务设置。M04 查外层设置未传递到主备成员的路径。只证本地字段差异，不能推断远端是否支持、实际推理强度或质量。

**原生能力决策。** 按实际 provider、api_mode、模型版本和调用方法分开核查。先保留当前授权发现、压缩与结构校验，用同题请求和回包证明原生工具搜索、压缩和结构化输出可替代哪一步。视觉用已知图片和缺图反例，长上下文与前缀缓存查首尾证据和用量，规划、并行与推理强度查结果、依赖顺序和成本。每次只改变一项。已验证的原生行为不再叠加同一步发现、压缩或重试，执行层安全检查照常。未知走已验兼容路径，必需特性缺失就停。真实回包或费用缺证时不签收益、不删机制。模型升级后重新对照。

## 三、按缺口决定是否引入上游

### 工具与上下文 · 暂不增加框架

先以现有工具目录、作用域和 pytest 复演每步输入与结果。参考 [Agent Skills](https://agentskills.io/specification) 渐进披露，先看元数据，命中再读正文。仅在支持的模型上对照 [Tool Search](https://developers.openai.com/api/docs/guides/tools-tool-search/) 延迟发现。发现不授予执行权。

若按步筛选和过程评测仍有缺口，可比较 Pydantic AI 的 [prepare_tools](https://ai.pydantic.dev/tools-advanced/) 和[输出与过程评测](https://ai.pydantic.dev/evals/)。若主要缺口是隔离运行时数据和交接历史，可比较 OpenAI Agents SDK 的[本地上下文](https://openai.github.io/openai-agents-python/context/)和[交接过滤](https://openai.github.io/openai-agents-python/handoffs/)。最多选一套，均不优于基线就保留现有路径。

### F01、F02 · 先用已有节点回放

正式 Workflow 归宿主治理，先按已有声明配置获准节点。确需跨引擎交换才评估 [Open Workflow Specification](https://open-workflow-specification.org/) 的 YAML、JSON 与 Schema，执行仍需运行器。确需持久中断恢复才评估 [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)，恢复可能重跑节点，须先证明中断前副作用幂等。只有分布式耐久执行能抵消 Server 和 Worker 部署成本时才考虑 [Temporal Python SDK](https://github.com/temporalio/sdk-python)，桌面默认不选。

用[搜索词样例](03_AMAZON_CHAIN_SPEC.md)回放取消、输入变化、失败补偿和重复提交。按[进化风险](06_DUAL_LOOPING_SYSTEM.md)独立审核，核算构建、验证、调用和维护成本。7–14 天业务观察需另批，未到期不算盈利。未经审核的脚本或轨迹不得直接上线。

### F03 · 保持外部 Agent 可选

优先验证 [Codex App Server](https://developers.openai.com/codex/app-server/) 官方客户端协议能否覆盖用户登录、审批、限额信息和事件。只需程序化任务时再比较 [Codex SDK](https://developers.openai.com/codex/sdk/)，Python SDK 要求 3.10+，发行包带固定 CLI 运行时依赖。核对 [Codex 仓库](https://github.com/openai/codex) 的 Apache-2.0 许可及分发成本。只走获准的用户登录流程，不搬运令牌、不承诺额度。接入前区分[个人使用条款](https://openai.com/policies/terms-of-use/)和[服务协议](https://openai.com/policies/services-agreement/)，按账户和用途复核。只复盘获准的业务结果，不提取隐藏推理，不将结果用于训练。

先过 G7 脱敏交接，再验证真实接入。更换提供者不能保证推理质量、工具覆盖或费用相同。[MCP SDK](https://modelcontextprotocol.io/docs/sdk) 可供 Python、Rust 调用工具，身份、工单和审批仍由业务契约约束。[ACP](https://agentclientprotocol.com/get-started/introduction) 面向编辑器与 Agent，当前无须用它承载业务交接。

### F04 · 先比较随包进程和局部热点

按 [F04 专题](../tasks/F04.md) 执行。P0 的 F04a 在 D01 后先记只读判断，不以选出 Rust 候选为继续修复的条件。K01 固定同题输入和语言无关结果。授权、状态转换、事件因果顺序、幂等、未决状态和副作用次数严格比对。时间戳、随机 ID 和平台路径仅按试验前登记的规则归一，仍须核验引用关联、时序和路径边界。浮点容差预先约定，不能抹平金额、阈值跨界或状态差异。

P1 仅在契约冻结且关联验收通过后另批单组件原型，不等待全部 Python 改造或 Workflow。P2 依据等价性与净收益另批选择保留 Python、混合或分步迁移，无候选可直接保留 Python。F01、F02 在路线确定后再评估。

单一安装体验可以包含独立可执行程序，参考 [Tauri sidecar](https://v2.tauri.app/develop/sidecar/) 打包模式，不假设宿主采用 Tauri。先测随包 Python 进程的冷启动、通信和故障恢复。只有性能剖析确认局部瓶颈，才比较 [PyO3](https://pyo3.rs/main/) 支持的 Rust 扩展模块。保留 Python 回退，不承诺同进程全量重写。

工具协议可比较 [官方 Rust MCP SDK](https://github.com/modelcontextprotocol/rust-sdk)（Apache-2.0），模块化调用可比较 [Rig](https://github.com/0xPlaygrounds/rig)（MIT）。[Goose](https://github.com/aaif-goose/goose)（Apache-2.0）仅作完整框架设计参考。未测性能和等价性前不选定嵌入方案。

## 四、正式采纳前的阻断项

本仓 `pyproject.toml` 声明 Python ≥3.9。按 [Python 版本维护表](https://devguide.python.org/versions/)，3.9 于 2025-10-31 停止维护，3.10 也已到期，3.12 处于安全维护期。分别评估受支持的打包解释器和旧 CLI 兼容，不静默提升最低版本，不为旧版自造 SDK。

下列版本、许可与上游链接沿用 2026-12-26 查阅的历史快照，本轮未重新联网核验。所列上游主干元数据，均标示 MIT。主干可能变化，不能据此锁定发行版或直接列为默认强依赖。

| 主干声明的 Python 下限 | 上游项目元数据 |
|---|---|
| ≥3.10 | [OpenAI Agents Python](https://github.com/openai/openai-agents-python/blob/main/pyproject.toml) |
| ≥3.11 | [Pydantic AI](https://github.com/pydantic/pydantic-ai/blob/main/pyproject.toml)、[LangGraph](https://github.com/langchain-ai/langgraph/blob/main/libs/langgraph/pyproject.toml)、[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk/blob/main/pyproject.toml)、[Temporal Python SDK](https://github.com/temporalio/sdk-python/blob/main/pyproject.toml) |

1. **版本与供应链。** 固定候选发行版、来源、校验值和传递依赖，核查许可证与再分发、维护和安全修复、系统与架构、最低 Python、离线启动和包体。不兼容时先验证可选隔离接入，无法隔离则不引入。
2. **同题同输入。** 固定脱敏输入、授权、角色、预算、版本、模型与时钟。对照现有、仅配置和最小适配三组。换提供者时单列模型差异。先约定正确性与收益门槛，记录样本数、冷暖启动、延迟 p50/p95、峰值内存、工具和模型调用、实付费用及人工复核。无账单记未知，桩结果不能作为真实收益。
3. **反例优先。** 覆盖不可用、撤权、跨店、取消、超时、重复与回退。硬闸无漏拦、越权泄漏为零、交接回调和动作重放为零。核对外部状态和产物，影子对照不双写。出现安全回归、未解释差异、回退失败或收益不明就停止引入。
4. **交付记录。** 留下脱敏命令、版本、输入摘要、预期与实际、失败和未测项、结论与回退条件。不留密钥、个人原文或隐藏推理。本次未安装候选、未联调外部 Agent、未做 Rust 性能对照。选型失败时保留安全基线并记录缺口，不转向自研。
