# Cortex 研发规约

只改本仓。[队列](TASK.md)同时只做一张卡。按 ID 查[合同](docs/refactor/08_STAGE_A_TASK_CARDS.md)。Stage A 禁止新增业务、读取飞书 SOP（含 04、07）或自行启动下一阶段。

- 简单低风险任务直接做并自检。普通任务一人改、一人独验。复杂跨模块任务才组队。派工只传目标、任务和通过标准。
- 开工定范围和验收标准。只修当前阻断或重大安全问题，先隔离风险。无关旧问题一句记入待办。超范围先报批，禁止递归拆卡和临时加码。
- 验真实结果和副作用，守住基线。返工最多两轮，同一检查连败先验共同假设。仍失败就停，主管在授权内裁决，团队任务交用户决定。
- 按主体、任务、工作区、网络和预算验权。缺权限或隔离就停。遵守只读、审批和取消，拒绝或超时不得换路。
- 写入默认预演，±20% 硬闸先于写开关。结果未知或已写未结算，保留原单和幂等键，仅授权回查。历史失败不证明未发出，禁止重放。
- 安装、删除、付费、外发、创建自动化、改团队提示词和远端操作分别须明确批准。本地提交后停下汇报。
- 改代码、验收或发布时按需读 [cortex-change](.agents/skills/cortex-change/SKILL.md)。交接只写目标、改动、验证结果、剩余问题。
- [架构决策索引](docs/decisions/README.md)

## 规则与强制器

| 规则 | 强制器 |
|---|---|
| 本地与 CI 全量测试 | `python -m pytest -q` 按 [testpaths](pyproject.toml) 收集，[根目录钩子](conftest.py) 在筛选前检查两套用例均非空，见[收集回归](tests/test_pytest_collection.py) |
| 测试与评测副作用 | [pytest 隔离与回收](conftest.py)、[产品评测临时报告](tests/test_evals.py)、[构建缺依赖时不写入](tests/test_build_standalone.py) |
| 测试仓库边界 | [非仓目录](tests/conftest.py)用于[检查点](tests/test_checkpoint.py)和[工程代理](tests/test_parity_rest.py)，[项目切换](tests/test_task_scope.py)用独立样本 |
| Python 行内豁免 | [`python scripts/check_suppressions.py`](scripts/check_suppressions.py) 对照 Git 基线拦截新增整文件和区间豁免，核对同行原因、期限和批准人字段。审批真实性由人核对。见[回归](tests/test_suppressions.py) |
| Python 版本兼容 | [CI 版本矩阵](.github/workflows/ci.yml) 收集并运行[存储测试](cortex_agent/evals/test_store.py)等回归 |
| 新分层体量与导入方向 | [分层门禁](scripts/check_constitution.py) 查模块、行数和静态导入 |
| SQLite 连接与写锁 | [连接生命周期回归](tests/test_sqlite_lifecycle.py) 覆盖建表失败、读写异常、整批回滚与后续写入 |
| CLI、版本与索引 | [仓库契约](tests/test_repository_contracts.py) 查入口、版本来源、ADR 和知识索引、来源字段非空 |
| 工具与外部数据 | [循环回归](cortex_agent/evals/test_loop.py) 查参数错误和评论隔离，[分派回归](tests/test_tool_dispatch_result.py) 查模型可见文本 |
| 审批幅度与回执 | [幅度边界](cortex_agent/evals/test_policy.py)、[写开关顺序](cortex_agent/evals/test_approval.py)、[MCP 丢回执与审计失败](tests/test_mcp_write.py) |
| 隔离与预算 | [子任务角色工具集](tests/test_subagent_roles.py)、[模型每日费用和单次超时](cortex_agent/evals/test_llm.py) |
| 更新计划与样例报告 | [源码和包更新命令](tests/test_updater.py)、[候选词归属](tests/test_eval_regression.py)、[报告与摘要读回](tests/test_rule_engine.py) |
| 发布版本 | [发布工作流](.github/workflows/release.yml) 在发布前校验标签与包版本一致、变更记录非空 |

人员分工、范围与审批、来源真实性和阶段放行由主管核对。表内测试只覆盖所列行为。
