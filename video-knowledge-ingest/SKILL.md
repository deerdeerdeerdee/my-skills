---
name: video-knowledge-ingest
description: 当需要把视频、播客或一手官方资料里的实用做法沉淀进当前仓库并确保后续工作真能用上时使用：先摸清仓库现有目录、技能和质检脚本，过滤无效视频并防重看，用大白话增量写进正文与执行栈，冲突时发五要素决策卡请人拍板，并用 uv run 护栏脚本把关底线。
---

# 视频×官方资料学习与落地流程

本技能是轻决策壳：筛选、查证、融合和写作由 **Agent** 完成；防重看账本、环境体检、合规底线、锚点与过期检查交给 [`scripts/knowledge_guard.py`](scripts/knowledge_guard.py)（使用 `uv run`，随时用 `guide --json` 或 `<子命令> --help` 查参数）。

## 五步闭环

1. **摸清仓库现状与既有执行栈**：
   - 运行 `uv run <本技能目录>/scripts/knowledge_guard.py doctor` 确认运行环境正常。
   - **先看全仓再动笔**：通读当前仓库 `README.md`、`AGENTS.md`、项目自有技能（根目录 `.agents/skills/`）及原生质检/配置脚本（如 `outreach_qa.py`、`check-docs.mjs`）。
2. **零下载筛清单 + 账本防重看**（详见 [references/triage.md](references/triage.md)）：
   - 用 `video2agent --json` 只拉标题、时长、日期，**严禁整包盲目 `ingest`**。
   - 先跑 `knowledge_guard.py triage-ledger --action filter --ids ...` 过滤已看过或已被人否决的条目；日常水片/卖课广告直接记 `skipped`，确认名单后再逐条串行 `ingest`。
3. **只留真增量 + 官方原文核实**（详见 [references/text-sources.md](references/text-sources.md)）：
   - 基座大模型本来就会的常识**一律不写**。
   - 涉及法规、平台披露/封号政策、税费或行业统计数据，必须查一手官方原文核实，标注 `[TEXT 源ID § 条款 @ YYYY-MM-DD]`。
4. **撞上现行规矩时：发“五要素决策卡”交人拍板**（详见 [references/consumption-and-gates.md](references/consumption-and-gates.md)）：
   - 当视频里的新做法撞上本仓 `AGENTS.md` 铁律、工作流或已有项目技能时，**既不擅自篡改现行规矩，也不盲目丢弃有效纠偏证据**。
   - 必须提供完整决策卡：① 现行规矩原话与位置；② 新做法与依据强弱（视频时间戳/官方原文/本仓实际反馈数据）；③ 分歧点与改/不改各自风险；④ 你的推荐倾向；⑤ 三选一方案（**A 全链路替换 / B 局部试跑 / C 维持现行并写入 `triage-ledger --status rejected_rule`**）。交互会话用提问工具请人抉择；后台运行写进复盘待办置顶提醒。
5. **穿透执行栈、大白话落盘、1 跳可达与退役收尾**（详见 [references/governance.md](references/governance.md) & [references/skill-authoring.md](references/skill-authoring.md)）：
   - **穿透执行层**：除改手册文档外，若仓库已有同域项目技能或原生质检脚本，必须**同步增量更新**（若已有原生质检器就合入其中，不另造重复 `gates.json`）。
   - **零黑话大白话文风**：严格跟随目标仓原本语言与短句习惯写作，**严禁把“Delta/闸门/A类B类/原位更新”等内部术语写进业务文档**。
   - **1 跳可达与旧规退役**：保证从根 `AGENTS.md` 路由表或项目技能最多 1 跳可读到新增内容；被淘汰的旧规则直接从正文删掉（靠 Git 留史）。
   - **DSH 记忆同步与双检收尾**：需要同步 DSH 记忆时只跑 `inspect-dsh-memory`（严禁读 `shards/`）；修改后同时跑通 `knowledge_guard.py`（`check-anchors` / `check-skill`）和**本仓既有的原生校验脚本**；长视频学完建议 `/compact` 或换新会话再做重执行。
