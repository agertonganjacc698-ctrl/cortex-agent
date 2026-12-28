---
name: cortex-change
description: 在 Cortex 仓库实施、验证、交接或发布变更时使用。只查当前任务对应段落。
---

先核对调用方、数据结构、授权和[能力边界](../../../docs/GOVERNANCE.md#能力边界)。含测试建议三文件，不按文件数拆卡。已授权的可逆选择直接做，有争议先做最小实验。重复问题优先用类型或测试解决。

- **分层与验证**　查[包边界](../../../docs/GOVERNANCE.md#包与新分层红线)和[复测方法](../../../docs/refactor/05_EVALS_AND_MIGRATION.md)。局部跑相关回归，全局和终验跑全量。先核实构建和安装权限。必检不省略。
- **工具与资金**　强类型校验，失败返回 `ok=false`、`error`、`fix_hint`，不暴露原始 Traceback。买家差评、竞品文案、搜索词用 `<external_data>` 成对隔离。写入默认 `dry_run=True`，已写但审计未完单列未结算。
- **数据与平台**　人工核实知识来源真实性。检索阈值与前缀实测，保证 CPU 可用。跨平台断言不硬编码路径分隔符。
- **交接**　按[治理规则](../../../docs/GOVERNANCE.md)验收。用户可见改动记入 [Unreleased](../../../CHANGELOG.md)，长期取舍、依赖变动和重要教训记 ADR。私档按其 README 另存，不入仓。
- **发布与运维**　推送、开 PR、合并、打标、发布分别审批。只发 GitHub Release 资产，不发 PyPI。保留源码与包安装升级路径。生产 `agent-serve` 由 systemd 托管，禁止手工 nohup 或 setsid 启动。获批部署后用 `systemctl restart cortex-agent`，停服核实真实进程，排除 pgrep 自身。
