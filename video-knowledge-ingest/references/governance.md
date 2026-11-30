# 持续治理、退役删除与上下文防膨胀

知识工程跑久了最怕三件事：**找不着、删不掉、越积越重把 Agent 搞笨**。靠以下四项机制保持全库轻量与高信噪比。

## 1. 仓库感知写作与“1 跳可达”检查

- **文风跟随目标仓**：禁把 `4+1`、`Delta`、`A/B/C 类`、`原位更新` 这类内部方法论黑话写进业务仓库。一律用短句、大白话写清具体动作，句末挂简洁出处锚点。
- **1 跳可达**：每次把新知识写入某篇子文档或技能后，从仓库根目录 `AGENTS.md`（或主 `README.md` 任务路由表 / 现有项目技能）出发检查一次：**顺着主入口 1 跳内能不能点到它？** 否则就在对应入口补一行直链。

## 2. 四层退役与删除机制（新陈代谢，防止废话堆积）

| 层级 | 清理 / 退役触发条件 | 操作方式 |
|---|---|---|
| **1. 本机视频缓存（`~/.video2agent`）** | 磁盘占用偏高或已提取完文字、暂不需保留原视频 | 先看统计 `video2agent stats --json`，日常清媒体保留文字索引用 `video2agent gc --sources --older-than-days 30 --max-gb 10 --json`；连索引一起彻底删除用 `video2agent gc --purge ...` |
| **2. 已筛账本（`.agents/.video-triage-ledger.json`）** | 早期跳过的日常水片记录超过 1 年无用 | `uv run <技能目录>/scripts/knowledge_guard.py triage-ledger --root . --action prune --older-than-days 365` |
| **3. 业务文档、来源记录与过期锚点** | 旧规律被后续实战推翻或已被新版取代 | **废止即删**：直接从现行工作流与索引里删除或覆盖失效内容（Git 历史天然保留旧版，不要在现行正文里同时保留一堆废话误导大模型）；整块过时探索可整体移入仓库历史归档目录并摘掉主路由。定期用 `check-anchors --stale-days 180` 扫出超半年未复核的文本锚点决定刷新还是删除 |
| **4. 失效项目技能** | 某项目级 Skill 长期不用或流程已并入主技能 | 从根目录 `.agents/skills/` 与 `.gitignore` 白名单中移除 |

## 3. 执行回流护栏（`check-feedback`）

真实业务反馈必须通过回流守门防止小样本误杀好规则：
- 分母 `sample-size > 0` 且观察窗 `window-days >= 14`（否则拒收退出 1）；
- 单批不佳只作警示不立刻推翻；同方向反例累计 **`>= 2` 批**才允许提出修订或发决策卡重选；
- **随仓落点（不硬造固定文件名）**：`--log-file` 优先追加到目标仓库原有的阶段复盘文档中（如 `项目管理/阶段复盘与下一步计划.md`）；仅当该仓尚无复盘落点时，才在对应主题目录按需新建反馈记录并在该目录 `README.md` 补上 1 跳链接。

```bash
uv run <技能目录>/scripts/knowledge_guard.py check-feedback \
  --assertion "<规则>" --market <市场> --stage <环节> \
  --batch <批次> --groups "<对比组>" --sample-size 20 --window-days 14 \
  --result "<指标结果>" --verdict weak_counter --log-file <回流记录.md>
```

## 4. 跨 Agent 记忆桥接与上下文预算守则

- **DSH 记忆按需抽取**：严禁读取 `.dsh-project-memory/shards/`、`.jsonl` 或 `vectors.json`。需跨端同步时只运行 `uv run <技能目录>/scripts/knowledge_guard.py inspect-dsh-memory --root .`，把筛选出的 `candidate_for_promotion` 写入仓库明文文档 / `.agents/skills/` / `AGENTS.md`。
- **学、做分离**：批量读长视频转写非常吃上下文，提炼落盘完**必须新开会话或执行 `/compact`**，再在新上下文里做代码开发或外贸发信。
