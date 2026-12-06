---
name: video-knowledge-ingest
description: 当需要把视频、播客或一手官方资料里的实用做法沉淀进当前仓库、生成给人直接学习的图文源文档并确保后续工作真能用上时使用：先摸清仓库现有目录、技能和质检脚本，过滤无效视频并防重看，产出图文源文档后用大白话增量写进正文与执行栈，冲突时发五要素决策卡请人拍板，并用 uv run 护栏脚本把关底线。
---

# 视频×官方资料学习与落地流程

本技能是轻决策壳：筛选、查证、图文重构、融合和写作由 **Agent** 完成；防重看账本、环境体检、合规底线、锚点图片与过期检查交给 `knowledge-guard`（已全局安装时直接运行 `knowledge-guard` / `kguard`，或回退至 `uv run` [`scripts/knowledge_guard.py`](scripts/knowledge_guard.py)，随时用 `guide --json` 或 `<子命令> --help` 查参数）。

## 五步闭环

1. **摸清仓库现状与既有执行栈**：
   - 运行 `uv run <本技能目录>/scripts/knowledge_guard.py doctor` 确认运行环境正常。
   - **先看全仓再动笔**：通读当前仓库 `README.md`、`AGENTS.md`、项目自有技能（根目录 `.agents/skills/`）及原生质检/配置脚本（如 `outreach_qa.py`、`check-docs.mjs`）。
2. **零下载筛清单 + 账本防重看**（详见 [references/triage.md](references/triage.md)）：
   - 用 `video2agent --json` 只拉标题、时长、日期，**严禁整包盲目 `ingest`**。
   - 先跑 `knowledge_guard.py triage-ledger --action filter --ids ...` 过滤已看过或已被人否决的条目；日常水片/卖课广告直接记 `skipped`，确认名单后再逐条串行 `ingest`。
3. **三层沉淀（L2 图文源文档 + L1 真增量执行 + L3 冷备）**（详见 [references/source-doc.md](references/source-doc.md) & [references/text-sources.md](references/text-sources.md)）：
   - **L2（Git 图文源文档层）**：每条通过筛选并精学的视频，默认放在仓库根目录 **`视频学习/<平台-作者或专题>/<视频ID>-<短标题>.md`** + `assets/<视频ID>/`（汇总至 `视频学习/README.md`），由 Agent 深度消化、精选核验截图（去隐私、控体积）并含正名表；供人类直接复习与 Agent 跨端按需回查细节，**默认不进入日常上下文**；遇 `>= 8` 条视频批量系列时按 **4–6 条/批**派并行子代理分篇产出再统一汇总索引。
   - **L1（日常执行层只留真增量）**：基座大模型本来就会的常识**一律不写进执行规则**；涉及法规、平台封号政策、税费或统计数据须查一手官方原文，标注 `[TEXT 源ID § 条款 @ YYYY-MM-DD]`。
   - **L3（原视频临时缓存与可选云盘冷备）**：首次 0→1 拆解才调 `video2agent`；本机 `~/.video2agent/` 原片与中间帧只作短期缓存（推荐保留 14–30 天 / 上限 10–15 GB，优先用显式参数 `video2agent gc --sources --older-than-days 30 --max-gb 15 --dry-run --json` 确认后清重资产、保留 `library.db` 文字索引（`--auto` 可能按内置 7 天默认策略提前删片））；Google Drive / OneDrive 等云盘冷备**纯属可选**，未连接时直接跳过，仓库 L1/L2 同步至 Git / GitHub 即自洽完整。
4. **撞上现行规矩时：发“五要素决策卡”交人拍板**（详见 [references/consumption-and-gates.md](references/consumption-and-gates.md)）：
   - 当视频里的新做法撞上本仓 `AGENTS.md` 铁律、工作流或已有项目技能时，**既不擅自篡改现行规矩，也不盲目丢弃有效纠偏证据**。
   - 必须提供完整决策卡：① 现行规矩原话与位置；② 新做法与依据强弱（视频时间戳/官方原文/本仓实际反馈数据）；③ 分歧点与改/不改各自风险；④ 你的推荐倾向；⑤ 三选一方案（**A 全链路替换 / B 局部试跑 / C 维持现行并写入 `triage-ledger --status rejected_rule`**）。交互会话用提问工具请人抉择；后台运行写进复盘待办置顶提醒。
5. **穿透执行栈、技能归属分流、1 跳可达与收尾双检**（详见 [references/governance.md](references/governance.md) & [references/skill-authoring.md](references/skill-authoring.md)）：
   - **穿透执行层与技能归属**：同步检查并增量更新同域项目技能、自动化提示词（`prompts/`）与原生质检脚本；新造或大改的**项目专属技能**放在 `.agents/skills/<name>/` 并加入 `.gitignore` 白名单随仓迁移，已剥离私域逻辑可跨仓复用的技能则上收至通用技能仓（`my-skills`）；新建或大改技能按 [references/skill-authoring.md](references/skill-authoring.md) 分级按需调用 `skill-creator`（默认 `auto` 模式）跑 A/B 验收。
   - **零黑话与 1 跳可达**：严格跟随目标仓原本大白话与短句习惯，**严禁把“Delta/闸门/A类B类/原位更新”等内部术语写进业务文档**；确保从根 `AGENTS.md` 或 `视频学习/README.md` 最多 1 跳可达，失效旧规直接删改。
   - **学后业务转化（四栏交账 + 防空转）**：落盘收尾时必须先读仓库实时项目状态、任务看板与在途队列，按**「已顺手落地 / 当下查漏补缺与探索小实验 / 已备好待触发 / 需人拍板」**四栏交账，严禁只把“写完文档与索引”当成收尾；若确实无现阶段动作，须在第二栏用 `本轮无现阶段动作原因：` / `NO_ACTIVE_GAP_REASON:` 结合现状说明。
   - **收尾多检**：运行 `knowledge_guard.py check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage`、`check-skill --path .agents/skills --repo-root . --strict-tracking`、`check-handoff --report <复盘报告> --repo-root . --strict` 与**本仓既有的原生校验脚本**；长视频学完建议 `/compact` 或换新会话再做重执行。
