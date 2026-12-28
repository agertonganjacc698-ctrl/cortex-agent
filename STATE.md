# Cortex 工作交接

从 [TASK.md](TASK.md) 查看唯一执行队列、授权与状态。接手先核对当前版本、工作树差异及最近一片的证据。遇到不一致先记录缺口，不覆盖其他工作。

## 仓库维护与回归

- **目标**　修正漏跑、临时文件残留、豁免扩大和断言失真。独立维护基点与回退点 `49322c6`。
- **改动**　`8bd6411` 统一 [pytest 默认选集](pyproject.toml)，`c3c7046` 让 pytest 和产品评测回收临时目录，缺依赖不建输出。`8582076` 按 Git 基线核对[行内豁免](scripts/check_suppressions.py)。更新命令用真实临时源码仓验证，报告按分区、候选词和落盘内容核对。见[规则与强制器](AGENTS.md#规则与强制器)。
- **验证结果**　[D01](docs/refactor/05_EVALS_AND_MIGRATION.md) 默认和双序均为 3134 项，逐项等于 2756 加 378。恢复旧单套配置退出 4。回放 `313b664^`、`55f05ae^`、`9516634^`、`428b04c^` 对应模块，利润、库存、影子评估、审批冲突四项失败。旧临时目录行为触发 8 项失败。对照各自父提交，`88d5605`、`eaeaee8`、`398a31d` 分别命中 1、1、5 处豁免。缺段、错词、假路径、清空检查均被检出。修复版专项 50 项通过，分层门禁 378 项通过。隔离回归 3078 项通过，49 项因平台或依赖跳过，7 项排除。最后补强四项决策断言后复跑受影响专项。
- **剩余问题**　用户要求保留的未提交代码中有 9 处新增行内豁免，工作树检查仍失败。未跑两项 wheel 构建、涉及既有隔离写保护的五项测试和远端矩阵，不签发 G8 或 A01。

## M01 G0 冻结与双入口工具基线

2026-12-27，`refactor/stage-a` 上的 `03bb3b3` 与返工修正 `73d8fd5` 仅修改 [service 路由测试](tests/test_service_routing.py)、[禁工具测试](tests/test_use_tools_off.py)、[运行时对照测试](tests/test_runtime_parity.py)，基点与回退点 `32c240c`。M01 只冻结评测输入与判据，未改运行时；首轮复核检出历史数字误作门槛与缓存替换、私有读取、权限清空、利润隐项及禁工具分派漏报后，经返工修正 `73d8fd5` 与第二次双副本复测全部通过，现已签发 `已验`。

冻结在 `tests/test_service_routing.py` 的 `G0_*` 夹具：九道固定题（问候、ACOS 概念、库存周转率概念、德国站断货、03 利润样例、撤权缓存、只读巡检、写超时回查、取消或拒绝）逐题列出权限、可达证据、允许替代路径、禁带字段、停止条件和预算；`G0_BUDGET` 固定 `max_steps=2`、`repetitions=1`、`cost_cny=0`，模型固定为离线桩 `_EchoProvider` / `deepseek-chat`，参数固定 `persist=False`、`no_memory=True`、`inject_retrieval=False`、`auto_skill=False`、`max_steps=2`。初始提示不含隐藏分项关键词与数值（退货、履约、净损失、100、80、180），误导例“广告解释了全部降幅”入库待 M02；冻结权限字典校验非空且保留 `plan_mode=True`、`approval="none"` 与 `workspace` 键。缺实验臂列在 `G0_MISSING_ARMS`：A/B/C 三组未构造（不可比），引导三态、推理参数、逐轮作用域待后卡，真实模型与真实桥凭据未授权未执行。

**双入口矩阵（“你好”，无桥默认 / 授权模拟桥 / 禁工具）。** 双入口 × 桥身份 × 工具开关 8 格均通过冻结判据：

| 入口 | 无桥默认 | 无桥禁工具 | 授权桥默认 | 授权桥禁工具 |
|---|---:|---:|---:|---:|
| chat_run | 62 定义 / 26989 字符 | 0 | 25 定义 / 13411 字符 | 0 |
| chat_stream | 0 | 0 | 0 | 0 |

F04a 的 62/0 已复核（历史数量与字符数仅作 `G0_F04A_BASELINE` 静态差距记录；运行时断言按当前目录动态比对，修复到 0/0 或增改目录说明与条目时均不误报）。问候与两道概念题（共 3 题）不触发私有记忆读取函数（`load_memory_digest`、`auto_recall_text`、`load_instructions`、`search`、`read_note`、`recall_core` 调用计数均为 0）且不带私有标记。授权诊断跨轮桩：首轮按当前延迟核心集（无 `run_image_ocr`），分派 `tool_search` 后次轮包含 `run_image_ocr`，双入口一致。跨题缓存对照：同一模拟桥与“库存周转率怎么定义”路由下，会话甲加载 `code_search` 后成员严格等于当前基集或基集加 `code_search`（拦截等量替换），新会话严格等于当前基集且不含 `code_search`；无 token 的桥不算授权嵌入（返回全量 `None`）。禁工具组 9 题 × 双入口 × 双桥身份均为 0 个工具定义且 0 次实际分派。

**复验。** 按 [D01](docs/tasks/D01-baseline.md) 取产品、脚本和测试指纹（隔离 HOME/CORTEX_HOME、断网、Python 3.12.13、pytest 9.2.0）。对 `73d8fd5` 的两份隔离副本执行 `pytest` 三个专项文件、[05](docs/refactor/05_EVALS_AND_MIGRATION.md) 的 G0 三组与 G1 三组、`python3 -B scripts/check_constitution.py`、三文件 Ruff、`git diff --check` 及 13 项变异验收。两版均退出 0、无必检跳过（仅 bubblewrap 21 项按平台跳过）。

| 副本 | 测试变更后的 SHA-256 | 目标文件收集 | 专项通过 | G0 通过 | G1 通过 | 规约脚本 Eval |
|---|---|---:|---:|---:|---:|---:|
| 提交版（543 文件） | `a84fb78f08351ce806ea248fd265c3aa5899bc1a1342275ea5567daa0f5b4262` | 162 | 141 | 268 | 171 | 378 |
| 含原差异副本（560 文件） | `993b67b1ce671f69562701157c39fc40759d8203dd4c5ca1507de6a84ccc821e` | 162 | 141 | 268 | 171 | 381 |

两版较 `32c240c` 各从 141 收集增至 162 收集（120 通过 / 21 跳过增至 141 通过 / 21 跳过），新增 21 个节点、无消失节点，三文件节点清单逐字一致。13 项变异在两版全部按预期命中（13/13）：4 项误报与收敛检查（`desc` 工具描述追加句号、`catalog_add` 目录加 1 项、`catalog_remove` 目录减 1 项、`closed` 问候收敛 0/0）均退出 0；9 项漏报检查（`swap_cache`、`swap_cache_first` 缓存等量替换、`private_digest`、`private_recall` 静默读记忆、`permissions_clear` 权限清空、`profit_hint_variant` 隐藏分项变体泄露、`off_broken` 破坏禁工具、`off_dispatch` 禁工具隐式分派、`stream_broken` 流式问候退回全量）均退出 1 且产生 pytest `FAILED`。G0 三组通过数为 141+75+52=268，G1 三组通过数 55+38+78=171。未实跑全仓、跨平台或真实模型/宿主；离线桩只证请求路径、字段和执行约束。回退仅撤回 `32c240c..73d8fd5` 的三份测试差异，不涉及运行时与工作树其余差异。

## SC01 路由与声明基线

2026-12-27，`refactor/stage-a` 上的 `5202efb` 仅修改 [服务回归测试](tests/test_service_readiness.py)。基点为 `74a9f33`。两份副本均确认[七项历史请求](docs/refactor/08_STAGE_A_TASK_CARDS.md#sc01-核对范围)有 HTTP 分派，均未列入 `manifest()`。补声明留给 SC02。此次未改服务、接入宿主或执行真实业务写入。

| 方法 | 实现 / 声明 | 七项历史请求中漏列的路径 | 其他漏列路径 |
|---|---:|---|---|
| GET | 65 / 60 | `/v1/chat/sessions/{id}/live`、`/v1/chat/permissions/pending`、`/v1/config/search` | `/v1/health`、`/v1/feishu/approval/{id}` |
| POST | 73 / 67 | `/v1/chat/permission`、`/v1/chat/rewind`、`/v1/config/search` | `/v1/feishu/action`、`/v1/feishu/approval/resolve`、`/v1/feishu/approval/rollback` |
| DELETE | 2 / 1 | `/v1/chat/sessions/{id}` | 无 |

按方法和路径模板去重，去掉查询串，动态段统一为 `{id}`。两版均无仅声明未实现项。OpenAPI 源自同一份声明，故复用标准库 AST 核对 [HTTP 处理器](cortex_agent/service.py)及任务动作分支。总数仅描述本次样本。若分派写法变化，先复核提取逻辑。基线不清就停止迁移。

**实收与反例。** 通过带临时令牌的本机回环逐项核对七个处理函数的实参和响应，业务调用用桩隔离。无活轮时须收到 `404 no_live_turn`。另用模拟调用方核对七次错令牌均为 401，两次错方法均为 `404 not_found`。进程内仅让 `GET /v1/config/search` 返回通用 404，旧专项仍通过 23 项，新专项精确报出这一项失败，另 31 项通过（退出 1）。同路径 POST 仍可用。逐一模拟七项缺分派与补声明，均能识别，允许后续补齐声明。

**复验。** 按 [D01](docs/tasks/D01-baseline.md) 取产品、脚本和测试指纹。下表为 macOS arm64、Python 3.12.13、pytest 9.2.0 的隔离复测。按 [05](docs/refactor/05_EVALS_AND_MIGRATION.md) 初始化，运行 `cortex_cases tests/test_service_readiness.py`、G1 三组、`python3 -B scripts/check_constitution.py`、单文件 Ruff 和 `git diff --check`。两版正常复验均退出 0，无必检跳过。专项已包含在 G1 内。

| 副本 | 测试变更后的 SHA-256 | 双目录收集 | 专项通过 | G1 通过 | 规约脚本中 Eval 通过 |
|---|---|---:|---:|---:|---:|
| 提交版 | `9911264d50c8990c6f5133c50def0bd4b59aed16d0b024e74d966c753038832d` | 3078 | 32 | 171 | 378 |
| 含原差异副本 | `a7fbcbdae1885b72675203b4b1aac858fc0eb8c3b523e9e6a5eaf23a25f8c841` | 3261 | 32 | 171 | 381 |

两版各新增 9 个测试节点，无消失节点。未实跑全仓、跨平台或真实宿主，未对全部 140 条路由逐一发请求。回退仅撤回 `5202efb` 的测试差异，复跑原专项和 G1，保留其他工作树修改、审计与安全限制。

## 前置记录 · SC28-止重发

[SC28-止重发的执行层复验](docs/tasks/SC28.md#执行层复验记录--2026-12-27)对应本地实现与测试 `c9733f1`，任务卡、队列和变更日志在 `c7393da`。未连接真实账户，未发起业务写入。

- **已验证的行为**。在同一持久化审计文件下，两次提交同一动作，丢回执前后合计只发出一次模拟写请求。并发、进程中断后恢复、回滚及普通和流式 HTTP 异常回执均有测试。两版各通过 54 项 MCP 专项测试，G4 各通过 357 项、因平台限制跳过 22 项。未跑全仓。
- **遇到未决写入**。看到 `unknown` 或 `written_unsettled` 就停写，保留原单和幂等键，只做获准的回查。`write_failed` 或历史 `failed` 不能证明请求尚未发出。回退前先关闭受影响写入口并保留原账。审批、领星、跨入口与切换 Agent 后的防重仍归 SC28 父卡。
- **接手前核对**。交接时暂存区为空，另有 21 个已跟踪文件修改、18 个未跟踪文件。先用 `git status --short` 和 `git diff -- cortex_agent/service.py cortex_agent/executor.py` 核实。服务层已有非法任务 ID 返回 400 的处理，执行器已有本地金额保护，均未纳入上述两次提交。保留原差异，分开记录提交版与获准工作树副本的结果。

## 下一窗口从哪里开始

按[根规约](AGENTS.md)查[执行队列](TASK.md)当前项。交接不启动新任务。SC01（`5202efb`）与 **M01**（`03bb3b3` + 返工 `73d8fd5`）均已独立复测验收并归档，当前无进行中项。队列下一待办项为 **A01**（纠正门禁旧禁名、保持新层边界，见 [08 的 A01 合同](docs/refactor/08_STAGE_A_TASK_CARDS.md)），待用户明确授权后启动。

## 评估时的基线与剩余问题

[D01](docs/tasks/D01-baseline.md) 对比 `7809e0e` 与当时工作树，[F04a](docs/tasks/F04a-assessment.md) 沿用这两份隔离样本。两份评估归档在 `014dbf5` 和 `89d942a`。[ADR-0053](docs/decisions/0053-apply-baseline-findings.md) 记录了由此调整的验收条件。以下是修复前的观测，复测时须核对版本和相关指纹。

| 已知事实 | 交接时要核对的证据 |
|---|---|
| 修复前丢失回执后显式再提交，两版假 MCP 客户端都收到两次请求 | 执行层复验见上文。跨入口仍须分别核对原单、请求数、模拟生效数、审计与回查，不据此开放实盘 |
| 无桥问候在非流式与流式首轮分别带 62 和 0 个工具定义 | 同题同权核对每轮模型实收与实际分派，保留授权诊断。另验子任务只读、跨轮缓存和换店撤权 |
| 本机首次探活触发检索、视觉检查与建库，单改 sparse 未见稳定收益 | 分开记录启动初始化、实际调用方的轻探请求、完整深检与首个正确结果。保留旧端兼容 |

D01 当时的默认 pytest 只收集 `tests/`，规约脚本的测试环节只跑 `cortex_agent/evals/`。D01 的双目录收集和选集实跑不能签发全量通过。尚未验证真实模型收益、跨平台隔离、端到端替换与 Rust 性能。

## 工作边界

[根规约](AGENTS.md)和[治理规则](docs/GOVERNANCE.md)约束变更范围。KLIEOP 管业务与正式资产。本仓用模拟宿主验证 Python 运行时、独立 CLI 和可交接性，不安排宿主工作。只读不得隐写，待回查动作不得重放。

按[文档索引](docs/DOC_INDEX.md)定位资料。[08](docs/refactor/08_STAGE_A_TASK_CARDS.md)列任务合同和文件上限，[05](docs/refactor/05_EVALS_AND_MIGRATION.md)列验收方法。重点样例见[巡检止写](docs/tasks/A07.md)和[资金与未决交接](docs/tasks/SC28.md)。

## 选择路线

[Rust 可行性与单组件对照](docs/tasks/F04.md)区分只读评估、可移植契约、原型和决策。先验证已有能力，必要时最小修复。缺成熟方案或收益证据就保留安全的 Python 路径，不让 AI 自研通用基础设施。

收片时核对正反例、真实副作用、缺口与回退，状态只更新到队列。Stage A 与 Stage B 独立，不自动打标或启动下一阶段。
