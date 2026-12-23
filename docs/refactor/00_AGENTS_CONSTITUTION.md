# AGENTS.md — Amazon Cortex v2 防写胖宪法（Anthropic 工程纪律版）

> 本文件面向所有在本仓库工作的 AI 编码助手（Claude Code / Codex / Cursor / Kiro）及人类维护者。
> **最高铁律：先减肥（Stage A），验收通过后再适配飞书 SOP（Stage B）。严禁两件事混在一起干！**

---

## 1. 两阶段严格隔离门禁

- **当前若处于 Stage A（减肥期）**：
  - 只允许做“切除无关模块、合并双胞胎文件、修复已实锤源码硬伤、补齐 19 条基础 Eval”。
  - **严禁**提前读取飞书 SOP、**严禁**顺手增加任何新业务需求。
  - 只有当 Stage A 全部验收通过并打上 `v2.0-clean-baseline` 标签后，才允许进入 Stage B。
- **进入 Stage B（飞书 SOP 适配期）后**：
  - 第一步必须执行 `docs/refactor/07_CODEX_FEISHU_INGEST_PROMPT.md` 全量通读飞书 SOP 并等人类确认规划，确认后再逐切片落位。

---

## 2. 绝对禁止事项（违反即打回）

1. **禁止引入任何写代码 / Coding Agent 能力**：不得编写或迁移 `code_agent`、`patcher`、`git_workflow`、`code_review`、`workspace`。
2. **禁止引入重型离线检索与过度记忆基建**：不得引入 ONNX 向量模型、自研分词器、语义向量库、记忆衰减算法、本地 OCR/Vision。持久化只允许 `AGENTS.md` + 单个 SQLite（`core/store.py`）。
3. **禁止新建“双胞胎文件”**：修改功能必须改现有文件，严禁出现 4 个 UI 文件或 10 个安全文件并存。
4. **禁止提交临时目录**：测试产物一律入 `.gitignore` 忽略的 `tmp/`，严禁出现 `cortex_test_*`。
5. **禁止硬编码品类词表或固定币种金额**：品类词归 `config/profiles/*.json`，花费门槛按客单价与目标 ACOS 动态计算。

---

## 3. 锁死目录白名单 & 体量红线

```text
amazon-cortex-v2/
├── config/          # policy.json、profiles/*.json、skills/*.md、knowledge/*.md
├── core/            # 极简内核（严格 ≤5 个 .py：loop, policy, approval, store, llm）
├── amazon/          # 亚马逊确定性引擎（rules_ads, rules_listing, calc_profit, inventory_guard, shadow）
├── adapters/        # 外部数据源与通知（csv_loader, lingxing, spapi, feishu）
├── evals/           # 离线回归错题本（cases/, run_evals.py）
├── docs/            # 架构与重构规范
└── main.py          # 唯一入口（CLI + 本地服务）
```

- **单文件行数上限**：任何 `.py` 文件 **≤300 行**（`core/loop.py` 死守 **≤200 行**）。
- **单次变更切片上限**：每次只做 1 个垂直切片（Vertical Slice），单次改动不超过 3 个文件，改完立刻跑验收。
- **单向依赖铁律**：`amazon/` 严禁 import `core/` 或 `adapters/`；`core/` 严禁 import `amazon/`。

---

## 4. Anthropic ACI 工具防呆与资金安全铁律

- **工具防呆（Poka-Yoke）**：所有工具必须强类型校验入参，失败绝不抛原始 Traceback，统一返回 `{"ok": false, "error": "...", "fix_hint": "..."}`。
- **外部文本隔离**：买家差评、竞品文案、搜索词入 Prompt 前必须包裹 `<external_data>...</external_data>`。
- **资金安全硬闸**：所有写操作默认 `dry_run=True`；幅度硬闸（≤±20%）排在写开关之前；写接口超时严禁盲目重试（必须带幂等键并先回查线上值）。
