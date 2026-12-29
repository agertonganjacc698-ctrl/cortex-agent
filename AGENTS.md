# Cortex 规约

只改本仓。范围见 [TASK.md](TASK.md)，验证见 [SKILL.md](.agents/skills/verify/SKILL.md)。Stage A 只重构，不新增业务、不接飞书 SOP、不换阶段。

```bash
# CPY 默认 python3
"${CPY:-python3}" -B -m cortex_agent serve --host 127.0.0.1
"${CPY:-python3}" -B scripts/verify_core.py --static
"${CPY:-python3}" -B scripts/verify_core.py
```

- 按主体、任务、工作区、网络和预算验权；保留权限、审批、取消、只读与隔离，缺权限或隔离即停，拒绝/超时不得换路。
- 写入默认预演；±20% 硬闸先于写开关；结果未知或已写未结算保留原单和幂等键、仅授权回查，历史失败不证明未发出，禁止重放。
- 不删减权限/审批/幂等/硬闸逻辑，不放宽断言、不 mock 核心、不删检查绕过门禁。
- 安装、删除、付费、外发、创建自动化、改团队提示词及每项远端操作须分别明确批准；获准本地提交后停下汇报。
- 不引入未批准依赖；不提交、不发布、不启动未批准任务。
