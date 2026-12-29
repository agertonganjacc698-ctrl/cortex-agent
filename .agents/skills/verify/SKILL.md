---
name: verify
description: Cortex 合并前验证与新会话独立验收规程：只验证举证，必跑静态与真实 CLI 两命令，Diff 真实环境至少 3 个对抗/边界用例，同错或环境连续失败 2 轮熔断 BLOCKED，交付 PASS/PASS+NOTES/FAIL/BLOCKED 裁决。
---

# verify

- 只验证与举证：禁止修改业务、放宽断言或守卫、mock 核心链路；发现问题只报告。
- 每次豆包 CLI 验收须新开空白会话，由验收者亲自在仓库根目录运行两条完整命令（`CPY` 为现有 Python 环境，未设置用 `python3`），禁止静审或他人代跑：

```bash
"${CPY:-python3}" -B scripts/verify_core.py --static
"${CPY:-python3}" -B scripts/verify_core.py
```

- 必须贴出命令、环境（CPY/Python 版本、OS、工作目录）、退出码与真实输出，不得只写“通过”。
- 针对本次 Diff 在真实环境至少执行 3 个对抗/边界用例（不得 mock 核心），保留命令、环境、退出码及真实 before/after 或出参落盘/截图。
- 同一错误或环境问题连续失败 2 轮，立即裁决 `BLOCKED`，停止重试，禁止换命令、换环境或换路径绕过。
- 交付裁决：`PASS`（全部通过证据齐全）、`PASS+NOTES`（通过附非阻断观察）、`FAIL`（真实失败或证据不符）、`BLOCKED`（环境/权限缺失或连续 2 轮失败）。
- 交付必须包含：命令环境、真实 before/after 或出参落盘/截图、对抗结果与盲区；缺任一项裁决无效。
- `features.json` 仅在对应真实链路实际通过后才可翻绿（`passing`），禁止凭静态检查或预期预先翻绿。
