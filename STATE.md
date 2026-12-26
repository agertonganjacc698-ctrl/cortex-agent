# Cortex 工作交接

从 [TASK.md](TASK.md) 查看唯一执行队列、授权与状态。接手先核对当前版本、工作树差异及最近一片的证据。遇到不一致先记录缺口，不覆盖其他工作。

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

先读[根规约](AGENTS.md)、本页、[执行队列](TASK.md)和[文档索引](docs/DOC_INDEX.md)。交接不启动新任务。若获准执行 **M01**，按 [08 的 M01 合同](docs/refactor/08_STAGE_A_TASK_CARDS.md)冻结题目、权限、可达证据、判据和预算。用 [G0](docs/refactor/05_EVALS_AND_MIGRATION.md) 的双入口工具矩阵复核问候样本，记录缺失的实验条件，不预设历史数量为目标。

## 评估时的基线与剩余问题

[D01](docs/tasks/D01-baseline.md) 对比 `7809e0e` 与当时工作树，[F04a](docs/tasks/F04a-assessment.md) 沿用这两份隔离样本。两份评估归档在 `014dbf5` 和 `89d942a`。[ADR-0053](docs/decisions/0053-apply-baseline-findings.md) 记录了由此调整的验收条件。以下是修复前的观测，复测时须核对版本和相关指纹。

| 已知事实 | 交接时要核对的证据 |
|---|---|
| 修复前丢失回执后显式再提交，两版假 MCP 客户端都收到两次请求 | 执行层复验见上文。跨入口仍须分别核对原单、请求数、模拟生效数、审计与回查，不据此开放实盘 |
| 无桥问候在非流式与流式首轮分别带 62 和 0 个工具定义 | 同题同权核对每轮模型实收与实际分派，保留授权诊断。另验子任务只读、跨轮缓存和换店撤权 |
| 本机首次探活触发检索、视觉检查与建库，单改 sparse 未见稳定收益 | 分开记录启动初始化、实际调用方的轻探请求、完整深检与首个正确结果。保留旧端兼容 |

默认 pytest 只收集 `tests/`，规约脚本的测试环节只跑 `cortex_agent/evals/`。D01 的双目录收集和选集实跑不能签发全量通过。尚未验证真实模型收益、跨平台隔离、端到端替换与 Rust 性能。

## 工作边界

[根规约](AGENTS.md)和[治理规则](docs/GOVERNANCE.md)约束变更范围。KLIEOP 管业务与正式资产。本仓用模拟宿主验证 Python 运行时、独立 CLI 和可交接性，不安排宿主工作。只读不得隐写，待回查动作不得重放。

按[文档索引](docs/DOC_INDEX.md)定位资料。[08](docs/refactor/08_STAGE_A_TASK_CARDS.md)列任务合同和文件上限，[05](docs/refactor/05_EVALS_AND_MIGRATION.md)列验收方法。重点样例见[巡检止写](docs/tasks/A07.md)和[资金与未决交接](docs/tasks/SC28.md)。

## 选择路线

[Rust 可行性与单组件对照](docs/tasks/F04.md)区分只读评估、可移植契约、原型和决策。先验证已有能力，必要时最小修复。缺成熟方案或收益证据就保留安全的 Python 路径，不让 AI 自研通用基础设施。

收片时核对正反例、真实副作用、缺口与回退，状态只更新到队列。Stage A 与 Stage B 独立，不自动打标或启动下一阶段。
