# 技能与门禁的自然演化规范

当某套方法反复生效时，才适合沉淀为独立技能（Skill）或校验规则；**平时优先合进已有文件或现有项目技能，严禁动不动建新技能**。

## 1. 什么时候才新建项目技能

只有满足以下条件之一再新建，否则一律合入仓库原有文档或既有同类技能：
1. 同类工作流在不同对话里**反复复用 ≥2 次**且固定有多步交接规范；
2. 已有超过 5 条实操细节或高危红线，单写进大文档容易在执行时被漏看。

## 2. 两层技能资产分级与跨电脑迁移规范

学完视频后新造或迭代的技能必须明确归属，避免换电脑丢失或污染通用仓：

| 技能类型 | 适用范围 | 存放与 Git 追踪规则 | 换新电脑迁移方式 |
|---|---|---|---|
| **项目专属技能** | 绑定本仓品牌名、域名、表结构、特定站点或业务脚本的技能 | 放在本仓根目录 **`.agents/skills/<skill-name>/`**，并**必须在 `.gitignore` 加入白名单 `!.agents/skills/<skill-name>/`**，绝对不要藏进深层子目录 | 随业务仓 **`git clone`** 自动完整迁移 |
| **跨项目通用技能** | 剥离品牌与私有路径后，在别的项目/赛道也能直接复用的方法或工具 | **上收晋升到个人通用技能仓（如 `my-skills`）** 统一维护；在业务仓中由 `.agents/skills/*` 忽略，不在业务仓重复提交代码 | 新环境执行 **`npx skills add <owner>/my-skills ... --copy -y`** 一键装回 |

- **强制防漏追查**：每次新建或大幅改造 `.agents/skills/` 下的技能后，必须运行下方带 `--repo-root .` 的检查，确认没有任何项目专属技能漏加 `.gitignore` 白名单：
  ```bash
  uv run <技能目录>/scripts/knowledge_guard.py check-skill --path .agents/skills --repo-root . --strict-tracking
  ```

## 3. “薄外壳 + 自解释工具 + 兼容大小模型”写作规范

- **写给大模型也写给偏小的快模型看**：指令直接写明**何时触发、按几步做、严禁做什么、做完跑什么检查**，少写抽象概念与内部黑话；单份 `SKILL.md` 控制在 160 行以内（硬上限 300 行），细枝末节放在 `references/` 按需读取。
- **工具参数交给 CLI `--help`**：若配有脚本，只告诉 Agent 什么时候调哪个子命令，参数与修复提示交给 `--help` / `--json` 动态查看。
- **高危门禁接缝规范**：若技能内调用 `verify-gates`，命令示例必须包含 `--emit-rubric`、`--semantic-report` 与 `--require-semantic`，并明确若当前处于子代理受限无法派审，须回传 `L2_PENDING_ROOT_REVIEW` 给主会话派发只读审校（`verdicts.json` 须带 `"reviewer": "readonly-subagent"`）。
- **元数据与链接规范**：目录名和 frontmatter `name` 严格一致且为全小写 ASCII 短横线（≤64 字符），`description` ≥20 字符写清触发场景；所有相对链接必须真实存在；可配 `agents/openai.yaml`。

## 4. 新建或修改技能后必查

```bash
uv run <技能目录>/scripts/knowledge_guard.py check-skill --path <技能目录>
```

必须达到 `ERROR = 0`（无命名冲突、无断链、无过长膨胀、无本机路径或密钥泄漏）。
