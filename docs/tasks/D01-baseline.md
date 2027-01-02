# D01　Cortex 双基线评估 · 2026-12-27

**可以比较这两份源码，不能据此批准生产写入、回退或总体验收。** 两版收集范围可复核。工作树新增 183 个测试节点，也改变了执行语义。同一动作在成功后重复提交，工作树能拦截。若调用时丢失回执，工作树仍允许第二次发出请求。详见下文的假执行器对照。

## 版本和复现条件

以 `7809e0ece575ba5c7024a459e4a4add6630e152b` 为比较点。评估前用 `git rev-parse HEAD`、`git status --short`、`git diff --stat` 和 `git diff --cached --stat` 固定范围。暂存为空，21 个跟踪文件有差异（+1009 / −127），18 个未跟踪文件。提交副本按 Git 对象取内容，工作树副本另外包含本地改动。测试不共用运行目录。

| 副本 | 产品、脚本和测试范围 | 内容指纹 SHA-256 |
|---|---|---|
| 提交版 | 543 文件 | `e7b4f31ded8508b53efcf01dc0fd8b5fdee392cf85a62415d0c42587b4aceb55` |
| 工作树 | 559 文件 | `975b356f6e5a47999090721508bc706dbe93f3917edee63e042738af2c696ae3` |

取各副本的 `cortex_agent/`、`tests/`、`scripts/` 和 `pyproject.toml`，只含受跟踪及未忽略的原始文件。按相对路径升序，对每行「路径、一个空格、内容 SHA-256 小写十六进制、LF」的 UTF-8 拼接再取 SHA-256。复测前后核对。只有提交版可从 Git 单独还原。工作树指纹变化就重新采样，不用当前检出覆盖本地工作。

- 17 个产品差异位于 `cortex_agent/` 中的 adapters/csv_loader、approval_flow、approvals、executor、knowledge_evidence、lingxing_optimizer、lingxing_write、memory、memory_reflect、permission_rules、policy、schedule、service、sessions、task_runner、tools_general、updater，均为 .py。既有 `tests/test_code_agent.py` 的子进程改用当前解释器，节点同名仍需区分实现。
- 其余跟踪差异是 AGENTS、CHANGELOG 和 ADR 索引。未跟踪为 ADR 0046、0047 及下列 16 个测试文件。这些差异未纳入评估归档提交。
- 本机 macOS 26.5 arm64，Apple M3，8 核、16 GiB，CPython 3.12.13，Cortex 1.16.13。复用现有虚拟环境，pytest 9.2.0、ruff 0.17.8、build 1.6.1、pip 26.3.1。未装 anthropic、sentence-transformers、lark-oapi、pyte 或 bubblewrap。
- [声明](../../pyproject.toml)的 14 个直接运行依赖均满足下限。本机为 pandas 3.1.2、numpy 2.5.5、onnxruntime 1.32.0、Pillow 13.0.0、rapidocr-onnxruntime 1.4.4、openpyxl 3.1.5、PyYAML 6.0.5、httpx 0.29.0、openai 3.76.0、pydantic 2.14.4、charset-normalizer 3.5.3、prompt_toolkit 3.0.53、Pygments 2.21.0、cryptography 51.0.1。仅记录当前环境，未锁定全部传递依赖。

## 收集与执行分开核对

在两份副本各自用空 HOME、独立 CORTEX_HOME、树外临时目录和同一个解释器，清空继承环境，禁读 dotenv、用户包、安装源和模型下载，外部 HTTP 代理指向无服务回环端口，本机回环直连。未加载真实凭据。按 [05 的 Bash 初始化及 D01 三段命令](../refactor/05_EVALS_AND_MIGRATION.md)设置 CPY 并分别执行。每行收集命令为 `cortex_cases --collect-only --color=no` 加表中参数。

| 参数 | 提交版节点 | 工作树节点 | 两版退出码 |
|---|---:|---:|---|
| 无 | 2648 | 2828 | 0 / 0 |
| tests | 2648 | 2828 | 0 / 0 |
| cortex_agent/evals | 378 | 381 | 0 / 0 |
| tests cortex_agent/evals | 3026 | 3209 | 0 / 0 |
| cortex_agent/evals tests | 3026 | 3209 | 0 / 0 |

以完整带参数节点名排序，保留重复次数。两版均满足默认等于 tests，两个顺序均等于分别收集后合并，默认缺少的恰为 evals。组内比较退出码全为 0。对两份 forward.ids 分别做 `LC_ALL=C comm -13` 和 `comm -23`（提交版在前），均退出 0。新增 183，消失 0，无节点改名迹象。

新增路径与未跟踪测试文件集合相等。下列名称均加 `test_` 和 `.py`。括号内为新增节点数。

- `tests/` 共 180 项。approval_claim (9)、executor_magnitude_nonfinite (30)、executor_safety (19)、knowledge_evidence_ledger_append (4)、lingxing_optimizer_bid_step (4)、lingxing_write_magnitude (20)、memory_backup (5)、memory_note_path (16)、memory_reflect_watermark (4)、permission_rules_paths (6)、schedule_atomic (12)、secret_write_guard (4)、sessions_corrupt_files (12)、task_id_validation (24)、updater_source_repo (11)。
- `cortex_agent/evals/` 共 3 项。csv_loader_multiline (3)。

实际执行以下选集，三次均退出 0。第二条只在核对上述 16 个路径完全一致的工作树副本运行。

```bash
cortex_cases -rs tests/test_{service_readiness,stream_json,serve_workers,service_routing,use_tools_off,runtime_parity,plan_mode,subagent_roles,action_queue,tool_dispatch_result,approval_flow,tools_general,thinking,robustness,ops_bridge_v2,exec_sandbox}.py
cortex_cases -rs cortex_agent/evals/test_csv_loader_multiline.py tests/test_{approval_claim,executor_magnitude_nonfinite,executor_safety,knowledge_evidence_ledger_append,lingxing_optimizer_bid_step,lingxing_write_magnitude,memory_backup,memory_note_path,memory_reflect_watermark,permission_rules_paths,schedule_atomic,secret_write_guard,sessions_corrupt_files,task_id_validation,updater_source_repo}.py
```

| 选集 | 通过 | 失败 | 跳过及原因 |
|---|---:|---:|---|
| 提交版共有 16 文件 | 315 | 0 | 21 缺 bubblewrap，1 仅 Linux 执行 RLIMIT_AS 断言 |
| 工作树相同 16 文件 | 315 | 0 | 同上 22 项 |
| 工作树新增 16 文件 | 182 | 0 | 1 项依赖官方 origin，隔离副本无此元数据 |

[CI](../../.github/workflows/ci.yml) 默认测试仅覆盖 tests，另装 anthropic 并按三个系统和三个 Python 版本运行。[规约脚本](../../scripts/check_constitution.py) 的测试环节只跑 evals。工作树该环节含上述 3 项，不能重复累计。未执行全量双序 G8、真实模型、真实宿主、终端交互、打包或跨平台测试。

## 失败样例与消费风险

**P0 · 未知写入结果。** 仅在独立临时 HOME 里以内存假客户端替代 [executor](../../cortex_agent/executor.py) 的 MCPClient 和配置读取。复用 `test_executor_safety` 的同一否定关键词动作与映射，每组先检查默认预演零调用，再向同一假目标显式提交两次。成功组返回 done，丢回执组在记录调用后抛 MCPError。四组探针退出 0，以下是行为结果。无真实外部请求。

| 假客户端 | 提交版两次提交 | 工作树两次提交 |
|---|---|---|
| 返回成功 | 两次成功，调用 2 次 | 成功、duplicate，同键调用 1 次 |
| 未收到回执 | 两次失败，调用 2 次 | 两次 write_failed，同键调用 2 次 |

工作树的 `_perform_write` 允许上次状态为 failed 时再发。已有测试覆盖成功去重和成功后审计落盘失败的 unsettled，不能证明响应丢失时安全。上述结果只证明执行层接受再次提交，未验证自动重试、上层审批可达性或真实重复扣费。审批认领与 MCP 执行需分别核验。后续按 [SC28](SC28.md) 验证未知状态先回查、交接不重放，另测多进程并发。两版均不得据此开放真实写入。

**P0 · 只读副作用。** 静态检查发现两版 `patrol.py` 写报告、调用记忆记录，`agent_tools.py` 含影子账和入队分支。未在本次复演完整业务路径。意图识别通过不能保证拒绝路径零写入。按 [A07](A07.md) 和 A08 分别验证授权正例、拒绝和只读路径。

**启动与入口。** 每版每项 5 个新进程。提交版与工作树导入 service 的中位峰值分别为 51.56、51.58 MiB，首次 health 后为 179.50、179.98 MiB，首次 manifest 后为 128.25、128.14 MiB。工作树另以空目录单次探测，导入后无文件，health 与 manifest 各自在首次调用后创建 memory.db。前者同时加载向量会话和 OCR，后者加载向量会话。详见 `service.health/manifest → retrieval.capabilities → memory.stats → _conn`。没有测常驻内存。

CLI 事件、服务路由、工具开关和模拟桥接只有局部证据。直接调用 chat_run 与 chat_stream 的桩模型首轮分别收到 62 与 0 个工具，不能假定两个入口上下文相同。未测真实 HTTP/SSE 往返延迟、断开重连与替换 Agent 的完整接续、打包分发、业务质量和费用。结果只能作为 [队列](../../TASK.md) 后续比对输入，不能替代 SC01、K01 或切换验收。
