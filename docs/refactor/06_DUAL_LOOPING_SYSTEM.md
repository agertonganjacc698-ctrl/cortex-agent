# 06 双层 Looping 闭环系统设计规范（内环执行 + 外环 7 天业务反哺）

> 单轮分析当场核对证据，业务效果通常要等 7~14 天。下文描述复核目标和公式。本次文档修订不启用外环定时、自动训练、写入、回滚或外发。
> 宿主任务的业务状态、调度、工单、预算、正式报告和审批归 KLIEOP。Cortex 仅在受托轮次核算，返回判定、依据和建议。本地追踪表记录执行与复核依据，不另起业务调度。独立 CLI 的存量计划按本地所有者与授权管理。切换前核对店铺、任务、周期和最后执行状态，禁止重复调度。

---

## 一、双层 Looping 职责边界（严禁混写）

| 层级 | 运行频率 | 所在模块 | 核心闭环 |
| :--- | :--- | :--- | :--- |
| **内环（Inner Loop）** | 秒级（单次对话/巡检） | 分层复核用 `core/loop.py`，现有对话用 `agent_loop.py` | 接收指令 → 并发查数/跑规则 → 红线校验 → 按需复核 → 出提案/挂审批 |
| **外环（Outer Loop）** | 天/周级（延迟反馈） | `amazon/shadow.py` + `core/store.py` | 登记 7 天复核窗口 → 对齐报表 → 胜负判定 → 按授权提出止损和回归建议 |

---

## 二、SQLite 追踪表结构（统一收拢进 `core/store.py`）

以下节选两张现有表，实际建表以 `cortex_agent/core/store.py` 为准。账本状态和[执行审批状态](02_TARGET_ARCHITECTURE.md)分开核对，待复核记录本身不证明已写入。

```sql
-- 1. 外环动作与延迟验收总账本（同时覆盖 shadow 影子模式与 live 真实执行）
CREATE TABLE IF NOT EXISTS loop_ledger (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id           TEXT NOT NULL UNIQUE,       -- 关联审批单号/审计回滚 ID
    idempotency_key     TEXT UNIQUE,
    sid                 TEXT NOT NULL,              -- 店铺 ID
    asin                TEXT NOT NULL,
    campaign_id         TEXT NOT NULL,              -- 严格隔离广告活动，杜绝串行
    mode                TEXT NOT NULL,              -- 'shadow' | 'live'
    action_type         TEXT NOT NULL,              -- 保留原始动作，评估前核对映射
    target              TEXT NOT NULL,              -- 搜索词或投放对象
    currency            TEXT NOT NULL DEFAULT 'USD',
    before_snapshot     TEXT NOT NULL,              -- JSON: 动作前 7d/30d 指标与原竞价/预算
    expected_outcome    TEXT NOT NULL,              -- JSON: 预期目标（如 target_acos, max_order_drop_pct）
    executed_at         INTEGER NOT NULL,           -- Unix 时间戳
    check_due_at        INTEGER NOT NULL,           -- 到期验收时间戳（默认 executed_at + 7*86400）
    status              TEXT NOT NULL DEFAULT 'PENDING_CHECK',
                                                    -- 'PENDING_CHECK' | 'WIN' | 'LOSS' | 'NEUTRAL' | 'ROLLED_BACK'
    actual_result       TEXT,                       -- JSON: 到期拉回的真实 7d 指标
    net_saved_amount    REAL DEFAULT 0.0,           -- 影子/真实净省花费（按原币种）
    missed_orders       INTEGER DEFAULT 0,          -- 误否导致的错失出单数（强制记录，严禁隐藏）
    eval_exported       INTEGER DEFAULT 0           -- 0=未导出, 1=已按授权导出
);

CREATE INDEX IF NOT EXISTS idx_ledger_due ON loop_ledger(status, check_due_at);
CREATE INDEX IF NOT EXISTS idx_ledger_key ON loop_ledger(sid, campaign_id, target, action_type);

-- 2. 负反馈冷却拦截表（人工否决或经授权记录的外环 LOSS）
CREATE TABLE IF NOT EXISTS rejection_guard (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    sid                 TEXT NOT NULL,
    campaign_id         TEXT NOT NULL,
    target              TEXT NOT NULL,
    action_type         TEXT NOT NULL,
    source              TEXT NOT NULL,              -- 'human_reject' | 'outer_loop_loss'
    reason              TEXT NOT NULL,
    cooldown_until      INTEGER NOT NULL,           -- 冷却截止时间戳（默认 30 天内禁止再提同类动作）
    created_at          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reject_lookup ON rejection_guard(sid, campaign_id, target, action_type, cooldown_until);
```

---

## 三、确定性验收判定公式（纯代码算账，不让 AI 粉饰太平）

到期依据 `executed_at` 之后 7 天的授权报表核算。下表为 `amazon/shadow.py` 的评估分类。提案 `add_negative_exact` 对应 `negative_exact`，`adjust_bid` 仅实际下调才归 `reduce_bid`。缺少映射或有效数据时单列，不强行判胜负。

按 `amazon/shadow.py` 先剔除 `valid=False` 的记录，单列无效数。否词后出单却零花费或缺 ACOS 均无效。有效样本先判 LOSS 再判 WIN，剩余归 NEUTRAL。降竞价后即使 ACOS 改善、订单持平，只要曝光跌 60% 就判 LOSS。

| 动作类型 | `WIN`（有效） | `LOSS`（误判 / 翻车，触发止损与反哺） | `NEUTRAL` |
| :--- | :--- | :--- | :--- |
| **`negative_exact`**（影子模式） | `after_spend > 0` 且 `after_orders == 0` → 计入 `net_saved_amount` | `after_orders > 0` 且 `after_acos <= target_acos * 1.2` → 计入 `missed_orders`（**误否**） | 花费和订单均为 0（无流量），或均为正且 `after_acos > target_acos * 1.2` |
| **`reduce_bid`**（真实执行） | ACOS 下降且 7d 订单跌幅 `< 20%` | 7d 订单暴跌 `>= 40%` 或曝光骤降 `>= 60%`（**打崩流量**） | 指标波动在正常区间内 |
| **`scale_up`**（真实执行） | 7d 订单增长且 `after_acos <= target_acos * 1.15` | `after_acos >= target_acos * 1.5` 或花费增幅 `>= 50%` 且无增量单（**烧钱失控**） | 变化不显著 |

---

## 四、外环复核流程（须单独授权）

1. 由计划所有者在获准周期选取 `status = 'PENDING_CHECK' AND check_due_at <= now` 的记录。影子样本和实际动作分组。真实写入须核对执行凭据，结果未知先回查。
2. 按 `(sid, campaign_id, target)` 和日期窗 `[executed_at, check_due_at]` 对齐授权 CSV 或领星报表。复用同口径快照，避免跨活动串行与跨期重复累加。
3. 记录判定建议。WIN 列出净省，NEUTRAL 单列，LOSS 列出误否订单或跌幅。账本写入和默认 30 天冷却需有对应授权。脱敏坏样本经审核才可进入回归集，不自动训练。真实动作的告警或回滚须另获授权，沿原工单回查并保留审计，禁止仅凭 LOSS 触发外部动作。
4. 已授权周报可在约定日按币种汇总有效验收总数、胜率 `WIN / (WIN + LOSS)`、净省花费与增量订单、误判次数与损失明细。无胜负样本时注明样本不足。不得自行创建周报或通知计划。

## 五、从任务轨迹判断是否值得复用

以下为后续设计，需另行批准。Stage A 只核对已有行为，Stage B 仍按独立门禁启动。上文 SQL 仅描述现有业务追踪范围，不代表下列字段均已落库。

- **最小证据。** 按任务、父子关系、步骤和尝试编号关联时间、模式、角色、授权范围摘要、来源与版本、选用工具及原因、输入摘要、退出状态、实际副作用、产物引用、验收、取消与未决状态。记录耗时、模型用量、外部费用、人工复核、错误与补偿。只留可观察事实和必要脱敏依据。
- **结果核实。** 工具返回成功仍要读回产物、核对字段或回查实际状态。返回成功却缺页判交付失败。日志缺失标证据不足，写入结果未知先回查。业务效果尚未到期列待验，按上文窗口补记，分别统计执行成功率、业务收益和误伤。
- **重复与价值。** 在授权范围内按目标、输入结构、步骤顺序、输出要求和风险级别聚合同类任务，排除重试、重连和重复上报。比较同口径基线与候选。预计净收益为有效复用次数乘以每次节约的人工及调用成本，再扣除构建、验证、维护和预期误判损失。按币种分列，缺成本或有效样本时不报盈利。低频、高风险或负收益先留人工复核。
- **外部经验。** 只参考已授权可见的 Codex 等外部 Agent 操作、差异、结果和用户反馈。禁止提取隐藏推理、凭据、跨任务隐私或直接用于训练。成功个案只能作为候选证据。

## 六、能力资产与进化审批

| 类别 | 适用产物与最低验证 |
|---|---|
| Knowledge | 有出处和时效的事实，核验引用 |
| Memory | 经确认的偏好或经验，验证主体隔离、到期和撤回 |
| Skill | 判断步骤与停止条件，验证触发和误触发 |
| Tool | 有类型和权限的调用接口，验证副作用与拒绝 |
| Script | 有界的重复计算，验证隔离、输入输出和超时 |
| Workflow | 多步依赖、分支与补偿，验证中断恢复和防重放 |
| Automation | 经明确批准的触发与调度，验证所有者、暂停和取消 |
| Eval | 脱敏回归样本与判据，验证能捕捉已知失败 |

**各级共用的生命周期。** 先按用途、版本、可见范围和成本查已有资产。优先复用已注册节点和成熟实现。缺口明确且适配获准才构建隔离候选，记录所有者、来源、依赖、风险、预算和可回退版本。用固定样本对照旧版，验证正常、拒绝、缺失、重复、取消、成本和延迟效果。独立复核后由 KLIEOP 按授权审核发布正式资产。发现和复用时重验版本、范围和权限，记录命中与结果。撤销时停止新调用、清缓存、核对在途动作，按审批恢复上个可用版本，不重放已提交动作。独立 CLI 的个人资产不自动共享。

正式 Workflow 由 KLIEOP 管理。可在隔离环境用获准工程脚本复核，禁止把任意代码、操作轨迹或模型输出直接变为生产流程。

**进化等级按资产风险划分。** 草稿、验证、发布和复用是每一级都要经历的步骤。涉及多类资产时按最高风险审核。业务放行 L0–L3 与动作风险分别判定。动作等级以 `cortex_agent/ops_bridge.py` 的 `RISK_LABEL` 为限（R0 只读、R1 耗额度、R2 改工作台数据、R3 对外动作）。未知风险拒绝执行，进化等级不授予执行、调度或发布权。

| 等级 | 涉及资产 | 必要控制 |
|---|---|---|
| 进化 L1 | 知识、经验、Skill 草稿 | 核实来源、时效、主体和可见范围，审核前不写正式资产 |
| 进化 L2 | Script、Tool、Workflow | 在隔离环境验证权限、成本、失败补偿和回退，未审不得上线 |
| 进化 L3 | 模块、插件、连接器 | 独立审查来源、依赖、权限、兼容和回滚证据，通过并获发布授权后才能发布 |
| 进化 L4 | 内核、权限、进化机制自身 | 脱离自动进化路径，须独立审核和人类明确批准，禁止自行修改生产环境 |

Automation 按所触发的流程、脚本、连接器和权限变更取最高风险审核，创建或启用前须人类明确批准。Eval 中仅含脱敏输入和预期结果的测试样本按 L1 审核，含执行脚本时至少按 L2 审核。变更审批、审计或评测门槛一律按 L4 处理。不得通过脚本、子任务或更换 Agent 自批、自行扩权或绕过停用。

## 七、能力可以增加，也可以退出

按[运行时职责](02_TARGET_ARCHITECTURE.md)区分可选策略和执行层前提。模型可改换普通调查顺序，不能跳过用户限制、获批流程前提、权限、资金硬闸、审批、预算、循环上限、取消、结果核验和交接。以下为待验方案，沿用上节风险分级与审核，不授权新增系统。

| 取舍 | 最低证据与处理 |
|---|---|
| 增加 | 先复现缺口，确认既有资产和成熟上游配置不能满足。无安全适配则缩减或暂停 |
| 沉淀 | 重复任务有可观察收益，提取获准输入、结果、失败样本与适用边界。经审核才成为可复用版本 |
| 优化 | 同题仅改变一个因素，验证质量、误导、成本、延迟与安全边界。新模型或接口升级后重测，旧结论不自动继承 |
| 淘汰 | 先停用候选策略并保留回退，复验依赖、历史读取和任务接续。仅 token 降低、零命中或桩通过不足以删除。删除另批 |

**G0 对照。** 按[验收](05_EVALS_AND_MIGRATION.md)固定同一题目、模型版本、授权、可达资料、预算和指标，比较 A 必要工具与数据、B 极简运行时、C 完整机制。三组都保留强制前提。再在同一组内仅开关下一步引导，核对已证事实、剩余目标、可选动作与停止条件，记录漏项、错误指向、无增量重复和实际开销。升级前后分别跑足同题对照，不把模型更换与策略变更合并归因。桩只证明路径。证据不足先保留安全兼容路径，已证实的安全问题立即隔离和修复。

**停用旧 Workflow。** 经授权后先停止新分派和定时触发，撤销发现并使旧版本缓存失效。逐项核对在途任务的版本、原单、审批范围和外部状态。已取消不续跑，写入未知只回查，待处理不得自动迁到新版本。回退时重新核验依赖、权限与预算，按审批恢复上一安全版本，不继承失效批准，不重放既有动作。执行记录和延迟效果保留原版本归属。
