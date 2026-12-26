# Cortex 文档索引

先读[根规约](../AGENTS.md) → [交接快照](../STATE.md) → [执行队列](../TASK.md)，再按问题查下表。任务顺序、当前状态与分支触发条件只看队列。设计和历史记录不能授权实施。

## 要查什么

| 问题 | 入口与用途 |
|---|---|
| 谁能开工、怎样收片 | [治理规则](GOVERNANCE.md)管准入与独立验收。[00 执行单](refactor/00_AGENTS_CONSTITUTION.md)提供评估与交接模板 |
| 某项能力为何保留，最多能改哪里 | [01 能力取舍](refactor/01_CUT_AND_KEEP_MATRIX.md)查消费者、工具与按行为拆分建议。[08 验收合同](refactor/08_STAGE_A_TASK_CARDS.md)查 ID、文件上限、正反例与失败处理 |
| 当前入口和目标架构有什么区别 | [02 运行时](refactor/02_TARGET_ARCHITECTURE.md)区分已有入口、六项逻辑职责与可移植行为。以固定版本的实际调用和回包核对事实 |
| 哪些结果能签发 | [05 验收](refactor/05_EVALS_AND_MIGRATION.md)查 D01、G0–G8、基础评测和放行条件。收集、执行和实测收益分开记录 |
| 要不要引入新组件 | [09 可行性与复用](refactor/09_FEASIBILITY_AND_REUSE.md)查历史复演、上游快照与否决条件。版本和许可须在采纳前复核 |
| 规则、流程和进化怎样区分 | [03 业务规则与流程样例](refactor/03_AMAZON_CHAIN_SPEC.md)和 [06 双环复核](refactor/06_DUAL_LOOPING_SYSTEM.md)保留业务判据。新流程、调度和进化属于另批候选 |

## 评估证据

- [D01 双基线](tasks/D01-baseline.md)记录版本指纹、测试差集、假执行器的回执丢失反例和未测入口。
- [F04a 首次探活](tasks/F04a-assessment.md)记录双入口工具暴露、加载和首用测量，以及 PyO3 状态汇总方案未通过选型的原因。

## 高风险专题

- [A07 巡检只读](tasks/A07.md)追踪 CSV、MCP 临时文件、领星和隐式写入。阻断风险与恢复权限分开验。
- [SC28 资金动作](tasks/SC28.md)对照已提交基线和本地修订。核对认领、幂等、未知结果及交接。
- [F04 可移植契约与 Rust 评估](tasks/F04.md)区分只读评估、七类契约、单组件原型和路线决策。

上述专题提供评审方法。未验证的模型收益、跨平台隔离、原生性能和真实接入仍需证据。Stage A 封存后续飞书资料，不读取 04、07 或 SOP。Stage B 的启动条件以根规约为准。

## 决策沿革

[全部 ADR](decisions/README.md)记录决策发生时的依据。冲突处按现行根规约与后续决定处理。

- [0048 消费证据](decisions/0048-consumer-driven-stage-a.md)与 [0049 外部 Agent 交接](decisions/0049-cortex-as-an-external-agent.md)是历史背景。保留可交接原则，旧整组退役和旧排期不再适用。
- [0050 原生内嵌目标](decisions/0050-native-runtime-and-capability-building.md)与 [0051 模型适配](decisions/0051-model-adaptive-runtime.md)说明职责边界和同题验证。
- [0052 可移植契约与选型](decisions/0052-portable-contracts-before-rust.md)说明评估前移和迁移的证据条件，不能据此直接改写运行时。
- [0053 评估后的验收取舍](decisions/0053-apply-baseline-findings.md)说明同单防重、启动调用者和工具实收如何影响开发验收。
