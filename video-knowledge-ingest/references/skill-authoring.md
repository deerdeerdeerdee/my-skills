# 技能演化、分级验收与写作规范

新经验默认优先合入已有文件或现有项目技能；遇到独立场景、多步流程或高危红线集合时，按下面清晰标准直接建新技能，不靠猜测历史次数犹豫拖延。

## 1. 什么时候合入旧技能，什么时候直接新建

先检查当前仓库 `.agents/skills/` 里有没有同业务域技能：
- **合入现有技能**：归属同一触发场景，且塞进去后该 `SKILL.md` 仍 **≤ 160 行**（避免两个技能互相抢触发）。
- **满足以下任一条，当场直接新建 Skill**：
  1. 现有技能里没有同域落点，或硬合进去会让原 `SKILL.md` 超过 160 行、把不相关任务混在一起；
  2. 包含 **≥ 3 个有先后依赖的执行步骤**，或绑定专属脚本/CLI，或包含 **≥ 5 条实操红线/固定输出格式**（当下直接可数）；
  3. 属于日后定期/反复要跑的工作流或定时任务（如接入 `.agent-scheduler/registry.json`），首次跑通即可沉淀为 Skill；
  4. 同一块规范已被多处文档引用或多次修补，适合抽成独立技能统一维护。
- **不建 Skill**：一次性结论、单条零散技巧、或只针对单一客户/单篇文章的笔记，留在台账或普通文档即可。

## 2. 两层技能资产分级与跨电脑迁移规范

学完视频后新造或迭代的技能必须明确归属，避免换电脑丢失或污染通用仓：

| 技能类型 | 适用范围 | 存放与 Git 追踪规则 | 换新电脑迁移方式 |
|---|---|---|---|
| **项目专属技能** | 绑定本仓品牌名、域名、表结构、特定站点或业务脚本的技能 | 放在本仓根目录 **`.agents/skills/<skill-name>/`**，并**必须在 `.gitignore` 加入白名单 `!.agents/skills/<skill-name>/`**，绝对不要藏进深层子目录 | 随业务仓 **`git clone`** 自动完整迁移 |
| **跨项目通用技能** | 剥离品牌与私有路径后，在别的项目/赛道也能直接复用的方法或工具 | **上收晋升到个人通用技能仓（如 `my-skills`）** 统一维护；在业务仓中由 `.agents/skills/*` 忽略，不在业务仓重复提交代码 | 新环境执行 **`npx skills add <owner>/my-skills ... --copy -y`** 一键装回 |

- **强制防漏追查**：每次新建或大幅改造 `.agents/skills/` 下的技能后，必须运行带 `--repo-root .` 的检查，确认没有任何项目专属技能漏加 `.gitignore` 白名单：
  ```bash
  knowledge-guard check-skill --path .agents/skills --repo-root . --strict-tracking
  # 或无全局安装时回退：
  uv run <技能目录>/scripts/knowledge_guard.py check-skill --path .agents/skills --repo-root . --strict-tracking
  ```

## 3. L0 / L1 / L2 分级验收路由（按需调用独立技能 `skill-creator`）

不要把通用压测逻辑抄进业务技能，而是按改动级别按需加载独立通用技能 `skill-creator`：

| 级别 | 适用改动 | 验收动作 | 是否需要人工介入 |
|---|---|---|---|
| **L0（微调补丁）** | 增删 factual 细节或措辞微调（`<= 15` 行），不改触发域与主流程 | **不唤醒 `skill-creator`**，只跑 `knowledge-guard check-skill` + 本仓原生检查 | 无需人工 |
| **L1（新建或大改）** | 新建项目技能、重构工具路由/主流程、或修复 Agent 屡次漏执行的规则 | 加载独立技能 `skill-creator`（默认 **`auto` 模式**，2–3 用例 × 1 轮 A/B + 独立只读 Grader） | 达标（`new >= old` 且 `>= 90%`、核心红线 100%、0 回归）自动放行；自修 `2` 轮仍败或回归时才出静态 `review.html` 升级人工 |
| **L2（通用发版）** | 晋升 `my-skills` 跨仓发版，或修改 `skill-creator` / `video-knowledge-ingest` / `knowledge-kit-bootstrap` 自身 | 加载 `skill-creator` 跑完整压测（3–4 用例 × 2–3 轮方差 + 跨端路由触发率评测 + 精简冗余指令） | 生成静态 `review.html` 与基准报告交人拍板发版 |

- **优雅降级**：若当前环境暂未安装 `skill-creator`，先按本文件第 4 节完成编写并跑过 `knowledge-guard check-skill`，并在总结里提示补装 `npx --yes skills add deerdeerdeerdee/my-skills --skill skill-creator -g -a antigravity claude-code --copy -y`。
- **防污染目录**：所有评测临时产物统一放 `.agents/.skill-evals/`（自动忽略），`AUTO_PASS` 后自动清理重文件并留 1 行 `history.jsonl` 摘要。

## 4. “薄外壳 + 自解释工具 + 兼容大小模型”写作规范

- **写给大模型也写给偏小的快模型看**：指令直接写明**何时触发、按几步做、严禁做什么、做完跑什么检查**，少写抽象概念与内部黑话；单份 `SKILL.md` 控制在 160 行以内（硬上限 300 行），细枝末节放在 `references/` 按需读取。
- **意图 + 负边界 `description`**：`description` 占 `20–1024` 字符（严禁原始 XML/HTML 尖括号 `<tag>`，常规操作符 `>=` / `<=` / `->` 允许），写清“做什么 + 即使没提技能名何时触发 + 哪些邻近场景不要用”。
- **讲清“为什么”与收编重复脚本**：用具体后果代替全大写 `MUST/NEVER`，多模型泛化更稳；若跑多轮都在手写同类辅助脚本，就收编进 `scripts/` 并配 `--help` / `--json`。
- **高危门禁接缝规范**：若技能内调用 `verify-gates`，命令示例必须包含 `--emit-rubric`、`--semantic-report` 与 `--require-semantic`，并明确若当前处于子代理受限无法派审，须回传 `L2_PENDING_ROOT_REVIEW` 给主会话派发只读审校（`verdicts.json` 须带 `"reviewer": "readonly-subagent"`）。
- **元数据与链接规范**：目录名和 frontmatter `name` 严格一致且为全小写 ASCII 短横线（≤64 字符）；所有相对链接必须真实存在；可配 `agents/openai.yaml`。

## 5. 新建或修改技能后必查

```bash
knowledge-guard check-skill --path <技能目录>
# 或回退：uv run <技能目录>/scripts/knowledge_guard.py check-skill --path <技能目录>
```

必须达到 `ERROR = 0`（无命名冲突、超长描述、原始尖括号 `<tag>`、断链、超长膨胀、本机路径或密钥泄漏）。

