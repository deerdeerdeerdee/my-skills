---
name: video-knowledge-ingest
description: 当需要把视频、播客或一手官方资料里的实用做法沉淀进当前仓库、生成给人直接学习的图文源文档、编译成按经营阶段激活的原子知识卡片（playbooks/cards/）并防冲突覆盖（supersedes），并确保后续工作与项目技能真能用上时使用。先摸清仓库现状、执行栈与质检脚本，区分纯水片与同题多视角实操（支持低成本转写快读验真），沉淀到 L2 图文与 L1.5 原子卡片/策略矩阵，保持 L1 极简路由并用工作树本地 knowledge_guard.py 与 A9 实证门禁把关质量与接线。不适用于单条视频随手提问或纯本地转写检索（请直接用 video2agent-cli），也不适用于通用联网深度调研（请用 deep-research）。
---

# 视频×官方资料学习与落地流程（v3.4.6 A9 实证门禁版）

本技能是轻决策壳：筛选、快读验真、图文重构、跨流派综合和接线由 **Agent** 完成；防重看账本、环境体检、锚点与卡片检查、A9 实证结案与收尾钩子一律调用**工作树本地脚本** `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py`（见 [`scripts/knowledge_guard.py`](scripts/knowledge_guard.py)）与 `uv run scripts/governor_bridge.py`，零依赖全局旧二进制。

## 两阶段五步闭环（全视野吸收 → 独立深加工与 A9 实证结案）

严禁把精力全花在拉片写 L2 后草草收工，也严禁用单张原子卡或对话文本绕过阶段二结案门禁：

1. **摸清仓库现状与既有执行栈**：
   - 运行 `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py doctor` 确认环境就绪。
   - 通读当前仓库 `README.md`、`AGENTS.md`、项目自有技能（`.agents/skills/`）、自动化提示词（`prompts/`）与原生质检脚本。
2. **阶段一 · 全视野无损筛片与快读验真**（详见 [references/triage.md](references/triage.md)）：
   - 优先用宿主视频工具或 `video2agent --json` 取元数据，严禁盲目整包 `ingest`。
   - 先跑 `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py triage-ledger --root . --action filter --ids ...` 去重（捞回暂缓条目加 `--include-deferred`）。
   - 分四档处置：**深度精学（`ingested`）**、**快读验真无增量（`reviewed_no_delta`）**、**暂缓备查（`deferred`）**、**纯水跳过（`skipped`）**；每次 `triage-ledger --action record` 自动双写权威库 `a9_triage_entries` 并加锁原子更新 `.agents/.video-triage-ledger.json`。
3. **四层编译式沉淀：L1 路由 + L1.5 原子卡片 + L2 图文 + L3 缓存**（详见 [references/source-doc.md](references/source-doc.md) & [references/text-sources.md](references/text-sources.md)）：
   - **L1（日常外壳）**：`AGENTS.md`、`SKILL.md` 与核心脚本只留硬红线、主骨架与 1 跳路由指针（禁堆文字墙）。
   - **L1.5（Stage-Gated 原子卡片 `playbooks/cards/<domain>/<card_id>.md`）**：单卡正文 `≤ 500` 非空白字，按 `stage_0_1` / `stage_1_10` / `stage_10_100` 物理分舱；写新卡前查同场景旧卡，升级须标 `supersedes` 并将旧卡置 `superseded`，改完重建 `≤ 2.5 KB` 的 `playbooks/INDEX.md`。
   - **L2（Git 图文源文档）**：每条 `ingested` 落 `视频学习/<平台-作者或专题>/<视频ID>-<短标题>.md` + `assets/<视频ID>/`，并在 `视频学习/README.md` 维护博主与主题双索引；涉及法规/税费/平台政策须核一手原文并标 `[TEXT 源ID § 条款 @ YYYY-MM-DD]`。
   - **L3（原片临时缓存）**：本机 `~/.video2agent/` 按 `14–30 天 / 10–15 GB` 滚动清理，保留索引。
4. **阶段二 · 独立深加工与 Gate A9 实证结案**（详见 [references/post-learning-swarm-matrix.md](references/post-learning-swarm-matrix.md)、[references/consumption-and-gates.md](references/consumption-and-gates.md) & [references/governance.md](references/governance.md)）：
   - **红线冲突与同题多解分离**：撞上资金上限、合规红线或品牌定位时发五要素决策卡交人拍板；优化升级走 `supersedes`，多解打法分卡并存。
   - **构造专题实证包（`manifest.json`、`claims.json`、`evidence_excerpts.jsonl` 与独立交账文档）**：
     - 命中业务触发域时走隔离分片产出实证成品与采纳登记；
     - 确属纯话术/技巧 0 触发批时，在 `manifest.json` 五域填 `status: "not_applicable"`（空 `deliverables` + `≥15` 字具体理由）并在 `claims.json` 声明 `not_applicable_claim_kinds`，通过 0-Token 反证自检。
   - **按序过闸（无 `override` 后门）**：
     - `uv run scripts/governor_bridge.py freeze-pack --manifest <path> --json`（固化 `rev=N` 与 `package_index.json`）；
     - `uv run scripts/governor_bridge.py review-pack --bundle-id <B> --json`（未染色异家族隔离只读复核，驳回则原家族返工升 `rev=N+1`，全池染色走 `cleanroom-redistill`）；
     - `uv run scripts/governor_bridge.py close-learning-a9 --bundle-id <B> --rev <N> --json`（通过 8 项事务前置条件、签发绑定 `a9:{B}:{decision_id}` 的 3 张回执，并加锁分槽投影至 `.video-triage-ledger.json` 与 `.handoff-verified.json`）。
5. **技能演化质量、真实接线与收尾五检**（详见 [references/skill-authoring.md](references/skill-authoring.md) & [references/governance.md](references/governance.md)）：
   - **防僵尸技能 & 零黑话四栏交账**：项目技能入 `.agents/skills/<name>/` 加 `.gitignore` 白名单；四栏交账固定为**「已顺手落地 / 当下查漏补缺与探索小实验（主营提效轨 + 全域探索与行动轨） / 已备好待触发 / 需人拍板」**。
   - **收尾五检（全部用工作树本地脚本）**：
     - `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage`
     - `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py check-cards`
     - `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py check-skill --path .agents/skills --repo-root . --strict-tracking --strict-quality --strict-wiring`
     - `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py check-handoff --report <交账报告> --repo-root . --strict --require-deep`
     - `uv run scripts/governor_bridge.py audit-a9-package --decision-id <D_ID> --offline --json` 与仓内原生校验。
