# 博主与合集两段式筛选（Triage）

遇到博主主页、搜索词或视频合集时，**禁止整包盲目 `ingest`**，防止日常 vlog 与卖课广告塞满上下文、且防止下次重复审同一批水片。

## 第 0 段：未下载前筛选（账本过滤 → 元数据语义判定）

1. **工具零下载取元数据**：
   - 抖音博主：`video2agent douyin videos --url "<主页或sec_uid>" --limit 10 --json`（建议 5–10 条分批）。
   - B 站关键词 / UP 主：`video2agent discover "<关键词>" --platform bilibili --uploader "<UP主>" --limit 20 --json`。
   - 单视频 / 合集 / 播放列表预审：`video2agent resolve "<链接>" --community --playlist --json`（零下载看 B 站分 P/合集、YouTube 章节/播放列表及可选热评与弹幕高能）。
2. **用账本自动滤掉已处理/已驳回视频**：
   ```bash
   uv run <技能目录>/scripts/knowledge_guard.py triage-ledger --root . --action filter --ids <候选ID或链接...>
   ```
   - 同时对照 `video2agent list --json` 跳过已本地索引的条目。
   - **跨仓隔离红线**：`~/.video2agent` 是整机多项目共享的视频索引库，`video2agent list` 出现其他项目看过的视频完全正常。**严禁**把与当前仓库无关的其他项目视频记入本仓 `.agents/.video-triage-ledger.json`（若本仓用 `!.agents/.video-triage-ledger.json` 随 Git 跨机同步，账本更须只记本仓相关候选）。
3. **Agent 结合当前仓库阶段语义分三档**：
   - **值得深学（优先串行 `ingest`）**：直击本仓库当下卡点，有具体操作步骤、正反实战复盘或真实界面演示。
   - **暂存备选**：话题边缘、或同类打法已学过。
   - **明确跳过（写入账本不再重问）**：日常吐槽、情绪鸡汤、纯卖课引流、过期旧教程，立即记录：
     ```bash
     uv run <技能目录>/scripts/knowledge_guard.py triage-ledger --root . --action record --source-id <ID> --status skipped --title "<标题>" --reason "<原因>"
     ```

## 第 1 段：单视频细看与五道准入判断

1. **按片长精准读证**：≤6 分钟直接 `transcript --compact --json`；长片先看 `digest --compact --json` 跳过废话，只精读高信息时段；遇到屏幕表格/聊天图补调 `evidence --at` 或 `ocr-window`。
2. **用五道白话问题把关**：
   - ① 它真能改变我们当下工作的具体做法吗？
   - ② 大模型本来不懂、或者凭常识容易答错吗？
   - ③ 能写成一看就懂的操作步骤、适用前提和验证标准吗？
   - ④ 该写进仓库哪份现有手册/技能，还是与现行铁律冲突？
   - ⑤ 对方是在分享可复用的硬方法，还是纯属推销工具/个人孤例？
3. **动态停手**：一条视频真正能用的干货不足 3 成时只摘精华不硬凑，写入账本；连续 **3 条**视频没有新价值时主动停手，转去查阅一手官方原文或更换信源。
4. **严禁倒补虚假锚点**：只给确实来自视频的新增/修订条目挂 `vid_xxx @ mm:ss`；仓库原本已有的原生 SOP 即使 `video_anchors=0`，也绝不事后硬凑视频时间戳伪造溯源。

## 第 2 段：尾部“跳过候选区”分层抽检封箱协议（大合集收官专用）

完成核心批次后，对于剩在“待核销跳过候选区”的大量同质视频（如数十条入门重播、企业管理、心态鸡汤、泛行情），**严禁逐条全量下载转录**，按以下轻量封箱流程一次性清零账本：

1. **按类抽检约 10%–15% 代表作**：每个跳过子类挑选 **2 条**高赞或压线边缘视频，按单条串行跑 `video2agent ingest` + `transcript --compact --json`（必要时抽看 1–2 帧）验明含金量。
2. **孤珠打捞而非全盘重开**：仅当抽检确凿发现“此前所有核心批都没写过、且可直接落入当前核心业务”的稀缺做法时，才为该条单独补写 1 篇精简 L2 并标 `ingested`（宁缺毋滥）。
3. **整区落账 + 切换 `new_only`**：其余未拉片条目直接依据预审标题、时长与分组归因批量写入 `.video-triage-ledger.json`（`status: "skipped"`），同步把排期总览表、明细行、专题 `README.md` 及机读追更配置（如 `tracking_mode`）统一切换为 **`new_only`**，彻底结束存量清零阶段。
