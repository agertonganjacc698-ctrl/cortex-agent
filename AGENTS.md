# cortex 协作规约

面向在这个仓库里干活的**任何** AI 编码助手（Claude Code / Codex / Hermes / Cursor / Kiro …），
以及未来的自己。

> 各家工具读的文件名不同，这份是唯一的正本。`CLAUDE.md` 只是指向这里的入口。
> 改规约改这份，不要改入口文件。

## 这是什么

一个专做 Amazon 场景的 agent，既能在终端里对话使用（`cortex chat`），也能被
[KLIEOP](https://github.com/agertonganjacc698-ctrl/klieop) 当成服务编程驱动。Python，随 KLIEOP
一起打包分发。

立项理由见 [ADR-0001](./docs/decisions/0001-why-build-this.md)。

> 本仓库正在按 [docs/refactor/](./docs/refactor/) 的规范做 Amazon 垂直化**就地重构**。
> **最高铁律：先减肥（Stage A），验收通过后再适配飞书 SOP（Stage B）。严禁两件事混在一起干！**
> 就地落位决策见 [ADR-0045](./docs/decisions/0045-in-place-refactor-package-layout.md)。

## 常用命令

```bash
python3 -m pytest                    # 全量测试
python3 -m pytest -m "not slow"      # 跳过真跑构建/模型的重测试
python3 -m ruff check .              # lint（CI 会卡）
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
- **声明完成前必须自检消费方**。这条也是 agent 自身的行为准则
  （[ADR-0004](./docs/decisions/0004-self-verification-gate.md)）—— 对自己和对它要求一致。
- 终端交互的改动要用 **pty + pyte 真实跑**来验证，不要只读代码判断显示效果。

## 重构纪律：两阶段严格隔离门禁

- **当前若处于 Stage A（减肥期）**：
  - 只允许做「切除无关模块、合并双胞胎文件、修复已实锤源码硬伤、补齐 19 条基础 Eval」。
  - Stage A 共 13 张任务卡：前 12 张「迁新不动旧」（新旧并存，门禁用 `--new-only` 过渡模式），
    Card 13 统一清理旧模块与旧 `tests/`、移除 `LEGACY_STAGE_A_EXCLUDE`，跑全仓门禁终验并本地打
    `v2.0-clean-baseline` 标签（不 push）。
  - **严禁**提前读取飞书 SOP（`04_FEISHU_WIKI_MAPPING.md`、`07_CODEX_FEISHU_INGEST_PROMPT.md` 等），
    **严禁**顺手增加任何新业务需求。
  - 只有当 Stage A 全部验收通过并打上 `v2.0-clean-baseline` 标签后，才允许进入 Stage B。
- **进入 Stage B（飞书 SOP 适配期）后**：
  - 第一步必须执行 `docs/refactor/07_CODEX_FEISHU_INGEST_PROMPT.md` 全量通读飞书 SOP 并等人类确认规划，
    确认后再逐切片落位。
- 每次只做 1 个垂直切片（Vertical Slice），单次改动不超过 3 个文件，改完立刻跑验收；
  验收命令：`python3 scripts/check_constitution.py`（A1 建壳阶段加 `--skip-tests`）。

## 重构期绝对禁止事项（违反即打回）

1. **禁止引入任何写代码 / Coding Agent 能力**：不得编写或迁移 `code_agent`、`patcher`、
   `git_workflow`、`code_review`、`workspace`。
2. **禁止引入重型离线检索与过度记忆基建**：不得引入 ONNX 向量模型、自研分词器、语义向量库、
   记忆衰减算法、本地 OCR/Vision。持久化只允许 `AGENTS.md` + 单个 SQLite（`core/store.py`）。
3. **禁止新建「双胞胎文件」**：修改功能必须改现有文件，严禁出现 4 个 UI 文件或 10 个安全文件并存。
4. **禁止提交临时目录**：测试产物一律入 `.gitignore` 忽略的 `tmp/`，严禁出现 `cortex_test_*`。
5. **禁止硬编码品类词表或固定币种金额**：品类词归 `config/profiles/*.json`，
   花费门槛按客单价与目标 ACOS 动态计算。

## 锁死目录白名单 & 体量红线

四层结构放在现有 `cortex_agent/` 包内，保留外部契约（pip 包名 `cortex-agent`、console script
`cortex = cortex_agent.cli:main`、`cortex serve`、`cortex chat -p ... --output-format stream-json`、
`cortex_agent.__version__` 单一版本源）：

```text
cortex_agent/
├── config/          # policy.json、profiles/*.json、skills/*.md、knowledge/*.md
├── core/            # 极简内核（严格 ≤5 个 .py：loop, policy, approval, store, llm）
├── amazon/          # 亚马逊确定性引擎（rules_ads, rules_listing, calc_profit, inventory_guard, shadow）
├── adapters/        # 外部数据源与通知（csv_loader, lingxing, spapi, feishu）
├── evals/           # 离线回归错题本（cases/, test_*.py）
├── docs/            # 架构与重构规范
└── main.py          # 唯一入口（CLI + 本地服务）
```

- **单文件行数上限**：任何 `.py` 文件 **≤300 行**（`core/loop.py` 死守 **≤200 行**；
  `amazon/rules_ads.py` 示范代码特例豁免 400 行）。
- **单次变更切片上限**：每次只做 1 个垂直切片，单次改动不超过 3 个文件，改完立刻跑验收。
- **单向依赖铁律**：`amazon/` 严禁 import `core/` 或 `adapters/`；`core/` 严禁 import `amazon/`。
- **旧模块与旧 tests/** 在 Stage A 清理切片之前暂留，门禁脚本以 `LEGACY_STAGE_A_EXCLUDE`
  显式排除；清理切片完成后必须移除豁免并删除旧文件。

## Anthropic ACI 工具防呆与资金安全铁律

- **工具防呆（Poka-Yoke）**：所有工具必须强类型校验入参，失败绝不抛原始 Traceback，统一返回
  `{"ok": false, "error": "...", "fix_hint": "..."}`。
- **外部文本隔离**：买家差评、竞品文案、搜索词入 Prompt 前必须包裹
  `<external_data>...</external_data>`。
- **资金安全硬闸**：所有写操作默认 `dry_run=True`；幅度硬闸（≤±20%）排在写开关之前；
  写接口超时严禁盲目重试（必须带幂等键并先回查线上值）。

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
