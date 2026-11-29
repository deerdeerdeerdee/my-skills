# Skill 与门禁的有机演化规范（Thin Shell + Self-Describing CLI）

随着经验积累，允许 Agent 将高频工作流沉淀为专属 `SKILL.md`、可选 `gates.json` 或后续打包为全局 Plugin/CLI；但**禁止提前硬画模板，也禁止把零散知识碎片化为大量低价值 Skill**。

## 1. 何时才从文档/笔记晋升为新 Skill

满足下列任意条件时再新建独立 Skill，否则继续合并到已有文档或既有 Skill：
1. 同类工作流程在真实任务中**重复复用 ≥2 次**；
2. 该主题已形成稳定多步执行流 + 明确交付结构（通常沉淀有 ≥5 条高价值差异化规则）；
3. 存在容易犯错的合规红线或固定工具调用链（适合配套可选 `gates.json`）。

## 2. Skill 落位规范（项目级 vs 跨仓通用级）

Agent 通常在**仓库根目录**启动并扫描技能，切忌把可用 `SKILL.md` 藏在深层业务/研究子目录（否则技能加载器看不到）：

- **项目专属 Skill**：直接放到仓库根目录 `.agents/skills/<skill-name>/`，并在 `.gitignore` 用白名单保留追踪（例如 `.agents/*` + `!.agents/skills/` + `.agents/skills/*` + `!.agents/skills/<skill-name>/`）。
- **跨仓库通用 Skill**：集中维护在个人工具仓（如 `my-skills`），各工作仓通过 `npx skills add` 安装到 `.agents/skills/`，默认由 `.agents/skills/*` 忽略，不在各业务仓重复提交。

## 3. “薄 Skill 壳 + 自解释 CLI”设计准则

- **Skill 只装“大脑提示词”**：`SKILL.md` 写清触发条件、关键判断顺序、反例红线与“补充而非替换”纪律，保持精炼（推荐 ≤160 行，上限 300 行）；不要把长篇参考全文或海量命令表塞进 `SKILL.md`。
- **复杂能力下沉到工具本身**：若工作流配套了脚本或 CLI（当前为 PEP 723 + `uv run`，未来可升级为独立 `pyproject.toml` + `uvx`/`uv tool install` 包），**使用方式、参数说明与报错修复建议直接写进 CLI 的 `--help` 与 `--json` 返回中**；Skill 壳里只写“何时调哪个子命令 + `--help` 渐进查看参数”。
- **跨端命名与结构兼容**：目录名与 YAML `name` 全小写 ASCII kebab-case（≤64 字符）且严格一致；`description` ≥20 字符写明何时触发；所有相对链接必须真实存在；分发导向可配 `agents/openai.yaml`。

## 4. 创建与更新后的自动化质检（`check-skill`）

新建或修改任何 Skill 后，运行：

```bash
uv run <video-knowledge-ingest 目录>/scripts/knowledge_guard.py check-skill --path <技能目录>
```

通过条件：`ERROR = 0`（核验命名、描述、篇幅、相对链接完整性与隐私路径/密钥零泄漏）。通用跨仓工具 Skill 同步至个人工具仓后，即可供全项目通过 `npx skills add <owner>/<repo>@<skill>` 安装与升级。
