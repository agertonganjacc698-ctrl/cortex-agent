# cortex 协作规约

面向在这个仓库里干活的**任何** AI 编码助手（Claude Code / Codex / Hermes / Cursor / Kiro …），
以及未来的自己。

> 各家工具读的文件名不同，这份是唯一的正本。`CLAUDE.md` 只是指向这里的入口。
> 改规约改这份，不要改入口文件。

## 这是什么

[KLIEOP](https://github.com/agertonganjacc698-ctrl/klieop) 是业务主体和 Harness Host。
Cortex 当前是随宿主分发的 Python 运行时，保留独立 CLI（`cortex chat`）和本地个人能力。
目标是让 Amazon 专业运营、通用执行与能力构建共用原生内嵌的默认智能核心。现阶段保留随包 Python 进程，定位可隔离的性能瓶颈后再评估原生组件，迁移须证明行为等价、安全可回退且有净收益。
Codex 等外部 Agent 可按需选用。KLIEOP 管理业务角色、正式业务资产、版本、评审、发布和进化治理。

立项理由见 [ADR-0001](./docs/decisions/0001-why-build-this.md)。

> 本仓库正在按 [docs/refactor/](./docs/refactor/) 的规范做 Amazon 垂直化**就地重构**。
> **Stage A 按消费证据精简，Stage B 单独启动。** 取舍依据见[运行时决策](./docs/decisions/0051-model-adaptive-runtime.md)和[定位与能力边界](./docs/decisions/0050-native-runtime-and-capability-building.md)。
> 就地落位决策见 [ADR-0045](./docs/decisions/0045-in-place-refactor-package-layout.md)。

## 开工与交接

依次读本规约 → [STATE.md](./STATE.md) 交接快照 → [TASK.md](./TASK.md) → [文档索引](./docs/DOC_INDEX.md)，再按需取阅。TASK.md 是任务顺序与状态的唯一正本。同一时间只允许一片进行中。只读讨论、设计文档和验收合同均不授予实施权。按[治理规则](./docs/GOVERNANCE.md)核对授权和前置证据后，用[切片执行单](./docs/refactor/00_AGENTS_CONSTITUTION.md)记录评估与验收。

## 常用命令

```bash
python3 -m pytest                    # 默认仅收集 tests/
python3 -m pytest tests cortex_agent/evals  # 显式覆盖两套回归
python3 -m pytest -m "not slow"      # 跳过真跑构建/模型的重测试
python3 -m ruff check .              # 本地全仓 lint，现行 CI 只查 cortex_agent 且非阻塞
cortex chat                           # 交互式对话
cortex chat -p "..." --output-format stream-json   # 非交互，结构化输出（KLIEOP 走这条）
systemctl restart cortex-agent        # 生产 serve（127.0.0.1:8765）改完重启
```

生产的 `agent-serve` 由 systemd 托管，**不要手工 nohup / setsid 起**。

## 工作方式：五步开发流

收到开发任务后按顺序执行，回复里显式标出步骤：

1. **理解需求边界** → 2. **制定技术方案** → 3. **复核方案并优化** → 4. **执行**（零省略）
→ 5. **校验**

**未经确认不得跳步直接写代码。**

配套要求：

- **动手前必须核实**消费方契约、真实数据来源、运行环境。第一步建立在猜测上，后面四步全错。
- **声明完成前必须自检消费方**。上下文改动要核对流式与非流式模型实收的工具定义及实际调用。探活改动要从启动调用方验证就绪判断和首次任务，保留既有完整深检。这条也是 agent 自身的行为准则
  （[ADR-0004](./docs/decisions/0004-self-verification-gate.md)）—— 对自己和对它要求一致。
- 终端交互的改动要用 **pty + pyte 真实跑**来验证，不要只读代码判断显示效果。

## 重构纪律与阶段门禁

Cortex 按 Model、Agent Loop、Context、Tools、Subagents、State 六项逻辑职责组织运行时，不要求新增目录或常驻服务。七种模式、七个模块和十一类角色只作兼容与规划示例，不设固定分流或派工配额。

宿主任务的业务能力以 KLIEOP 提供的契约为准。业务事实、授权、数据、知识、技能、业务记忆、工单、调度和正式成果归宿主，禁止新增对 Cortex 私有状态的依赖。已有共享调用保留兼容，不得要求其他 Agent 经 Cortex 中转。
Cortex 只在获准范围内执行并交回证据、产物引用和未决状态。缺输入时说明缺口、降级或停止，不另建业务系统，不用独立 CLI 的个人状态补位。

- **Stage A** 只做现有能力的契约保护、上下文去重、权限和安全修复、有证据的合并或退役、回归补齐。新增 Workflow、进化机制和 Rust 实施均须另行批准。禁止新增业务或提前读取飞书 SOP，包括 04、07。
- P0 依据 [D01 双基线](./docs/tasks/D01-baseline.md)和 [F04a 评估](./docs/tasks/F04a-assessment.md)做必要的 Python 修复与可移植契约验证。评估只确认已测现象，修复须在获准版本复验。候选有证据且 K01 关联契约通过后，P1 另批 F04b 单组件原型。P2 由 F04c 决定保留 Python、混合或分步迁移，允许无可行候选时直接留 Python。此后再评估 Workflow 与进化机制。阶段、审批和验收边界相互独立。
- 每片先按[可行性与复用](./docs/refactor/09_FEASIBILITY_AND_REUSE.md)做同题对照，能独立完成的确定性步骤直接执行。复杂跨域判断交给模型在授权内探索，禁止按关键词预先锁死范围。优先复用既有实现或配置成熟上游，只做证据支持的最小适配。无成熟安全方案先缩减或暂停，禁止让 AI 自研通用基础设施。
- 必要时引导模型选择下一步。先给当前进展和已证事实，再说明剩余目标、证据缺口、可选的获准动作及停止条件。模型可质疑建议并调整普通判断路径。没有新信息不重复提示，不另造规划引擎。
- 减少不必要干预。关键词强路由、固定拆解、汇报、回看、提示和压缩须经 G0 同题对照。执行层始终强制用户约束、已批准流程的必要前提、计划只读、权限、隔离、资金硬闸、审批、证据核验、预算、循环上限、取消和交接。写入未知只回查，拒绝后不得换路绕行。
- 按 ID 查 [08 验收合同与文件边界](./docs/refactor/08_STAGE_A_TASK_CARDS.md)、[01 取舍表](./docs/refactor/01_CUT_AND_KEEP_MATRIX.md) 和 [05 验收](./docs/refactor/05_EVALS_AND_MIGRATION.md)。撤销旧 13 卡统一清场和 A4 打标安排。历史记录不得用作删除授权。
- 只改本仓，每次一个垂直切片、最多 3 个文件。每片改完立即跑 `python3 scripts/check_constitution.py` 及本仓受影响的入口与契约检查。用模拟宿主和替换 Agent 验证交接后无需回调 Cortex、未决动作不重放。宿主改造和联测不作门禁，模拟结果不证明真实切换无损。记录版本、复现、正反例、退出码、缺口和回退路径。
- 保留 19 条基础 Eval 和旧 `tests/`。现有门禁脚本仅覆盖过渡检查，测试环节只跑 `cortex_agent/evals/`，`--new-only` 或默认通过均不能代替全仓与本地契约验收。现行脚本仍有旧工程禁名与豁免，后续按能力边界对齐并按项核销 `LEGACY_STAGE_A_EXCLUDE`，不得靠扩大豁免、改名或删除测试达标。
- 退役前须证明本端调用已迁移或可安全拒绝、授权与数据兼容、可回退，缺证保留。删除、打标、发布、推送各需另获明确批准。仅 Stage A 全部验收通过且获明确批准后才可本地打 `v2.0-clean-baseline`。打标不自动启动 Stage B。
- **Stage B** 须在上述标签存在且用户明确启动后，先按 `docs/refactor/07_CODEX_FEISHU_INGEST_PROMPT.md` 通读飞书 SOP，等人类确认规划后逐片实施。

## 能力边界

1. 工程分三层。通用执行是核心，授权导航、隔离修改和测试是第二层，Git、PR 管理与完整开发流程是按需扩展。只读代码审查不授予远端操作权。普通模式不加载工程角色和七个工程工具。授权工程模式下 `code_explorer` 只读，`coder` 限获准隔离克隆内写入。应用到主工作区、Git 写入、推送、开 PR、合并、发布分别授权。现有 PR 草稿不代表已接通远端操作。保留会话工作区、授权业务文件操作与五类只读运营子 Agent，覆盖并行、后台、追问和取消。
2. **保留通用执行** `run_command`、`run_python`、`run_script`、`bash_output`、`kill_bash`。嵌入和独立 CLI 都可按需临时运行任意合法 Shell、Python、脚本和非预置外部 CLI/API，支持后台读停。简单问答不挂载。脚本工具的回调仅限获准只读能力。
3. 按主体、任务、工作区、网络与预算授权，核验实际副作用并脱敏审计。缺隔离不得静默放宽，拒绝或超时不得换执行路径绕过控制。工具发现、别名、缓存、实际分派和恢复都须验权，显式空交集保持为空。子任务不得递归派工或越权写入。
4. Chat 默认只带少量必要规则和相关对话。每次模型请求按身份、权限、意图、当前步骤和剩余预算按需选择材料与工具，先给摘要和引用，必要时再展开授权原文。同范围同版本的证据、页面和技能正文只展开一次。切换店铺或撤权后旧缓存不得命中。隔离个人记忆与任务存档。批处理、定时任务与子任务禁止隐式读写个人记忆。缺可信范围时仅用公开或明确共享材料。
5. 不在新分层引入重型本地向量模型、自研分词、语义向量库、记忆衰减、本地 OCR/Vision。现有检索、识图、MCP、登录与会话消费者先保兼容，替代须验证等价性。禁止新建重复实现。
6. 产物放入被忽略的 `tmp/`，严禁提交临时目录或新建 `cortex_test_*`。品类词放在 `config/profiles/*.json`，花费门槛按客单价与目标 ACOS 动态计算，不硬编码品类或币种金额。

## 包与新分层红线

保留 `cortex-agent` 包、`cortex = cortex_agent.cli:main`、`cortex_agent.__version__` 单一版本源、`cortex serve`、`cortex chat -p ... --output-format stream-json`、宿主内置启动、HTTP/SSE、工具桥及历史读取契约。当前 `main.py` 仅跑 CSV 到本地提案，不得用它替换完整入口。

- 在 `cortex_agent/` 内就地重构。新业务代码限 `core/`、`amazon/`、`adapters/` 和 `main.py`，合计 ≤20 个 Python 模块。配置和评测分别放 `config/`、`evals/`。
- 上述新业务模块单文件 ≤300 行，`core/loop.py` ≤200 行，`amazon/rules_ads.py` 特例 ≤400 行。`core/` 仅限 loop、policy、approval、store、llm 共 ≤5 个模块、≤900 行。`__init__.py` 不占体量额度，仍查依赖。
- `amazon/` 禁止导入 `core/` 或 `adapters/`，`core/` 禁止导入 `amazon/`。新增持久化限 `AGENTS.md` 与 `core/store.py` 管理的单个 SQLite。旧文件和数据库保留兼容读取，先验迁移与还原。
- 旧服务、CLI 与其他兼容实现按消费证据维护。文件名禁区与新分层体量限制不得作为清除现存依赖的依据。冲突未解保留契约，先提请评审，禁止绕过检查。

## Anthropic ACI 工具防呆与资金安全铁律

- **工具防呆（Poka-Yoke）**：所有工具必须强类型校验入参，失败绝不抛原始 Traceback，统一返回
  `{"ok": false, "error": "...", "fix_hint": "..."}`。
- **外部文本隔离**：买家差评、竞品文案、搜索词入 Prompt 前必须包裹
  `<external_data>...</external_data>`。
- **资金安全硬闸**：所有写操作默认 `dry_run=True`；幅度硬闸（≤±20%）排在写开关之前；
  请求可能已发出但结果未知时，保留原单和幂等键，只允许授权回查。历史 `failed` 不能单独证明未发出。已确认写入但审计未完成的动作单列为已写未结算。两类未决动作均不得自动重放、换键或换入口再发。

## 落档纪律（重要，每次会话都要做）

**做完事必须把结果写进文档。对话会消失，文档不会。** 不管你是哪个工具，这条都适用。

### 一、进仓库（会随开源发布出去，面向使用者和贡献者）

| 做了什么 | 落到哪 |
|---|---|
| 对使用者有影响的改动 | [CHANGELOG.md](./CHANGELOG.md) 的 Unreleased 段 |
| 方向性取舍、引入/移除依赖、踩到值得记住的坑 | 新建 [docs/decisions/](./docs/decisions/) 下的 ADR，编号顺延，并更新该目录 README 的索引表 |

### 二、维护者的私人记录（不在本仓库）

项目维护者另有一套本机私有的开发历史归档 —— 逐日时间线、里程碑、需求池，以及由 git 钩子
自动追加的提交流水。它由本机多个 AI CLI 的会话存档还原而来，**不进这个公开仓库**：里面含
密钥、业务数据和个人记录。

如果你在给维护者本人干活，那套归档的落档要求写在它自己的 README 里，按那份做。
如果你是外部贡献者，这一节与你无关 —— 按上面第一节做就够了。

## 发布纪律

- **未经明确批准不要 push / 开 PR / 合并 / 打 tag 发版。** 改完本地 commit 后停下汇报。
- 发版走 **GitHub Release 资产，不发 PyPI**。`self update` 也按这个前提设计：源码装的走
  `git pull`，其余回落 pip / pipx。
- 版本号只有一个来源（`cortex_agent.__version__`），打 tag 时会校验版本与 tag 一致。
  历史上 `__version__` 漂移导致过「永远提示有更新」。

## 几条容易再犯的坑

- **`service stop` 曾经只认 pidfile 就报成功**，害得「升级了却还在跑旧代码」。判断服务停没停
  要看真实进程。
- **`pgrep` 会匹配到自己**，写检测脚本时注意排除。
- **知识卡的 `source_url` 必须真实核实过**，不能是模型编的链接。
- 知识库的 `index.json` 目前靠手工维护，改了知识卡要记得同步。
- **改完 serve 必须重启**才生效。
- 相似度**绝对阈值不可靠**；bge 系列推荐的查询前缀实测更差，不要照搬模型卡建议。
- 本机内存装不下 CUDA 版 torch，方案必须在 CPU 上可行。
- 跨平台断言不要硬编码路径分隔符（`tests/conftest.py` 里记了约定）。

## 想了解这个项目怎么走到今天

- [CHANGELOG.md](./CHANGELOG.md) —— 81 个版本的人话说明
- [docs/decisions/](./docs/decisions/) —— 8 份 ADR，为什么这么选
- [docs/refactor/](./docs/refactor/) —— Amazon 垂直化重构规范（Stage A / Stage B）
