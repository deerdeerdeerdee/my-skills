# 博主与合集两段式筛选与快读验真（Triage）

遇到博主主页、搜索词或视频合集时，**既不能整包盲目写长文塞爆仓库，也不能只看标题就把“同题不同视角”的实战干货一刀错杀为水片**。核心原则是：**先零下载分四档，疑似同题异解的实操片走低成本转写快读验真，纯水片才直接跳过**。

## 第 0 段：未下载前筛选（账本过滤 → 四档语义分诊）

1. **工具零下载取元数据**：
   - 抖音博主：`video2agent douyin videos --url "<主页或sec_uid>" --limit 300 --json`（可按需用 `video2agent resolve` 零下载补齐时长）。
   - B 站空间链接或 UID：DSH 用 `find(creator:"<UID或空间链接>")`。CLI 用 `video2agent discover --creator "<UID或空间链接>" --limit 20 --no-covers --json`。筛选条件留到本地处理。
   - 保持同一 UP 主。把 `next_cursor` 传给 `cursor` 或 `--cursor`。按 BV 号去重后再查账本。达到目标或完整列完即停。遇验证、游标缺失或重复时停下。记录已查范围和可用游标。只列目录时到此为止。
   - B 站关键词加作者名筛选：`video2agent discover "<关键词>" --platform bilibili --uploader "<UP主>" --limit 20 --json`。
   - 单视频 / 合集 / 播放列表预审：`video2agent resolve "<链接>" --community --playlist --json`。
2. **用账本过滤已处理条目（按需捞回暂缓项）**：
   ```bash
   knowledge-guard triage-ledger --root . --action filter --ids <候选ID或链接...>
   # 横向专题研究时，把之前标 deferred 的条目重新放回候选：
   knowledge-guard triage-ledger --root . --action filter --include-deferred --ids <候选ID...>
   # 按主题或关键词检索历史暂缓视频：
   knowledge-guard triage-ledger --root . --action list --status deferred --topic quoting --query 报价
   ```
   - 同时对照 `video2agent list --json` 识别本地已缓存条目。
   - **跨仓隔离红线**：`~/.video2agent` 是整机多项目共享索引库，严禁把其他无关项目的视频记入本仓 `.agents/.video-triage-ledger.json`。
3. **四档语义分诊（严禁把“同题实操片”混入纯水片）**：
   - **档位 1 · 优先深度精学（`P0` → `ingested`）**：直击当下卡点或填补仓库空白，有具体步骤、正反案例或界面演示，直接排入深度图文 L2 批次。
   - **档位 2 · 同题异视角 / 快读验真（`Fast-Scan`）**：虽然话题本仓已有博主讲过（如报价、样品、选品、主体、单证），但**作者身份或客群视角不同**（如工厂老板 vs 业务员、大货贸易商 vs 轻资产 SOHO），或是该博主的高赞代表作 / 系统系列课。**禁止凭标题跳过**，排入免费转写快读队列核实有无新角度或新适用条件。
   - **档位 3 · 暂缓备查（`deferred`，配 `--topic` 标签）**：仅限未完结连载缺下集、连续 5 条同质重录触发动态停手或明确非本行业内容，记入账本 `deferred` 与垃圾彻底隔离，以后按需捞回；**严禁因为“当下主营阶段暂时用不上”就把硬核选品、市场调研、架构设计、财税合规或商业模式片提前挂起**：
     ```bash
     knowledge-guard triage-ledger --root . --action record --source-id <ID> --status deferred --topic "<主题>" --title "<标题>" --reason "<暂缓说明>"
     ```
   - **档位 4 · 明确纯水片跳过（`skipped`）**：**严格收窄**为纯情绪鸡汤口号、日常 vlog、引流互动（“把产品打在评论区”）、工具/卖课软广、完全无关品类或 15 秒段子，直接记录：
     ```bash
     knowledge-guard triage-ledger --root . --action record --source-id <ID> --status skipped --title "<标题>" --reason "<纯水片原因>"
     ```

## 第 1 段：快读验真通道（Fast-Scan）与深度精读分流

已入库的长片可按多个词定位原话。DSH 用 `read(video_id:"<id>", queries:["报价","打样"])`。每次最多 8 个不同词。只对 `unsearched_queries` 分批补查。CLI 用 `video2agent search "报价" --queries "打样" --video <id> --compact --json`。回读命中时间前后的原话，再判断适用条件。

本地已有免费语音识别（如 `sensevoice`）且配合免费/低成本模型（如 DSH）时，对档位 2（同题异视角 / 高赞代表作）执行轻量两步：

1. **串行转写快读（不抽帧、不先写长文）**：逐条跑 `video2agent ingest` + `transcript --compact --json`（≤6 分钟直读全文；长片先看 `digest --compact --json`），重点核查 4 个问题：
   - ① 有没有讲出**与本仓现有博主不同的成功解法、反直觉细节或具体案例**？
   - ② 有没有点出原有做法没写清的**适用前提或翻车边界**（比如哪种客户/产品该用 A 派，哪种该用 B 派）？
   - ③ 能不能直接补进 L1.5 场景策略矩阵的某一格，或者填补 L2 的独特案例？
   - ④ 还是从头到尾都是泛泛而谈 / 100% 重复既有内容且无任何新视角？
2. **按实读结论分流落账（宁缺毋滥，不制造冗余大文档）**：
   - **确认有新视角 / 新条件 / 新案例**：升格为完整精读，产出精简或完整 L2 图文笔记，横向并入 L1.5 场景策略表，账本记 `--status ingested`。
   - **确认真无新增价值**：账本记 `--status reviewed_no_delta`（写清一句核验结论，如“已快读全片，与文静同类打法无新增视角或边界”），**不强制生成 L2 源文档**（`check-anchors --strict-coverage` 仅校验 `ingested`，不逼迫 `reviewed_no_delta` 凑字数）。
   - **跨阶段闪光线索防流失铁律（阶段一 → 阶段二线索池）**：即使某条短片因“口播无实证数据/仅 1 分钟速答”被记为 `reviewed_no_delta` 不写 L2，只要片中提到**新产品、新市场缺口、新获客渠道或新商业模式信号**，必须顺手记入本轮《阶段二探索线索池》，在阶段二自动并入 5 大类外部 Swarm 验证（由低成本外部 Worker 补一手数据、异模型红队 Kill-Gate 证伪），**严禁连同短片一起一刀丢掉**。
3. **动态停手与严禁倒补锚点**：
   - 同类系列连续 **5 条**快读结果均为 `reviewed_no_delta` 时，可将其余同质项记为 `deferred` 暂停，避免陷入低收益循环。
   - 只给确实来自视频的新增/修订条目挂 `[视频ID @ mm:ss]`；仓库原有 SOP 绝不事后硬凑假时间戳。

## 第 2 段：大合集收尾核销协议（纯水片区抽检封箱）

核心批次与快读批次结束后，对剩余的纯水片候选区（仅限情绪鸡汤、闲聊段子、引流片），**严禁全量盲目下载**：

1. **按子类抽检 10%（每子类 1–2 条高赞或压线片）**，串行跑转写验明是否真无干货。
2. **有漏网孤珠就打捞**：确认真有稀缺做法的单独升格为 `ingested` 并写 L2；确认无新增的记 `reviewed_no_delta`。
3. **其余按实际属性分类落账**：正经外贸边缘片记 `deferred`（留待日后按 `--topic` 捞回），确认纯水片记 `skipped`；同步更新排期表与专题索引，再决定是否加入追新清单。
