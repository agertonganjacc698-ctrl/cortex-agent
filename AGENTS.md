# Cortex 研发规约

只改本仓。[队列](TASK.md)同时只做一张卡。按 ID 查[合同](docs/refactor/08_STAGE_A_TASK_CARDS.md)。Stage A 禁止新增业务、读取飞书 SOP（含 04、07）或自行启动下一阶段。

- 简单低风险任务直接做并自检。普通任务一人改、一人独验。复杂跨模块任务才组队。派工只传目标、任务和通过标准。
- 开工定范围和验收标准。只修当前阻断或重大安全问题，先隔离风险。无关旧问题一句记入待办。超范围先报批，禁止递归拆卡和临时加码。
- 验真实结果和副作用，守住基线。返工最多两轮，同一检查连败先验共同假设。仍失败就停，主管在授权内裁决，团队任务交用户决定。
- 按主体、任务、工作区、网络和预算验权。缺权限或隔离就停。遵守只读、审批和取消，拒绝或超时不得换路。
- 写入默认预演，±20% 硬闸先于写开关。结果未知或已写未结算，保留原单和幂等键，仅授权回查。历史失败不证明未发出，禁止重放。
- 安装、删除、付费、外发、创建自动化、改团队提示词和远端操作分别须明确批准。本地提交后停下汇报。
- 改代码、验收或发布时按需读 [cortex-change](.agents/skills/cortex-change/SKILL.md)。交接只写目标、改动、验证结果、剩余问题。
- [docs/decisions/](./docs/decisions/) —— 8 份 ADR，为什么这么选

## 规则与强制器

| 规则 | 强制器 |
|---|---|
| 本地与 CI 全量测试 | `python -m pytest -q` 按 [testpaths](pyproject.toml) 收集，[根目录钩子](conftest.py) 在筛选前检查两套用例均非空，见[收集回归](tests/test_pytest_collection.py) |
| 测试与评测副作用 | [pytest 隔离与回收](conftest.py)、[产品评测临时报告](tests/test_evals.py)、[构建缺依赖时不写入](tests/test_build_standalone.py) |
| Python 行内豁免 | [`python scripts/check_suppressions.py`](scripts/check_suppressions.py) 对照 Git 基线查增量、同行原因、期限和批准人字段。审批真实性由人核对。见[回归](tests/test_suppressions.py) |
