# Cortex 架构

## 入口与链路

- `cortex_agent/__main__.py` → `cli.py:main`；`serve` 为本地接口，`service.py` 负责会话。
- 三条诊断 CLI 分别走 `listing_audit.py`、`review_audit.py`、`offer_audit.py` 的 `audit` → `render`。
- 另一条路径 `cortex_agent/main.py`：`adapters/csv_loader.py` 读取 → `amazon/rules_ads.py` 的 `SearchTermRow` 与规则 → `--offline` 确定性复核，非离线可选 `core/loop.py` 复核 → `core/policy.py` 的 `ActionProposal` 与策略校验，审批在 `core/approval.py` → `core/store.py` SQLite 持久化，`main.py` 写本地提案 JSONL。

## 边界

- `features.json` 登记本地三项能力，状态为 `passing`/`failing`。
- `main.py` 路径不代表全仓；Stage A 只重构，目录、数据结构与边界保持不变。
