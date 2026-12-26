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
