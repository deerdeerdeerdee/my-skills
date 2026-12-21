---
name: video-knowledge-ingest
description: 当需要把视频、播客或一手官方资料里的实用做法沉淀进当前仓库、生成给人直接学习的图文源文档、横向综合多位作者的差异化实战打法，并确保后续工作与项目技能真能用上时使用。先摸清仓库现状、执行栈与质检脚本，区分纯水片与同题多视角实操（支持低成本转写快读验真），沉淀到 L2 图文与 L1.5 场景策略矩阵，保持 L1 极简路由并用 uv run 护栏把关质量与接线。不适用于单条视频随手提问或纯本地转写检索（请直接用 video2agent-cli），也不适用于通用联网深度调研（请用 deep-research）。
---

# 视频×官方资料学习与落地流程

本技能是轻决策壳：筛选、快读验真、图文重构、跨流派综合和接线由 **Agent** 完成；防重看账本、环境体检、锚点与图片预算、Skill 防膨胀与接线检查交给 `knowledge-guard`（已全局安装时直接运行 `knowledge-guard` / `kguard`，或回退至 `uv run` [`scripts/knowledge_guard.py`](scripts/knowledge_guard.py)，随时用 `guide --json` 或 `<子命令> --help` 查参数）。

## 五步闭环

1. **摸清仓库现状与既有执行栈**：
   - 运行 `knowledge-guard doctor`（或 `uv run <本技能目录>/scripts/knowledge_guard.py doctor`）确认环境就绪。
   - **先看全仓再动笔**：通读当前仓库 `README.md`、`AGENTS.md`、项目自有技能（根目录 `.agents/skills/`）、自动化提示词（如 `prompts/`）及原生质检脚本。
2. **细粒度筛清单 + 免费转写快读验真**（详见 [references/triage.md](references/triage.md)）：
   - 优先用宿主视频工具或 `video2agent --json` 取元数据。B 站空间按 UID 分页，按 BV 号去重，**严禁整包盲目 `ingest`**，也**不要因为“主题已学过”就凭标题一刀切丢弃不同身份/流派的实战片**。
   - 先跑 `knowledge-guard triage-ledger --root . --action filter --ids ...` 对照账本去重（需横向捞回暂缓条目时加 `--include-deferred`）。
   - 分四档处置：**深度精学（`ingested`）**、**低成本转写快读验真（有新视角升格 `ingested`；真无新增记 `reviewed_no_delta` 且不凑冗余 L2）**、**暂缓备查（`deferred`，配 `--topic` 标签随时按主题捞回）**、**纯水片跳过（`skipped`，仅限鸡汤口号/软广/无关品类）**。
3. **四层沉淀：L1 极简路由 + L1.5 跨流派策略表 + L2 图文 + L3 缓存**（详见 [references/source-doc.md](references/source-doc.md) & [references/text-sources.md](references/text-sources.md)）：
   - **L1（日常执行外壳）**：`AGENTS.md`、核心工作流、`SKILL.md` 主文件与原生脚本只留**硬红线、主流程骨架与 1 跳路由指针**（严控体积 ≤14 KB、单行不超 700 字，杜绝把几十条细招压成“文字墙”拖笨模型）。
   - **L1.5（按场景按需加载的多流派策略矩阵）**：落在对应项目技能的 `references/` 下，按业务问题（而非按博主）横向并排整理多位成功实践者的打法，标清**适用前提 / 核心动作 / 禁用边界 / 视角来源 / 实盘状态**，撞到具体场景才加载。
   - **L2（Git 图文源文档层）**：每条 `ingested` 精学视频落到根目录 **`视频学习/<平台-作者或专题>/<视频ID>-<短标题>.md`** + `assets/<视频ID>/`，并在 `视频学习/README.md` 同时维护**按博主入口 + 按业务主题跨博主反查表**；`>= 8` 条系列按 **4–6 条/批**拆批产出。涉及法规/税费/平台政策须核一手官方原文，标 `[TEXT 源ID § 条款 @ YYYY-MM-DD]`。
   - **L3（原片临时缓存与可选冷备）**：本机 `~/.video2agent/` 原片按 **14–30 天 / 10–15 GB** 滚动清理（显式 `video2agent gc --sources --older-than-days 30 --max-gb 15 --dry-run --json` 留 `library.db` 索引）；云盘冷备纯属可选。
4. **分清“红线冲突”与“同题多解”**（详见 [references/consumption-and-gates.md](references/consumption-and-gates.md)）：
   - **红线/路线冲突（不可并存）**：撞上资金上限、合规红线、公司主体或品牌定位时，不擅自改旧规，发**五要素冲突决策卡**交人三选一（A 升级 / B 局部试跑 / C 维持原规记 `rejected_rule`）。
   - **策略/打法分歧（可按条件并存）**：同一业务问题在不同客户/市场/阶段本就有多种成功解法，**不要互相覆盖或错杀为冲突**，而是写清适用前提与禁用边界，并入 L1.5 多流派场景策略矩阵，后续靠实盘反馈分高下。
5. **技能演化质量、真实接线与收尾多检**（详见 [references/skill-authoring.md](references/skill-authoring.md) & [references/governance.md](references/governance.md)）：
   - **防僵尸技能 & 防膨胀**：新建或优化项目技能必须落 `.agents/skills/<name>/` 加 `.gitignore` 白名单、写清负边界、细招下沉 `references/` 且在 `SKILL.md` 全挂 1 跳触发条件、并在 `AGENTS.md` 路由表与对应自动化 `prompts/` 完成真实接线；达到 L1/L2 级大改须调用 `skill-creator`（默认 `auto` 模式）跑 A/B 验收。
   - **零黑话与四栏交账**：严格用大白话短句写业务文档；收尾必须先对照实时项目状态、任务看板与执行栈（`prompts/` + 技能 + 脚本），按**「已顺手落地 / 当下查漏补缺与探索小实验 / 已备好待触发 / 需人拍板」**四栏交账。
   - **收尾四检**：跑通 `check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage`、`check-skill --path .agents/skills --repo-root . --strict-tracking --strict-quality --strict-wiring`、`check-handoff --report <复盘报告> --repo-root . --strict` 与本仓原生校验脚本。
