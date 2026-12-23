# ADR-0045 · Amazon 垂直化重构就地落在 cortex_agent 包内

- **日期**：2026-12-23
- **状态**：已采纳
- **依据**：2026-12-23 会话，Stage A Card 01（A1 立宪建壳）

## 背景
重构文档包（`docs/refactor/`）按「新建仓库 `amazon-cortex-v2/`、四层目录平铺在仓库根目录」设计。
但本仓库已经以 `cortex-agent` 包发布，被 KLIEOP 和现有用户直接消费：pip 包名、
console script `cortex = cortex_agent.cli:main`、`cortex chat -p ... --output-format stream-json`、
`cortex serve`（127.0.0.1:8765）以及 `cortex_agent.__version__` 单一版本源都是外部契约。
另起新仓会切断包分发与升级链路，也会丢掉现有提交历史。

同时旧仓的 160+ 文件与旧测试尚未到 Stage A 清理切片，宪法门禁若立刻全仓扫描，
会被尚未迁走的旧模块文件名和旧 `tests/` 卡死。

## 决策
不建新仓、不复制旧仓，在当前仓库就地重构，落在现有 `cortex_agent/` 包壳内：

- 保留 `cortex_agent` 包壳与全部外部契约（包名、console script、stream-json、serve 端口、
  单一版本源），CLI 与 service 旧实现暂留到后续 Stage A 清理切片。
- 四层映射到包内：`cortex_agent/core/`、`cortex_agent/amazon/`、`cortex_agent/adapters/`、
  `cortex_agent/config/`、`cortex_agent/evals/`，入口预留为 `cortex_agent/main.py`。
- 将 kit-2 的 8 份 `docs/refactor/*.md` 原样复制到本仓 `docs/refactor/`。
- 防写胖宪法不整份覆盖现有 `AGENTS.md`，而是把 Stage A/B 隔离门禁、目录白名单与体量红线、
  ACI 防呆与资金安全铁律合并进现有五步开发流、落档纪律和发布纪律；`CLAUDE.md` 维持入口不动。
- 新增 `scripts/check_constitution.py` 并把路径适配到包内结构：
  `CODE_DIRS` 指向 `cortex_agent/{core,amazon,adapters}`，入口检查 `cortex_agent/main.py`，
  单向依赖检查识别绝对与相对导入（`import core` / `from core...` / `from .core...` /
  `from cortex_agent.core...` 等），pytest 指向 `cortex_agent/evals`。
- 禁止文件名扫描跳过生成/运行时目录，并用 `LEGACY_STAGE_A_EXCLUDE` 显式列出旧 `tests/`、
  旧构建脚本与尚未迁移的顶层旧模块；该豁免表在 Stage A 清理切片完成后删除。

## 理由
- 就地重构保住 pip 分发、KLIEOP 调用契约和 git 历史，避免双仓维护与外部契约漂移。
- 把四层收进 `cortex_agent/` 命名空间，既满足包内单向依赖与行数门禁，也不会与旧模块冲突。
- 显式旧路径豁免让 A1 门禁立即可跑，同时把「清理后必须移除豁免」写成硬约束，防止豁免永久化。
- 否掉的选项：另起 `amazon-cortex-v2` 新仓（切断现有发布链路）、照搬宪法整份覆盖 `AGENTS.md`
  （丢掉已有五步开发流、落档纪律和发布纪律）、原地修改旧模块名以通过扫描（越出 A1 切片范围）。

## 后果
- Stage A 清理切片之前，旧业务模块与旧 `tests/` 继续留在仓库，新门禁通过
  `LEGACY_STAGE_A_EXCLUDE` 跳过它们；清理切片必须删旧文件并清空豁免表。
- `docs/refactor/00_AGENTS_CONSTITUTION.md` 等原样文档中的 `amazon-cortex-v2/` 根目录路径
  是通用模板，本仓实际落位以本 ADR 与 `AGENTS.md` 的包内目录白名单为准。
- `cortex_agent/main.py` 在本切片只预留路径，实际入口按 Card 12（A4）接入。
