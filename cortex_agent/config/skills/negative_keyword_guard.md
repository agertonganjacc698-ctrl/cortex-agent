---
id: amazon.negative_keyword_guard
title: 亚马逊搜索词否词防护
triggers: ["否词", "否定", "negative", "搜索词", "烧钱词", "误伤"]
required_tools: ["run_ads_rules", "submit_proposal"]
---

## Workflow
1. 先调用 `run_ads_rules` 读取确定性引擎的候选清单，严禁跳过工具直接看原表。
2. 逐条核对 `negative_candidate` / `reduce_bid`：是否命中保护词、品牌词、历史否决冷却。
3. 区分根因：流量不相关 → 精准否定；词相关但转化差 → 降竞价或转 Listing 诊断。
4. 孤立长尾词优先 `NEGATIVE_EXACT`，避免短语否定误伤相关高转化词。
5. 报表过期（stale）时只观察，不提交任何实时调价提案。

## Hard Stops
- 绝不否定 `protected_terms` 与品牌词；命中即改 `observe` 或小幅 `adjust_bid`。
- 单次调价/预算幅度 ≤±20%，且必须先过 `policy.check_proposal`。
- 库存天数 <14 天时，禁止推荐放量或加预算。
- 缺少 14 天以上样本或未触及动态花费红线时，只给 `observe`。

## Output
每条建议包含：`搜索词`、`活动 ID`、`30d 点击/花费/订单`、`判定标签`、`证据与根因`、`替代安全方案（若被拦截）`。
