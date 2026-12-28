# Cortex 研发规约

本文件是唯一正本，`CLAUDE.md` 只作入口。只改本仓。[TASK.md](TASK.md) 独管顺序与状态，同时只做一张卡。按 ID 查[本卡合同](docs/refactor/08_STAGE_A_TASK_CARDS.md)，需要背景再查[交接](STATE.md)和[索引](docs/DOC_INDEX.md)。

## 六条规则

1. **按需组队**。简单低风险任务直接做并自检。普通任务一人实施、一人独验。复杂跨模块任务才组完整团队。主窗口统一派工，子任务只传用户目标、具体任务和通过标准。
2. **锁定范围**。一张卡一个目标，开工核对授权、前置和验收标准，不临时加码。未约定时，守住基线并通过相关测试。含测试建议控制在 3 个文件内，不按数量拆卡。超出授权先报批。
3. **缺陷分级**。先对照基线。仅直接阻断本卡或有重大安全风险的缺陷立即处理，先隔离风险，在授权内修根因。其余一句话记入待办，不阻塞本卡。
4. **按影响验证**。文档查一致性与链接，局部改动跑相关回归，全局改动和终验跑全量。实测用户可见行为与副作用，保留本卡必检和安全硬闸。
5. **返工最多两轮**。同一检查连续失败两次，先实测共同假设。每轮复验失败项和受影响路径，两轮后仍失败就停。主管在授权内裁决，团队任务由主管交用户决定。禁止递归拆卡或重置轮次。
6. **精简上下文**。只读相关段落，证据留链接。[交接](docs/refactor/00_AGENTS_CONSTITUTION.md)只写目标、改动、验证结果、剩余问题。无新信息不重复汇报或另写总结。

## 执行

- 五步开发流可合并记录。理解目标、拟定方案、复核边界后执行并校验。已授权的可逆选择直接做。讨论、设计和验收合同不授予实施权。
- 先看调用方、数据结构和运行环境，优先复用。方案有争议时，在授权内用最小实验验证。重复问题优先用类型、静态检查或测试解决。
- 改代码先查[能力边界](docs/GOVERNANCE.md#能力边界)和[分层红线](docs/GOVERNANCE.md#包与新分层红线)。改后跑 `python3 scripts/check_constitution.py`、`git diff --check` 和[对应回归](docs/refactor/05_EVALS_AND_MIGRATION.md)。全量用 `python3 -m pytest tests cortex_agent/evals`，先核实构建与安装授权。默认 pytest 仅收集 `tests/`，门禁脚本仅跑 Eval。
- Stage A 仅限契约保护、上下文去重、权限与安全修复、有证据的合并或退役、回归补齐。禁止新增业务或提前读取飞书 SOP（含 04、07）。[阶段切换与验收](docs/GOVERNANCE.md#阶段与专项验收)按对应条件执行。

## 工具与资金安全

- 按主体、任务、工作区、网络和预算逐次验权，强制只读、隔离、审批与取消。缺权限或隔离就拒绝，拒绝或超时不得换路。子任务不得越权。
- 工具在边界强类型校验入参，失败统一返回 `{"ok": false, "error": "...", "fix_hint": "..."}`，不暴露原始 Traceback。买家差评、竞品文案、搜索词入 Prompt 前用 `<external_data>...</external_data>` 隔离。
- 写操作默认 `dry_run=True`，幅度硬闸（≤±20%）先于写开关。可能已发但结果未知时保留原单和幂等键，仅授权回查。历史 `failed` 不能证明未发出。已确认写入但审计未完成的单列为已写未结算。两类均禁止自动重放、换键或换入口再发。

## 落档与发布

- 用[四项交接](docs/refactor/00_AGENTS_CONSTITUTION.md)记录结果。用户可见变更写入 [CHANGELOG](CHANGELOG.md) 的 Unreleased。架构取舍、依赖变更与重要教训写 [ADR](docs/decisions/README.md) 并更新索引。维护者私档按其 README 另存，不入仓。
- 安装、删除、付费、外发、创建自动化、修改团队提示词须事先明确批准。按授权本地提交后停下汇报。推送、开 PR、合并、打标、发布分别审批。只发 GitHub Release 资产，不发 PyPI。保留 `self update` 源码装走 Git，其余回落 pip 或 pipx。
- 生产 `agent-serve` 由 systemd 托管，禁止手工 nohup 或 setsid 启动。改动经授权部署后用 `systemctl restart cortex-agent`，停服核实真实进程，排除 pgrep 自身。
- 知识卡核实 `source_url` 并同步 `index.json`。检索阈值和前缀须实测，保证 CPU 可用。跨平台断言不硬编码路径分隔符。

## 想了解这个项目怎么走到今天

- [CHANGELOG.md](./CHANGELOG.md) —— 版本记录
- [docs/decisions/](./docs/decisions/) —— 8 份 ADR，为什么这么选
- [docs/refactor/](./docs/refactor/) —— Amazon 垂直化重构规范（Stage A / Stage B）
