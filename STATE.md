# Cortex 工作交接

从 [TASK.md](TASK.md) 查看唯一执行队列、授权与状态。接手先核对当前版本、工作树差异及最近一片的证据。遇到不一致先记录缺口，不覆盖其他工作。

## 2027-01-02 收尾记录（方案 A · 已签发，Draft PR #1 保留未合并）

- **统一主线**　`refactor/stage-a`（合并基点 `83017f2`，双亲 `d5f2901` + `b44664d`）。工作区仅保留主仓 1 个 worktree、`main` / `refactor/stage-a` 2 个本地分支；历史 `tmp/`（17G）与 `build/`（27M）已清理。已推送至 `origin/refactor/stage-a`（`6ce590b`），创建 Draft PR **#1**（`https://github.com/agertonganjacc698-ctrl/cortex-agent/pull/1`，**暂不合并**）。
- **本轮新增修复与规划**
  - `b44664d`：固定知识新鲜度时钟，MCP stdio 桩改用 `sys.executable`（修复 9 项失败）。
  - `6364535`：登记 `cortex_agent/_sqlite.py`（`LEGACY_LAYOUT_UPPER_BOUND` 188→189，同步双摘要），移除 9 处未启用的 `# noqa: BLE001`；原工作树门禁放宽已撤回。
  - `2896256`、`88bfa32`、`83017f2`：合入员工版在途取消、运行时来源核对脚本与 `site/` 版本号（`v1.16.13`）。
  - `15befb6`（S2 `SC28` 修复）：`lingxing_write.execute()` POST 抛 `LingXingError` 时返回 `reason="unsettled"`、`written="unknown"` 并关 `operate` 开关；`approval_flow.execute_approved()` 捕获异常不再标成 `FAILED`，改判 `unsettled`/`EXECUTING` 并关写开关；收紧 `tests/test_approval_flow.py` 断言并移除 2 处冗余 `# noqa: BLE001`。
  - `4b65a4c`（规划）：在 [TASK.md](TASK.md) 登记独立里程碑 `F05`（多 ERP 扩展，**待批**，优先 MCP Server，不作 Stage A 收尾前置）。
  - `272ee2e`（S3 打包修复）：`pyproject.toml` 补齐 `config/*.json`、`config/**/*.json`、`config/**/*.md`，修复 `cortex_agent/config/policy.json` 等运行资源漏进 wheel。
  - `6ce590b`（S4 CI 修复）：`tests/test_parity_rest.py` 4 处 `os.uname().sysname != "Darwin"` 改为 `sys.platform != "darwin"`；按 CI 历史基线 `49322c6e45cf` 清理 67 处未审批/无效行内豁免（64 处 `BLE001`、1 处 `SLF001`、2 处 `F401`/`F811`），总豁免降至 **258 行**、违规 **0 行**。
- **已实跑验证**
  - 本机离线（macOS py3.12）：全量 `pytest`（`83017f2`）**3888 passed, 50 skipped, 53 subtests passed**；S2 `verify.sh --only-groups --group g3-g6` **10/10 PASS**（`tmp/20270102T164514-verify.Hnp37Ocp/summary.md`）；S2 `SC28` 专项 **125 passed**；S3 wheel 隔离构建 + `verify_employee_runtime.py --commit 272ee2ef2981af00005e9cd02871a5c2e4eecd8c` **退出 0**（`python_files=204`, `assets=110`, `sha256=2becd2286cd91ce8c5f2738b44a5a7de07f52885b42a02cf692f43af92c9f001`）；`test_packaging_builtin_model.py` **3 passed**；`check_suppressions.py --base 49322c6e45cfa7c86a9cad6e6ae1be75c23cc0c0` 违规 **0**；`ruff check .`、`verify_core.py --static`、`check_constitution.py`（Eval 381 passed）均 **PASS**。
  - 远端 CI（S4，[run/53276014567](https://github.com/agertonganjacc698-ctrl/cortex-agent/actions/runs/53276014567) @ `6ce590b`）：`lint` **PASS**；`ubuntu-24.04`（py3.9 / 3.11 / 3.12，含 Linux `bwrap` 与豁免基线）**3/3 PASS**；`macos-latest` `py3.9` / `py3.11` **PASS**，`py3.12` 被取消（上轮 `53275111121` @ `ae9988b` 为 3/3 PASS，且本机 macOS py3.12 已过受影响专项 252 passed）。
- **已知缺口 / 冻结 / 待批项**
  - **Windows 未适配（已知缺口）**：`windows-latest` py3.9 / 3.11 / 3.12 均为 FAIL（py3.12：**73 failed / 3743 passed / 123 skipped**），集中在既有仅签 macOS 的 `A01-E/F` 路径（`tests/test_parity_rest.py` 的 `interpreter_identity_changed` 与 `os.killpg`，`tests/test_reasoning_and_verify.py` 的清单核验），以及 `tests/test_service_readiness.py` 2 项与 `tests/test_reliability.py` 1 项时序断言。按需另开 Windows 适配卡处理。
  - 未实测真实模型、真实领星 / 飞书 / MCP 凭据与 KLIEOP 宿主实机运行包。
  - `读取前门禁第一片`（阻断）、`K01/F04b/F04c/F01–F03/F05`（待批）及未列入方案 A 的低风险兼容卡维持冻结。

## 仓库维护与回归

- **目标**　修正漏跑、临时文件残留、豁免扩大和断言失真。独立维护基点与回退点 `49322c6`。
- **改动**　`8bd6411` 统一 [pytest 默认选集](pyproject.toml)，`c3c7046` 让 pytest 和产品评测回收临时目录，缺依赖不建输出。`8582076` 按 Git 基线核对[行内豁免](scripts/check_suppressions.py)。更新命令用真实临时源码仓验证，报告按分区、候选词和落盘内容核对。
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

[执行层记录](docs/tasks/SC28.md#执行层复验记录--2026-12-27)只覆盖假执行器。审批、领星与换端仍须按 SC28 验证。遇到未知写入先停写保账。

历史基线见 [D01](docs/tasks/D01-baseline.md) 和 [F04a](docs/tasks/F04a-assessment.md)。用当前 Git 差异核对版本，不沿用历史工作树计数。
