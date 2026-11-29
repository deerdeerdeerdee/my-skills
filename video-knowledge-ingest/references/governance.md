# 持续治理与防膨胀原则（Governance）

仓库随学习深入而增长时，既需要 **Agent 主导文档聚合、重构与删旧**，也需要轻量脚本在关键底线上把关。

## 1. 仓库感知与文档治理（Agent 智能主导）

- **融入优先于新建**：先看仓库现有导航（`README.md`、`AGENTS.md`）与主题目录。已有对应文件时直接补充并标注锚点；确实出现全新且持续增长的主题时，再由 Agent 自然演进出新目录与索引。
- **合并与冲突并存**：同类规则合并表达，写清各自生效条件；遇到互相对立的新结论或实证数据，严禁静默覆盖旧内容，应并排保留并注明 `disputed_with` 与来源/年份。
- **状态识别**：对平台界面变动、费用阈值等强时效内容标明 `stale` 警示或待复验日期；长期不再命中且无保留价值的内容归档或退场，保持导航清爽。

## 2. 轻量底线扫描（`check-anchors`）

在任何仓库目录随时运行，**不强求必须有 `索引.md` 或特定目录名**：

```bash
# 任意知识目录或单文件：检查重定向链、规范 [TEXT ...] 日期格式、本机路径/密钥泄漏
uv run <技能目录>/scripts/knowledge_guard.py check-anchors --path <目标目录或文件>

# 可选：若某些成熟专题维护了结构化 索引.md，可显式加 --check-index 核对双向覆盖与 100 行体量上限
uv run <技能目录>/scripts/knowledge_guard.py check-anchors --path <专题目录> --check-index <专题目录>/索引.md
```

## 3. 执行回流护栏（`check-feedback`）

真实业务效果回流必须经由 `check-feedback` 挡住“小样本急躁改库”：

- **强制门槛**：必须提供明确分母 `sample-size > 0` 与足够长的观察窗（`window-days >= 14`），未达标直接拒收（退出码 `1`）。
- **单批不证伪**：单批负反馈（`weak_counter`）只记录观察与降级警示，**禁止立刻改写原规则正文**；若存在未控制混杂变量，应记为 `inconclusive`。
- **连续两批触发修订**：传入 `--log-file <回流记录.md>` 时，脚本自动统计同一条规则的历史反例批数，只有同方向 `weak_counter` 累计 **`>= 2` 批** 才返回 `revision_eligible: true`，提示 Agent 拆分条件边界或重构条目。

```bash
uv run <技能目录>/scripts/knowledge_guard.py check-feedback \
  --assertion <条目或规则名> --market <市场> --stage <环节> \
  --batch <批次> --groups "<对照组>" --sample-size 20 --window-days 14 \
  --result "<指标结果>" --verdict weak_counter --log-file <回流记录.md>
```

## 4. 上下文预算与防注意力退化守则

- **学习会话与重执行会话隔离**：批量拉取长视频字幕/OCR 极易吃满上下文，提炼落盘完成后**新开会话或运行 `/compact`**，不要带着几万字原始转写直接去写业务代码或发客户开发信。
- **路由优先、按需深读**：执行任务时先读精简 `索引.md`（≤100 行）或 `README.md`，只按命中场景加载对应章节，禁止一次把整套研究目录全读进上下文。
- **薄壳与控制数量**：`SKILL.md` 保持精简，具体 CLI 参数靠 `--help` 按需取用；合并优先于乱建新 Skill，避免常驻 `description` 清单膨胀稀释模型注意力。
