# 06 双层 Looping 闭环系统设计规范（内环执行 + 外环 7 天业务反哺）

> **为什么必须有双层 Looping？**
> 写代码 Agent 有 1 秒出结果的编译器当裁判；亚马逊运营的裁判是**延迟 7~14 天的真实市场数据**。
> 没有外环 Looping，Agent 永远只是“干完活拍拍屁股走人”的一锤子买卖；焊上外环后，系统才能真正算清盈亏、自动止损、吃一堑长一智。

---

## 一、双层 Looping 职责边界（严禁混写）

| 层级 | 运行频率 | 所在模块 | 核心闭环 |
| :--- | :--- | :--- | :--- |
| **内环（Inner Loop）** | 秒级（单次对话/巡检） | `core/loop.py` (≤200行) | 接收指令 → 并发查数/跑规则 → 红线校验 → 1 轮反思修正 → 出提案/挂审批 |
| **外环（Outer Loop）** | 天/周级（延迟反馈） | `amazon/shadow.py` + `core/store.py` | 执行/影子挂钩设 7 天闹钟 → 到期拉真实 7d 数据验收 → 胜负判定 → 输则告警回滚 + 写入拦截表与错题本 |

---

## 二、SQLite 追踪表结构（统一收拢进 `core/store.py`）

无需新增外部数据库，直接在现有 SQLite 中增加以下 **2 张核心表**：

```sql
-- 1. 外环动作与延迟验收总账本（同时覆盖 shadow 影子模式与 live 真实执行）
CREATE TABLE IF NOT EXISTS loop_ledger (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id           TEXT NOT NULL UNIQUE,       -- 关联审批单号/审计回滚 ID
    sid                 TEXT NOT NULL,              -- 店铺 ID
    asin                TEXT NOT NULL,
    campaign_id         TEXT NOT NULL,              -- 严格隔离广告活动，杜绝串行
    mode                TEXT NOT NULL,              -- 'shadow' | 'live'
    action_type         TEXT NOT NULL,              -- 'negative_exact' | 'reduce_bid' | 'scale_up' | 'adjust_budget'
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
    eval_exported       INTEGER DEFAULT 0           -- 0=未导出, 1=已自动回流进 evals/cases/
);

CREATE INDEX IF NOT EXISTS idx_ledger_due ON loop_ledger(status, check_due_at);
CREATE INDEX IF NOT EXISTS idx_ledger_key ON loop_ledger(sid, campaign_id, target, action_type);

-- 2. 负反馈冷却拦截表（吃一堑长一智：人工否决 + 外环 LOSS 自动写入）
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

到期拉取 `executed_at` 之后 7 天内的真实报表数据，按动作类型走死公式打分：

| 动作类型 | `WIN`（有效） | `LOSS`（误判 / 翻车，触发止损与反哺） | `NEUTRAL` |
| :--- | :--- | :--- | :--- |
| **`negative_exact`**（影子模式） | `after_spend > 0` 且 `after_orders == 0` → 计入 `net_saved_amount` | `after_orders > 0` 且 `after_acos <= target_acos * 1.2` → 计入 `missed_orders`（**误否**） | `after_spend == 0`（无流量） |
| **`reduce_bid`**（真实执行） | ACOS 下降且 7d 订单跌幅 `< 20%` | 7d 订单暴跌 `>= 40%` 或曝光骤降 `>= 60%`（**打崩流量**） | 指标波动在正常区间内 |
| **`scale_up`**（真实执行） | 7d 订单增长且 `after_acos <= target_acos * 1.15` | `after_acos >= target_acos * 1.5` 或花费增幅 `>= 50%` 且无增量单（**烧钱失控**） | 变化不显著 |

---

## 四、外环每日触发逻辑（4 步闭环）

每天定时巡检启动时，在跑新巡检**之前**先执行外环验收函数 `run_outer_loop_check()`：

1. **捞到期账单**：查询 `loop_ledger` 中 `status = 'PENDING_CHECK' AND check_due_at <= now` 的记录。
2. **精准对齐拉数**：按 `(sid, campaign_id, target)` 和精确日期窗 `[executed_at, check_due_at]` 从 CSV / 领星拉取真实表现（杜绝跨活动串行与重复累加）。
3. **判定并分流动作**：
   - **命中 `LOSS`（翻车）**：
     1. 更新账本 `status = 'LOSS'` 并记录 `missed_orders` 或单量跌幅；
     2. **自动写入 `rejection_guard`**（默认冷却 30 天），以后内环 `core/policy.py` 见到同一个词直接拦截，绝不重犯；
     3. **自动导出 1 条坏样本**追加进 `evals/cases/auto_bad_cases.jsonl`，纳入后续回归测试；
     4. 若为 `live` 真实执行，立刻推一条**飞书高优止损卡片**（附带 `action_id` 一键回滚按钮）。
   - **命中 `WIN`**：更新账本 `status = 'WIN'` 与 `net_saved_amount`。
4. **周度透明战报**：每周五汇总外环账本，强制同时输出 **4 个硬指标**（按币种分组）：
   - 已验收动作总数
   - 胜率（`WIN / (WIN + LOSS)`）
   - 净省花费 / 增量订单
   - **误杀/翻车次数与损失明细**（严禁只报喜不报忧）
