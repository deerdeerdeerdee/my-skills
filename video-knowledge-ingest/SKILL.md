---
name: video-knowledge-ingest
description: 当需要把视频、播客或一手权威文本里的经验沉淀为当前仓库的可执行知识时使用：由 Agent 先理解仓库结构再做语义筛选、视频×一手文本交叉校准、增量融合、自然演化 Skill/门禁，并用 uv run 轻量护栏脚本做格式/语义/隐私底线校验。
---

# 视频×文本知识学习与治理

本技能是**轻决策壳**：理解、筛选、归纳、组织结构与业务判断全部交给 **Agent 大模型本身**；确定性的环境诊断、门禁核验、锚点/隐私扫描与反馈守门交给随附的 PEP 723 脚本 [`scripts/knowledge_guard.py`](scripts/knowledge_guard.py)（使用 `uv run` 在隔离的 Python ≥3.12 环境运行，具体参数随时运行 `guide --json` 或 `<子命令> --help` 获取）。

## 核心原则（大脑与护栏分工）

1. **拒绝“先画靶子再射箭”**：不在新仓库预设任何固定知识目录。先读仓库已有目录，看清业务与结构后再决定把新知识融进现有文件、还是自然生长新目录/Skill。
2. **智能归 Agent，护栏归脚本**：用大模型的理解力做博主/合集语义筛选、视频×文本口径裁决与结构演化；用轻量脚本守住不可妥协的底线（法规门禁、合法锚点、隐私零泄漏、`≥14` 天/`≥2` 批回流门槛）。
3. **只收 Delta 增量**：基座大模型已稳定的常识不入库；高风险规范用一手官方原文校准并标 `[TEXT <ID> § <条款> @ YYYY-MM-DD]`。
4. **补充而非替换**：注入历史经验时保留模型自身最新世界知识，关键交付明确标注来源，禁止把单一作者心得当行业定律。

## 执行流（5 步闭环）

1. **环境检查 & 仓库感知**：
   - 运行 `uv run <本技能目录>/scripts/knowledge_guard.py doctor` 确认 `uv`、Python ≥3.12 与 `video2agent` 就绪。
   - **必做前置**：阅读目标仓库的 `README.md`、`AGENTS.md` 与当前目录树，弄清已有工作流、笔记或文档组织方式，**不要另起一套割裂目录**。
2. **零下载语义筛选**（详见 [references/triage.md](references/triage.md)）：
   - 用 `video2agent discover` / `douyin videos --json` / `resolve` 只拉标题、时长、日期、互动数据，**禁止盲目整包 `ingest`**。
   - 由 **Agent 结合当前仓库阶段与目标做语义筛选**，淘汰引流、过期或同质内容后，与用户确认候选清单再逐条串行 `ingest`。
3. **双轨取证与 4+1 准入判断**（详见 [references/text-sources.md](references/text-sources.md)）：
   - 通过 `video2agent` 读取转写/摘要/按需 OCR 截帧（保留原片错字，在总结层正名）；对法规、平台政策或实证宣称，检索/抓取一手权威原文作边界校准。
   - 用五道问题过筛每条候选：① 是否影响当前工作决策？② 基座模型裸答会错/漏吗？③ 能否写成可验证动作与失效边界？④ 属于哪个现有场景/文档？⑤ 来源性质是个人实操、工具推广还是权威法条？
4. **有机融合与能力演化**（详见 [references/skill-authoring.md](references/skill-authoring.md) & [references/governance.md](references/governance.md)）：
   - **合并优先，冲突并存**：直接融合进仓库最匹配的现有工作流/笔记，或自然生长专题目录；互斥结论并列写出适用条件（`disputed_with`）。
   - 若某类规范已积累稳定多步流程且重复用到，按需沉淀为领域 `SKILL.md` 或配置可选 `gates.json`（模板示例见 [templates/gates.json](templates/gates.json)）。
5. **交付门禁、反馈回流与底线扫描**（详见 [references/consumption-and-gates.md](references/consumption-and-gates.md)）：
   - 对配有任何 `gates.json` 的高风险交付：先运行 `knowledge_guard.py verify-gates --emit-rubric ...` 生成审稿单，交由**独立只读审校 Agent** 做 L2 语义审计后再带 `--semantic-report ... --require-semantic` 放行。
   - 真实执行反馈用 `check-feedback` 检验（强制 `n > 0`、`≥14` 天观察窗、`≥2` 批同向反例才允许改写断言）。
   - 每次增改文档或 Skill 后，运行 `check-anchors`（如对现有带索引目录可加 `--check-index`）与 `check-skill`，确保无重定向链、无断链、无本机路径或密钥泄漏。
