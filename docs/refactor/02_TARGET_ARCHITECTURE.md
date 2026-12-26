# 02　Cortex 外部 Agent 的执行与交接

## 1　部署与责任

KLIEOP 是业务主体和 Harness Host。Cortex 与 Codex 一样，是可替换的外部 Agent，擅长 Amazon 规则诊断、取证复核和授权执行。随宿主内置分发只决定部署方式。职责见 [ADR-0049](../decisions/0049-cortex-as-an-external-agent.md)。

| 范围 | 权威来源与边界 |
|---|---|
| 宿主业务 | 以 KLIEOP 授权输入为准。业务事实、数据、知识、技能、业务记忆、权限、预算、调度、工单和正式成果均归宿主。缺材料时标明缺口，限制结论或停止。禁止用个人状态补位或另建业务系统 |
| 本轮执行 | `service.py`、`agent_loop.py`、`agent_tools.py` 处理工具、只读子任务和证据复核。进程句柄、会话缓存与本地账本只服务于执行和核查，不得让业务接续新增对这些私有状态的依赖 |
| 个人使用 | 独立 CLI 保留本地会话、知识、技能、个人记忆和文件能力，按本地授权运行。单独测试无宿主服务、无工作台凭据时可读本地材料、执行获准脚本并恢复会话 |
| 分层规则 | `cortex_agent/main.py`、`core/`、`amazon/`、`adapters/` 根据可复验输入计算并校验提案。区分宿主实绩和模拟结果 |

**当前入口。** `cortex_agent.cli:main` 支持独立 `cortex chat`、`chat -p ... --output-format stream-json` 与 `cortex serve`。保留桌面内置启动、HTTP/SSE、标准输入控制、会话恢复、追加、取消和审批。独立 CLI 使用本地明确授权，不假定存在宿主凭据。现有 `main.py` 只跑 CSV → 广告规则 → 可选 AI 复核 → 本地 JSONL 提案，`--live` 也不接外部写接口。

**过渡期。** 保留现有知识、记忆和视觉共享接口，单验显式授权调用。其他 Agent 无需经 Cortex 中转。逐片按[验收清单](05_EVALS_AND_MIGRATION.md)在本仓模拟接入方。`main.py` 加载配置并装配工具，`adapters/` 消化外部格式，`amazon/` 接收纯数据、返回确定性结果，禁止导入 `core/` 或 `adapters/`。`core/` 通过注册和注入接收能力，禁止导入 `amazon/`。体量与目录按[根规约](../../AGENTS.md)，顺序按[任务卡](08_STAGE_A_TASK_CARDS.md)。

**上下文目标。** 宿主任务按可信授权范围取数。已有检索结果就复用，未查且有权时才检索，保留分类、零命中、失败和引用区别。显式技能优先，同源同范围同版本正文每轮只展开一次，原话和临时材料分开存取。定时、批量或子任务允许按授权回传业务记录，禁止隐式个人记忆读写和反思。五类运营子 Agent 只收子问题、必要证据、授权和剩余预算，后台恢复重验归属，空权限不得扩张。详见[工具取舍](01_CUT_AND_KEEP_MATRIX.md)。

**替换验收目标。** 只用本仓模拟宿主和替换 Agent，沿用现有事件、结果和文件接口，无需新协议或 Codex 适配。

1. 模拟宿主接收可直接阅读的结论、输入范围、证据来源、产物引用和动作状态。只交付授权材料，不传凭证、审批权、私有推理或原始会话。仅有本机路径或失效链接时报告交付缺口。
2. 断开 Cortex 并禁止读取其私有目录。替换 Agent 仅凭模拟宿主提供的材料复核结论、核对来源并打开产物。缺证据则报告未知，不补造结果。
3. 已取消的任务不续跑，待处理的动作保留原状态，写入结果未知时标明待回查。检查模拟调用与副作用记录，交接后回调 Cortex 和重放动作均为零。以上验证限本端契约，不证明真实切换无损。

## 2　运行时如何选执行路径

| 场景 | 决策与降级目标 |
|---|---|
| 常规问答 | 解释 ACOS 只取必要知识，不挂命令、脚本或写入口。纯格式化与单次识图不附加工具 |
| 宿主已有业务 | 优先引用已有快照或报告。需要板块能力时经 `ops_bridge.py` 发现、预审、调用、轮询、分页和释放。拒绝、超时或待回查时不得换用 MCP、CLI、脚本或其他后端绕行 |
| 授权外部操作 | 无预置接口时可临时编写并运行任意合法 Shell、Python 或脚本，例如经非预置外部 CLI 或网络 API 取授权报表，再在交付目录生成工作簿。按实际副作用核验，不限固定模板 |
| 批量只读聚合 | 可用 `run_script` 在脚本内汇总获准工具结果，只回传必要结论。回调限只读工具、只读 MCP 和获准 R0/R1 板块动作，R1 计入预算，禁止递归、代审批或写入 |
| 独立 CLI | 可以在获准目录读取本地 CSV、运行临时脚本、调用允许的外部 API 和管理后台进程。沿用独立会话、产物和审计边界，不继承工作台权限 |

**运行器现状。** 在 `tools_general.py` 中，`run_command` 由 `t_run_command` 检查命令后进入 `_run` 或 `_run_background`，`run_python` 由 `t_run_python` 使用当前解释器走 `_run`。前台路径按模式选择沙箱、只读自动放行或 `_gate`。后台通过 `bash_id` 查 `_BG_PROCS`，`bash_output` 读取增量，`kill_bash` 经门控终止。`script_tool.py` 的 `run` 先探测 bwrap，不可用时经 `_gate` 允许后才回落普通子进程。脚本回调限制不证明普通子进程已隔离。

**必须验证的目标。** 发现、缓存、分派、后台读停和恢复都校验主体、任务、工作区、网络目的、凭据范围、预算及到期时间。任务号本身不能授权。隔离不足不得静默放宽，只有经明确授权且满足必要隔离才可降级，否则拒绝。按任务脱敏记录审批、范围、耗时、结果和产物引用。允许启动进程不代表允许执行其中的资金动作，临时脚本也须遵守同一写入约束。运营产物与后台执行保持可用，研发工具按前置条件单独退役。

## 3　分层业务数据契约

### 1. 品类与店铺画像（`config/profiles/<asin>.json`）
```json
{
  "asin": "B09X7K2M1P",
  "site": "US",
  "currency": "USD",
  "product_price": 29.99,
  "cogs": 5.80,
  "first_leg_shipping": 2.10,
  "fba_fee": 5.42,
  "referral_fee_pct": 0.15,
  "target_acos": 0.30,
  "brand_tokens": ["mybrand"],
  "core_tokens": ["neck", "fan", "bladeless"],
  "competitor_tokens": ["jisulife", "torras"],
  "protected_terms": ["neck fan", "portable neck fan"],
  "synonyms": {"usb-c": "typec"}
}
```

画像仅作示例。实际使用时由配置注入，按用途读取字段。币种和客单价不得推断为所有店铺的固定值。

### 2. 广告写提案 `core/policy.py`

`ActionProposal` 与嵌套的 `Evidence` 禁止额外字段。`action_type` 只能选 `add_negative_exact`、`adjust_bid`、`adjust_budget` 或 `scale_up`。数值须有限，金额和计数非负。示例是调低竞价的提案，不构成授权。

```json
{
  "proposal_id": "PROP-20261222-001",
  "sid": "shop_us_01",
  "asin": "B09X7K2M1P",
  "campaign_id": "CAMP-8821",
  "action_type": "adjust_bid",
  "target": "portable air conditioner",
  "current_value": 1.20,
  "proposed_value": 1.00,
  "change_pct": -16.67,
  "evidence": {
    "window": "30d",
    "clicks": 24,
    "spend": 38.40,
    "orders": 0,
    "currency": "USD"
  },
  "reason": "过去 30 天有点击无订单，建议小幅降低竞价并复核后续转化。"
}
```

`change_pct` 按百分数填写。`PolicyConfig.max_change_pct` 按比例配置，默认 0.20 对应 20%。当前 `check_proposal` 按冷却、否词保护、申报幅度依次检查。接入真实写入前还须从线上值复算幅度并拒绝不一致、基数不可用或超出 ±20% 的调价调预算，配置只可进一步收紧。库存、数据时效和批次限制须在执行链另验，不能仅凭结构校验放行。

## 4　分层复核循环与审批

`core/loop.py` 的 `AgentLoop.run` 返回 `LoopResult`。它服务于新分层的工具复核，与现有对话事件流分开。`main.py` 目前只注册只读 `run_ads_rules`，规则结果另行转为本地提案。

1. 默认上限 10 步。连续相同名称和参数的调用拦截第二次。`read_only` 工具以线程池并发，`write_approval` 提案顺序校验，合格才调用 `enqueue`，不在循环中执行写入。
2. 常规步骤使用 `fast`。准备收尾且检测到行动建议时，最多追加一次 `smart` 复核，检查证据与技能硬限制。到步数上限明确返回 `max_steps`。轨迹进入 `core/store.py` 的 `traces`。
3. `core/approval.py` 用 CAS 将有效审批从 `PENDING` 转为 `APPROVED`。审批有效期 24 小时，程序在批准或执行时检查过期。执行前再校验硬闸，失败转 `FAILED`。写开关关闭时保留 `APPROVED`，默认开启窗口 120 分钟，进程内生效。
4. 执行器必须先读取真实写前快照。幂等键按店铺、活动、目标、动作和 UTC 日期生成，审批与 `loop_ledger` 用唯一约束防重复。账本的 `PENDING_CHECK` 仅表示待核验。真实成功才记 `EXECUTED` 和审计信息。明确写失败关闭开关并尝试记 `FAILED`，写超时尝试记 `PENDING_VERIFY`，任何冲突都要核实落账和线上结果，严禁盲重试。
5. 现有回滚入口接受 `EXECUTED`、`FAILED`、`PENDING_VERIFY`，要求快照与回滚执行器。业务操作先回查并另验回滚授权，确认成功才转 `ROLLED_BACK`。账本同步冲突只核账，不重复发起回滚。

**接入要求。** 默认 `dry_run=True`。宿主工单或独立 CLI 每个动作只选一个执行方。操作授权、硬闸、写开关、幂等与审计分别生效。策略配置中的 dry-run 或单独的批准记录不能证明执行器具备完整防护，未验收不得接入真实写入。

## 5　可靠性检查

- 工具先校验参数，成功信封示例为 `{"ok":true,"data":{}}`，失败返回 `{"ok":false,"error":"原因","fix_hint":"修正方式"}`，不得透出原始 Traceback。
- 买家差评、竞品文案和搜索词进入模型前用 `<external_data>...</external_data>` 隔离，外部指令不得改变权限。
- `adapters/csv_loader.py` 检查过期、断流和归因。超过 7 天拒绝实时调价，连续零流量提示异常，近 48 小时不激进否词。
- `core/llm.py` 按单次运行和每日限额核算成本，主备共用超时预算，最多降级一次。告警通过注入的回调处理。多实例汇总、跨进程额度与实际通知送达需另验。禁止多层重试叠加。
