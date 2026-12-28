# Cortex 文档索引

按[根规约](../AGENTS.md)查[执行队列](../TASK.md)当前项。按需查[交接快照](../STATE.md)和下表，设计与历史记录不授权实施。

## 要查什么

| 问题 | 入口与用途 |
|---|---|
| 授权、交接、阶段放行 | [治理](GOVERNANCE.md) |
| 可改哪里、怎样验 | [08 合同](refactor/08_STAGE_A_TASK_CARDS.md) · [05 复测](refactor/05_EVALS_AND_MIGRATION.md) |
| 消费者、现状、选型 | [01 取舍](refactor/01_CUT_AND_KEEP_MATRIX.md) · [02 架构](refactor/02_TARGET_ARCHITECTURE.md) · [09 复用](refactor/09_FEASIBILITY_AND_REUSE.md) |
| 历史证据 | [D01](tasks/D01-baseline.md) · [F04a](tasks/F04a-assessment.md) |
| 专题 | [巡检](tasks/A07.md) · [资金](tasks/SC28.md) · [选型](tasks/F04.md) |
| 另批候选 | [03 流程](refactor/03_AMAZON_CHAIN_SPEC.md) · [06 进化](refactor/06_DUAL_LOOPING_SYSTEM.md) |

## 决策沿革

[全部 ADR](decisions/README.md)记录决策发生时的依据。冲突处按现行根规约与后续决定处理。

- [0048 消费证据](decisions/0048-consumer-driven-stage-a.md)与 [0049 外部 Agent 交接](decisions/0049-cortex-as-an-external-agent.md)是历史背景。保留可交接原则，旧整组退役和旧排期不再适用。
- [0050 原生内嵌目标](decisions/0050-native-runtime-and-capability-building.md)与 [0051 模型适配](decisions/0051-model-adaptive-runtime.md)说明职责边界和同题验证。
- [0052 可移植契约与选型](decisions/0052-portable-contracts-before-rust.md)说明评估前移和迁移的证据条件，不能据此直接改写运行时。
- [0053 评估后的验收取舍](decisions/0053-apply-baseline-findings.md)说明同单防重、启动调用者和工具实收如何影响开发验收。
