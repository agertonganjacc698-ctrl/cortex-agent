# 07 [Stage B 专用] 本地 Codex 飞书 SOP 全量通读与二次规划指令手册

> **触发前提（硬门禁）**：**只有当 Stage A（纯减肥）全部完成、仓库已打上 `v2.0-clean-baseline` 标签且 E01~E19 全部通过后，才能执行本手册！**
> 绝不要在 Stage A 减肥中途提前运行本指令。

---

## 一、给本地 AI 编码助手的硬性执行协议

### 第 1 步：全量盘点（严禁遗漏）
1. 扫描用户指定的飞书导出目录（默认 `./feishu_wiki_export/`，或通过本地飞书 CLI / API 拉取至该目录）。
2. 列出目录下**全部文件清单**（`.md` / `.txt` / `.pdf` / `.docx` / `.csv`），统计总文件数与每篇字数，写入 `tmp/wiki_read_progress.md` 作为打卡清单。

### 第 2 步：逐篇完整通读（严禁抽样、严禁看标题下定论）
1. 按打卡清单**分批、逐篇完整读取**每一篇文档内容（大文件分片读完），每读完一篇立刻在 `tmp/wiki_read_progress.md` 标记 `[x]` 并写 3 句以内核心摘要。
2. 只要清单里还有任何一篇未标记 `[x]`，**严禁进入第 3 步下结论**；遇到无法解析的文件必须标 `UNREADABLE` 并如实报告。

### 第 3 步：按「五分法」切分并适配干净底座
全部读完后，基于已经减肥完成的 `v2.0-clean-baseline` 底座，严格按 `04_FEISHU_WIKI_MAPPING.md` 落位：
1. **填满 `docs/refactor/04_FEISHU_WIKI_MAPPING.md`**：逐篇标明归属（`Workflow / Skill / System Prompt / 静态知识库 / 丢弃`）及目标路径。
2. **产出适配增量计划**（**不改 `core/` 内核架构**）：
   - 确定性公式与阈值 → 规划进 `amazon/` 与 `config/policy.json`；
   - 场景打法与禁令 → 起草 ≤30 行的 `config/skills/*.md` 草案；
   - 真实踩坑案例 → 追加为 `evals/` 的 E20+ 测试用例；
   - **冲突显式上报**：若飞书 SOP 与 Stage A 默认规则冲突，单独列出《冲突与待拍板清单》，严禁私自替人类决定。

### 第 4 步：强制停机等待人类拍板（Hard Stop）
向人类汇报以下 4 项后**必须停机**，等人类回复“确认 Stage B 规划”再按切片 B2 动工：
1. 已完整通读的文件总数与清单；
2. 五分法归类落位总览；
3. 与 Stage A 默认规则的冲突清单；
4. B2 切片的最小改动文件清单（严守单文件 ≤300 行）。

---

## 二、一键喂给 Codex / Claude Code 的 Stage B 启动指令

等 Stage A 减肥验收通过后，把飞书导出文件放进 `./feishu_wiki_export/`，直接复制下面这段话发给本地 Codex / Claude Code：

```text
Stage A 减肥底座（v2.0-clean-baseline）已验收通过，现在正式进入 Stage B（飞书 SOP 垂直适配）。

请严格阅读 AGENTS.md、04_FEISHU_WIKI_MAPPING.md 和 07_CODEX_FEISHU_INGEST_PROMPT.md，按四步协议执行：
1. 扫描并列出 ./feishu_wiki_export/ 下的全部飞书 SOP 文件；
2. 分批、逐篇完整读完每一篇（严禁抽样或漏读，读完一篇在 tmp/wiki_read_progress.md 打勾）；
3. 全部读完后，用「五分法」填满 docs/refactor/04_FEISHU_WIKI_MAPPING.md，并基于现有干净底座列出 B2 适配规划（Skill 草案、规则补充、E20+ 错题本用例与冲突清单）；
4. 汇报完成后强制停下来等我拍板确认，不要直接修改代码。
```
