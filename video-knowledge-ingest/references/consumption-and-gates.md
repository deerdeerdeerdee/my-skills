# 三层分流与双层硬门禁（Consumption & Gates）

只把经验写成普通笔记给 Agent 读，高危约束容易被忽略；而只靠正则表达式检查，又会放过“**写了正确关键词、却把条款用反**”的假阳性错误。因此应将**Agent 智能审校**与**轻量确定性门禁**配合使用。

## 1. 按风险性质分层

| 层级 | 载体与执行方式 | 适用内容 | 约束强度 |
|---|---|---|---|
| **L1 确定性门禁** | 显式 `gates.json` + `knowledge_guard.py verify-gates` | 必填溯源标注、禁用群发套话、触发特定市场时的必提合规项 | **秒级机器拦截** |
| **L2 语义审校** | `gates.json`（`semantic_checks`）+ `--emit-rubric` + 独立只读审校 Agent | 核查法条适用对象是否张冠李戴、个人阈值是否被误当行业规律 | **独立语义裁决** |
| **L2 流程技能** | 领域 `SKILL.md`（薄决策壳） | 当某项工作流跨会话稳定复用时，约定先后步骤与自检出口 | **按需触发执行** |
| **L3 沉淀文档** | 当前仓库自然生长的笔记、工作流、对比表 | 一线技巧、反例与边界说明、证据时间戳锚点 | **随任务上下文按需加载** |

## 2. 双层硬门禁运行流（`uv run ... knowledge_guard.py verify-gates`）

```bash
# 1) 跑 L1 正则检查并生成审稿单（无需固定目录，直接指定任意 gates.json 与草稿）
uv run <技能目录>/scripts/knowledge_guard.py verify-gates \
  --gates <路径>/gates.json \
  --input <草稿路径> \
  --emit-rubric tmp/review-rubric.md

# 2) 由独立只读审校 Agent（或人工）对照 tmp/review-rubric.md 输出 JSON 裁决：
#    {"verdicts": [{"id": "S-...", "status": "pass|fail", "evidence": "...", "reason": "..."}]}

# 3) 合入 L2 裁决强制验收（全部 hard 项 pass 才退出 0）
uv run <技能目录>/scripts/knowledge_guard.py verify-gates \
  --gates <路径>/gates.json \
  --input <草稿路径> \
  --semantic-report tmp/verdicts.json \
  --require-semantic
```

`templates/gates.json` 提供了一份可选 schema 示例；只有存在高合规风险或结构易漏场景的工作流才需要配置 `gates.json`，不要为普通笔记硬造空壳门禁。

## 3. “补充而非替换”纪律

- 加载任何沉淀经验时，始终声明：**沉淀内容只作增量补充，不替换模型本身对当地法规、技术标准、认证与行业常识的判断**。
- 在面向用户或业务的最终输出中，显式区分源自沉淀资产的依据（如具体锚点/条目编号）与通用知识补全。
