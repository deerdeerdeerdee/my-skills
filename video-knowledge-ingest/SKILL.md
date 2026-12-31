---
name: video-knowledge-ingest
description: 当需要把视频、播客或一手官方资料里的实用做法沉淀进当前仓库、生成给人直接学习的图文源文档、编译成按经营阶段激活的原子知识卡片（playbooks/cards/）并防冲突覆盖（supersedes），并确保后续工作与项目技能真能用上时使用。先摸清仓库现状、执行栈与质检脚本，区分纯水片与同题多视角实操（支持低成本转写快读验真），沉淀到 L2 图文与 L1.5 原子卡片/策略矩阵，保持 L1 极简路由并用 knowledge-guard（含 check-cards；当目标仓启用 Gate A9 时联动 A9 实证门禁）把关质量与接线。不适用于单条视频随手提问或纯本地转写检索（请直接用 video2agent-cli），也不适用于通用联网深度调研（请用 deep-research）。
---

# 视频×官方资料学习与落地流程

本技能是跨仓通用轻决策壳：筛选、快读验真、图文重构、跨流派综合和接线由 **Agent** 完成；防重看账本、环境体检、锚点与卡片检查、Skill 防膨胀及收尾交账由 `knowledge-guard` 负责（已全局安装时直接运行 `knowledge-guard` / `kguard`，在启用工作树本地副本的仓库可运行 `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py` 或回退至 [`scripts/knowledge_guard.py`](scripts/knowledge_guard.py)，随时用 `guide --json` 查参数）。

## 两阶段五步闭环（全视野吸收 → 独立深加工与分级/实证结案）

严禁把 80% 精力全花在拉片写 L2 后草草收工，也严禁以“当前阶段暂未走到”为由提前阉割全链路业务知识：

1. **摸清仓库现状与既有执行栈**：
   - 运行 `knowledge-guard doctor`（或工作树本地 `knowledge_guard.py doctor`）确认环境就绪。
   - **先看全仓再动笔**：通读当前仓库 `README.md`、`AGENTS.md`、项目自有技能（`.agents/skills/`）、自动化提示词（`prompts/`）与原生质检脚本，并判断目标仓是否启用了 **Gate A9**（同时存在 `scripts/governor_bridge.py` 且 `.agent-governor/governor.yaml` 声明 `A9_DEEP_EVIDENCE_GATE`）。
2. **阶段一 · 全视野无损筛片与快读验真**（详见 [references/triage.md](references/triage.md)）：
   - 优先用宿主视频工具或 `video2agent --json` 取元数据，按视频 ID / BV 号去重，**严禁整包盲目 `ingest`**。
   - 先跑 `knowledge-guard triage-ledger --root . --action filter --ids ...` 对照账本去重（捞回暂缓条目加 `--include-deferred`）。
   - 分四档处置：**深度精学（`ingested`）**、**快读验真无增量（`reviewed_no_delta`；闪光线索仍收入阶段二探索线索池）**、**暂缓备查（`deferred`）**、**纯水跳过（`skipped`）**；每次 `triage-ledger --action record` 加锁原子写入 `.agents/.video-triage-ledger.json`（启用 Gate A9 的仓库自动双写权威库 `a9_triage_entries`）。
3. **四层编译式沉淀：L1 极简路由 + L1.5 原子卡片 + L2 图文 + L3 缓存**（详见 [references/source-doc.md](references/source-doc.md) & [references/text-sources.md](references/text-sources.md)）：
   - **L1（日常外壳）**：`AGENTS.md`、`SKILL.md` 与核心脚本只留硬红线、主流程骨架与 1 跳路由指针（体积 `≤ 14 KB`、单行 `≤ 700` 字，禁堆文字墙）。
   - **L1.5（Stage-Gated 原子卡片 `playbooks/cards/<domain>/<card_id>.md`）**：凡仓库启用原子卡片库，单卡正文 `≤ 500` 非空白字，按 `stage_0_1` / `stage_1_10` / `stage_10_100` 分舱隔离；写新卡前查同场景旧卡，升级标 `supersedes` 并将旧卡置 `superseded`，改完重建 `≤ 2.5 KB` 的 `playbooks/INDEX.md`（未启用卡片库的仓库沉淀至对应技能 `references/`）。
   - **L2（Git 图文源文档）**：每条 `ingested` 落 `视频学习/<平台-作者或专题>/<视频ID>-<短标题>.md` + `assets/<视频ID>/`，并在 `视频学习/README.md` 维护博主与主题双索引；法规/税费/平台政策须核一手原文并标 `[TEXT 源ID § 条款 @ YYYY-MM-DD]`。
   - **L3（原片临时缓存）**：本机 `~/.video2agent/` 按 `14–30 天 / 10–15 GB` 滚动清理，保留 `library.db` 索引。
4. **阶段二 · 独立深加工与结案分流（按目标仓是否启用 Gate A9 自动适配）**（详见 [references/post-learning-swarm-matrix.md](references/post-learning-swarm-matrix.md)、[references/consumption-and-gates.md](references/consumption-and-gates.md) & [references/governance.md](references/governance.md)）：
   - **红线冲突与同题多解分离**：撞上资金上限、合规红线或品牌定位时发五要素决策卡交人拍板；同场景优化走 `supersedes`，多解打法分卡并存；同步更新原子卡片、执行脚本与离线业务 Eval 回归用例。
   - **路径 A · 目标仓已启用 Gate A9（存在 `scripts/governor_bridge.py` 与 `A9_DEEP_EVIDENCE_GATE`）**：
     - 构造专题实证包（`manifest.json`、`claims.json`、`evidence_excerpts.jsonl` 与独立交账文档）；纯话术/技巧 0 触发批可在 `manifest.json` 五域填 `status: "not_applicable"`（空 `deliverables` + `≥ 15` 字具体理由）并在 `claims.json` 声明 `not_applicable_claim_kinds`，通过 0-Token 反证自检。
     - 按序过闸（无 `override` 后门）：`uv run scripts/governor_bridge.py freeze-pack --manifest <path> --json` → `uv run scripts/governor_bridge.py review-pack --bundle-id <B> --json`（未染色异家族隔离复核，驳回则返工升 `rev=N+1`，全池染色走 `cleanroom-redistill`）→ `uv run scripts/governor_bridge.py close-learning-a9 --bundle-id <B> --rev <N> --json`（8 项前置条件原子提交并加锁分槽投影至 `.video-triage-ledger.json` 与 `.handoff-verified.json`）。
   - **路径 B · 普通独立仓库（未启用 Gate A9）**：
     - 直接走 `knowledge-guard` 原生分级实证与收口：常规技巧/谈判/风控片直接编译标准原子卡片（过 `check-cards`）+ 补 1 条业务 Eval 用例并跑通本仓评测即闭环；新产业带/新大类选品或多市场深研对照 [references/post-learning-swarm-matrix.md](references/post-learning-swarm-matrix.md) 走多 Agent 并发 Worker + 异模型红队盲审，兼顾主营提效轨与全域探索轨。
5. **技能演化质量、真实接线与收尾五检**（详见 [references/skill-authoring.md](references/skill-authoring.md) & [references/governance.md](references/governance.md)）：
   - **防僵尸技能 & 零黑话四栏交账**：项目技能落 `.agents/skills/<name>/` 加 `.gitignore` 白名单；四栏交账固定为**「已顺手落地 / 当下查漏补缺与探索小实验（主营提效轨 + 全域探索与行动轨） / 已备好待触发 / 需人拍板」**。
   - **收尾五检**：
     - `knowledge-guard check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage`
     - `knowledge-guard check-cards`（若仓内含 `playbooks/cards/`）
     - `knowledge-guard check-skill --path .agents/skills --repo-root . --strict-tracking --strict-quality --strict-wiring`
     - `knowledge-guard check-handoff --report <交账报告> --repo-root . --strict --require-deep` 与本仓原生校验
     - 若目标仓启用 Gate A9，额外跑 `uv run scripts/governor_bridge.py audit-a9-package --decision-id <D_ID> --offline --json` 离线核验归档包。
