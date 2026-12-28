---
name: video-knowledge-ingest
description: 当需要把视频、播客或一手官方资料里的实用做法沉淀进当前仓库、生成给人直接学习的图文源文档、编译成按经营阶段激活的原子知识卡片（playbooks/cards/）并防冲突覆盖（supersedes），并确保后续工作与项目技能真能用上时使用。先摸清仓库现状、执行栈与质检脚本，区分纯水片与同题多视角实操（支持低成本转写快读验真），沉淀到 L2 图文与 L1.5 原子卡片/策略矩阵，保持 L1 极简路由并用 knowledge-guard（含 check-cards）把关质量与接线。不适用于单条视频随手提问或纯本地转写检索（请直接用 video2agent-cli），也不适用于通用联网深度调研（请用 deep-research）。
---

# 视频×官方资料学习与落地流程

本技能是轻决策壳：筛选、快读验真、图文重构、跨流派综合和接线由 **Agent** 完成；防重看账本、环境体检、锚点与图片预算、Skill 防膨胀与接线检查交给 `knowledge-guard`（已全局安装时直接运行 `knowledge-guard` / `kguard`，或回退至 `uv run` [`scripts/knowledge_guard.py`](scripts/knowledge_guard.py)，随时用 `guide --json` 或 `<子命令> --help` 查参数）。

## 两阶段五步闭环（全视野吸收 → 独立深加工与双轨转化）

严禁把 80% 精力全花在拉片写 L2，最后草草塞几行字进表格就收工。把“学习”与“转化”拆成两个同等重量的阶段，不以省时间、省 token 或“当前阶段暂未走到”为由提前阉割全链路业务知识：

1. **摸清仓库现状与既有执行栈**：
   - 运行 `knowledge-guard doctor`（或 `uv run <本技能目录>/scripts/knowledge_guard.py doctor`）确认环境就绪。
   - **先看全仓再动笔**：通读当前仓库 `README.md`、`AGENTS.md`、项目自有技能（根目录 `.agents/skills/`）、自动化提示词（如 `prompts/`）及原生质检脚本。
2. **阶段一 · 全视野无损筛片与快读验真**（详见 [references/triage.md](references/triage.md)）：
   - 优先用宿主视频工具或 `video2agent --json` 取元数据。B 站空间按 UID 分页，按 BV 号去重，**严禁整包盲目 `ingest`**，也**不要因为“主题已学过”或“当下主营赛道暂时用不上”就跳过硬核全链路实战片**。
   - 先跑 `knowledge-guard triage-ledger --root . --action filter --ids ...` 对照账本去重（需横向捞回暂缓条目时加 `--include-deferred`）。
   - 分四档处置：**深度精学（`ingested`）**、**低成本转写快读验真（有新视角升格 `ingested`；真无新增记 `reviewed_no_delta` 且不凑冗余 L2，但片中任何跨阶段新产品/新市场/新模式/新工具闪光线索仍须收入《阶段二探索线索池》防随手丢弃）**、**暂缓备查（`deferred`，仅限未完结连载缺下集、连续 5 条同质重录触发动态停手或明确非本行业内容，严禁把硬核选品/架构/财税/合规/商业模式片提前挂起）**、**纯水片跳过（`skipped`，仅限鸡汤口号/软广/无关品类）**。
3. **四层编译式沉淀：L1 极简路由 + L1.5 情景原子卡片（Stage-Gated） + L2 图文 + L3 缓存**（详见 [references/source-doc.md](references/source-doc.md) & [references/text-sources.md](references/text-sources.md)）：
   - **L1（日常执行外壳）**：`AGENTS.md`、核心工作流、`SKILL.md` 主文件与原生脚本只留**硬红线、主流程骨架与 1 跳路由指针**（严控体积 ≤14 KB、单行不超 700 字，杜绝把几十条细招压成“文字墙”拖笨模型）。
   - **L1.5（情景原子知识卡片库，优先落 `playbooks/cards/<domain>/<card_id>.md`）**：
     - 凡仓库已启用原子卡片库，阶段二默认把可复用的实战打法直接编译为标准原子卡片（单卡正文 `≤ 500` 非空白字符，YAML Frontmatter 必填 `card_id / title / business_stage / workflow_stage / triggers / tracks / markets / priority / status / supersedes / evidence_sources / updated_at`），而非继续往百 KB 长 `references/` 堆砌长文。
     - **按经营阶段隔离（Stage-Gated）**：`stage_0_1`（破冰首单）与 `stage_1_10` / `stage_10_100`（高阶休眠）严格打标分舱；高阶资料照常入库不丢失，但休眠卡片不进 `playbooks/INDEX.md`、不进当前运行时 Prompt。
     - **防冲突新陈代谢（`supersedes`）**：写新卡前先查同场景旧卡（如 `playbook_router.py check-overlap`）；属优化升级的原地合并或填写 `supersedes: [old_card_id]` 并将旧卡置为 `status: superseded`，严禁同场景多张冲突活跃卡并存；写完自动重建 `≤ 2.5 KB` 的 `playbooks/INDEX.md`。尚未启用卡片库的仓库可继续沉淀到对应技能的 `references/` 策略表。
   - **L2（Git 图文源文档层）**：每条 `ingested` 精学视频落到根目录 **`视频学习/<平台-作者或专题>/<视频ID>-<短标题>.md`** + `assets/<视频ID>/`，并在 `视频学习/README.md` 同时维护**按博主入口 + 按业务主题跨博主反查表**；`>= 8` 条系列按 **4–6 条/批**拆批产出。涉及法规/税费/平台政策须核一手官方原文，标 `[TEXT 源ID § 条款 @ YYYY-MM-DD]`。
   - **L3（原片临时缓存与可选冷备）**：本机 `~/.video2agent/` 原片按 **14–30 天 / 10–15 GB** 滚动清理（显式 `video2agent gc --sources --older-than-days 30 --max-gb 15 --dry-run --json` 留 `library.db` 索引）；云盘冷备纯属可选。
4. **阶段二 · 独立深加工与分级实证转化（写完 L2 后单开专门轮次，禁止草草收尾）**（详见 [references/post-learning-swarm-matrix.md](references/post-learning-swarm-matrix.md)、[references/consumption-and-gates.md](references/consumption-and-gates.md) & [references/governance.md](references/governance.md)）：
   - **分清“红线冲突”与“同题多解”**：撞上资金上限、合规红线、公司主体或品牌定位的红线冲突，不擅自改旧规，发**五要素冲突决策卡**交人三选一（A 升级 / B 局部试跑 / C 维持原规记 `rejected_rule`）；同场景优化升级走 `supersedes` 覆盖，不同适用前提的多解打法分卡并存。
   - **执行层穿透改造**：把有实操价值的新流程与规则落成原子卡片（`playbooks/cards/`）或代码级 0-Token 规则，补 1 条离线业务 Eval 回归用例（`evals/golden_cases.jsonl`），并同步核查工作流与自动化 `prompts/`。
   - **分级实证（替代一刀切强制重型 Swarm）**：
     - **常规技巧 / 谈判 / 回复 / 摸底 / 风控片**：直接编译标准原子卡片（过 `knowledge-guard check-cards`）+ 补 1 条业务 Eval 用例并跑通 `run_business_eval.py` 即闭环，**不再强制拉起 5 路重型 Swarm 写数万字报告**；
     - **新产业带 / 新大类选品立项或明确发起多市场深研时**：对照 [references/post-learning-swarm-matrix.md](references/post-learning-swarm-matrix.md) 走外部多 Agent 调度器（`agent-scheduler once add` + `multi_agent_pipeline.py`，低成本 `dsh` 并发 Worker + `codex`/`claude` 异模型红队盲审，零消耗交互额度）；
     - 显式兼顾**第一轨（主营提效轨）**与**第二轨（全域业务探索与行动轨）**，不花钱、不外发、不碰红线的动作先干出实证成品再交老板审阅。
5. **技能演化质量、真实接线与收尾五检**（详见 [references/skill-authoring.md](references/skill-authoring.md) & [references/governance.md](references/governance.md)）：
   - **防僵尸技能 & 防膨胀**：新建或优化项目技能必须落 `.agents/skills/<name>/` 加 `.gitignore` 白名单、写清负边界、细招下沉 `playbooks/cards/` 或 `references/` 且在 `SKILL.md` 挂 1 跳路由，达到 L1/L2 级大改须调用 `skill-creator`（默认 `auto` 模式）跑 A/B 验收。
   - **零黑话与四栏交账**：严格用大白话短句写业务文档；收尾必须先对照实时项目状态、任务看板与执行栈，按**「已顺手落地 / 当下查漏补缺与探索小实验（显式涵盖主营提效轨 + 全域业务探索轨） / 已备好待触发 / 需人拍板」**四栏交账。
   - **收尾五检**：跑通 `check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage`、`check-cards`（若仓内含 `playbooks/cards/`）、`check-skill --path .agents/skills --repo-root . --strict-tracking --strict-quality --strict-wiring`、`check-handoff --report <复盘报告> --repo-root . --strict --require-deep` 与本仓原生校验（含 `run_business_eval.py`）。
