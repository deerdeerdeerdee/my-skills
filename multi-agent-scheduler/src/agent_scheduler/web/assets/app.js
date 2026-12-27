/* Agent Scheduler Console — First-Principles Light Linear Workbench */
const TOKEN = window.__SCHED_TOKEN__ || "";
const AGENTS = ["dsh", "codex", "claude", "agy"];
const AGENT_LABELS = { dsh: "DSH", codex: "Codex", claude: "Claude", agy: "AGY" };

let STATE = null;
let CATALOG = null;      // { agents: { ag: { enabled, available, models, mcps, max_concurrency } }, cached_at_utc }
let MODELS_LOADING = false;
let DOCTOR = null;
let TAB = "overview";
let POLL_TIMER = null;

// UI filter state
let TASK_CAT = "all";
let TASK_STATUS = "all";
let TASK_QUERY = "";
let RUN_STATUS_FILTER = "all";
let RUN_SOURCE_FILTER = "all";
let RUN_TASK_FILTER = "all";
let RUN_QUERY = "";
let RUN_PAGE = 1;
let RUN_PAGE_SIZE = 25;
let RUNS_PAGED = { items: [], total: 0, page: 1, page_size: 25, total_pages: 1 };
let RUNS_LOADING = false;
let CATALOG_AGENT = "dsh";
let CATALOG_QUERY = "";
let DIRTY_TIERS = new Set();
let TIER_DRAFTS = {};

async function api(path, opts = {}) {
  const headers = { "X-Scheduler-Token": TOKEN, ...(opts.headers || {}) };
  if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  const res = await fetch(path, { ...opts, headers });
  const data = await res.json().catch(() => ({ ok: false, error: "Invalid JSON response" }));
  if (res.status === 409 || data.conflict) {
    document.getElementById("conflictBanner").hidden = false;
  }
  if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.hidden = true; }, 3400);
}

function projectTz() {
  return (STATE && STATE.repo && STATE.repo.project && STATE.repo.project.timezone) || "Asia/Shanghai";
}

function fmtTime(utcIso, opts = {}) {
  if (!utcIso) return "—";
  const d = new Date(utcIso);
  if (Number.isNaN(d.getTime())) return utcIso;
  const tz = projectTz();
  const base = opts.withDate
    ? { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false, timeZone: tz }
    : { hour: "2-digit", minute: "2-digit", second: opts.withSec ? "2-digit" : undefined, hour12: false, timeZone: tz };
  return new Intl.DateTimeFormat("zh-CN", base).format(d);
}

function fmtRelMinutes(utcIso) {
  if (!utcIso) return "";
  const diffMin = Math.round((new Date(utcIso).getTime() - Date.now()) / 60000);
  if (diffMin <= 0) return "即将触发";
  if (diffMin < 60) return `${diffMin} 分钟后`;
  const h = Math.floor(diffMin / 60), m = diffMin % 60;
  return h < 24 ? (m ? `${h} 小时 ${m} 分后` : `${h} 小时后`) : `${Math.floor(h / 24)} 天后`;
}

function fmtDur(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60), r = s % 60;
  return r ? `${m}m ${r}s` : `${m}m`;
}

function statusMeta(st) {
  const map = {
    succeeded: { label: "成功", cls: "ok" },
    running: { label: "运行中", cls: "live" },
    failed: { label: "失败", cls: "bad" },
    skipped: { label: "跳过", cls: "" },
    needs_human: { label: "待人工", cls: "warn" },
    deferred_quota: { label: "配额暂缓", cls: "warn" },
    aborted: { label: "已中断", cls: "warn" },
    pending: { label: "待执行", cls: "live" },
    cancelled: { label: "已取消", cls: "" },
  };
  return map[st] || { label: st || "未知", cls: "" };
}

function describeCronZh(expr) {
  const raw = String(expr || "").trim();
  if (!raw) return "仅手动触发";
  const parts = raw.split(/\s+/);
  if (parts.length !== 5) return raw;
  const [mF, hF, domF, monF, dowF] = parts;
  const dowNames = { 0: "日", 1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日" };
  let dayLbl = "每天";
  if (domF !== "*" || monF !== "*") dayLbl = `${monF}月${domF}日`;
  else if (dowF !== "*") {
    const items = dowF.split(",").map(x => dowNames[Number(x)] || x);
    dayLbl = `每周${[...new Set(items)].join("、")}`;
  }
  const mins = mF.includes(",") ? mF.split(",").map(Number) : (mF === "*" ? [] : [Number(mF)]);
  const diffs = mins.length > 1 ? new Set(mins.slice(1).map((v, i) => v - mins[i])) : new Set();
  const isStep = diffs.size === 1 && [5, 10, 15, 20, 30].includes([...diffs][0]);
  if (hF === "*") {
    if (isStep) return `${dayLbl}每 ${[...diffs][0]} 分钟`;
    if (mins.length === 1 && !Number.isNaN(mins[0])) return `每小时 :${String(mins[0]).padStart(2, "0")}`;
  }
  if (isStep && hF.includes("-") && !hF.includes(",")) {
    const [h0, h1] = hF.split("-");
    return `${dayLbl} ${h0.padStart(2, "0")}:00–${h1.padStart(2, "0")}:59 每 ${[...diffs][0]} 分钟`;
  }
  if (mins.length === 1 && !Number.isNaN(mins[0])) {
    const hrs = hF.split(",").map(x => x.trim()).filter(Boolean);
    if (hrs.length <= 8 && hrs.every(x => /^\d+$/.test(x))) {
      return `${dayLbl} ${hrs.map(h => `${h.padStart(2, "0")}:${String(mins[0]).padStart(2, "0")}`).join("、")}`;
    }
  }
  return `${dayLbl} ${raw}`;
}

function getTaskMap() {
  const m = {};
  for (const t of ((STATE && STATE.repo && STATE.repo.tasks) || [])) m[t.id] = t;
  return m;
}

function syncTierDraftsFromState() {
  const tiers = (STATE && STATE.repo && STATE.repo.tiers) || {};
  for (const [tid, obj] of Object.entries(tiers)) {
    if (!DIRTY_TIERS.has(tid)) {
      TIER_DRAFTS[tid] = structuredClone(obj);
    }
  }
  for (const tid of Object.keys(TIER_DRAFTS)) {
    if (!(tid in tiers) && !DIRTY_TIERS.has(tid)) delete TIER_DRAFTS[tid];
  }
}

async function loadState(repoId, { silent = false } = {}) {
  const targetRepo = repoId || (STATE && STATE.repo_id) || "";
  const q = targetRepo ? ("?repo=" + encodeURIComponent(targetRepo)) : "";
  STATE = await api("/api/state" + q);
  if (STATE.models_cache && STATE.models_cache.agents && !CATALOG) {
    CATALOG = STATE.models_cache;
  }
  syncTierDraftsFromState();

  const sel = document.getElementById("repoSelect");
  const repos = Object.keys((STATE.machine && STATE.machine.repos) || {});
  sel.innerHTML = repos.map(r => `<option value="${esc(r)}" ${r === STATE.repo_id ? "selected" : ""}>${esc(r)}</option>`).join("");
  document.getElementById("repoTzHint").textContent = `显示时区 · ${projectTz()}`;

  const runs = STATE.runs || [];
  const runningN = runs.filter(r => r.status === "running").length;
  const recentFailN = runs.slice(0, 30).filter(r => r.status === "failed").length;
  const tasks = (STATE.repo && STATE.repo.tasks) || [];
  const tiers = Object.keys((STATE.repo && STATE.repo.tiers) || {});

  const runBadge = document.getElementById("navRunningBadge");
  runBadge.hidden = runningN === 0;
  runBadge.textContent = String(runningN);
  runBadge.className = "nav-count live";

  document.getElementById("navTaskCount").textContent = String(tasks.length);
  document.getElementById("navTierCount").textContent = String(tiers.length);

  const failBadge = document.getElementById("navFailBadge");
  failBadge.hidden = recentFailN === 0;
  failBadge.textContent = String(recentFailN);

  document.getElementById("lastSyncText").textContent = `已同步 ${fmtTime(STATE.server_now_utc, { withSec: true })}`;
  if (!silent) {
    render();
    if (TAB === "runs") loadRunsPage(RUN_PAGE);
  } else if (TAB === "overview") render();
}

async function loadRunsPage(page = 1) {
  if (!STATE) return;
  RUN_PAGE = Math.max(1, page);
  RUNS_LOADING = true;
  if (TAB === "runs") render();
  try {
    const qs = new URLSearchParams({
      repo: STATE.repo_id || "",
      page: String(RUN_PAGE),
      page_size: String(RUN_PAGE_SIZE),
    });
    if (RUN_STATUS_FILTER !== "all") qs.set("status", RUN_STATUS_FILTER);
    if (RUN_SOURCE_FILTER !== "all") qs.set("trigger", RUN_SOURCE_FILTER);
    if (RUN_TASK_FILTER !== "all") qs.set("task", RUN_TASK_FILTER);
    if (RUN_QUERY.trim()) qs.set("q", RUN_QUERY.trim());
    RUNS_PAGED = await api("/api/runs?" + qs.toString());
  } catch (e) {
    toast("加载运行历史失败: " + e.message);
  } finally {
    RUNS_LOADING = false;
    if (TAB === "runs") render();
  }
}

async function loadModels(force = false) {
  if (MODELS_LOADING) return;
  MODELS_LOADING = true;
  if (TAB === "tiers" || TAB === "agents") render();
  try {
    const res = await api("/api/models" + (force ? "?refresh=1" : ""));
    CATALOG = { agents: res.agents, cached_at_utc: res.cached_at_utc };
    if (force) toast("已刷新 4 端实时可用模型目录");
  } catch (e) {
    toast("探测模型失败: " + e.message);
  } finally {
    MODELS_LOADING = false;
    render();
  }
}

async function patchRepo(op, payload, successMsg) {
  const res = await api("/api/repo/patch", {
    method: "POST",
    body: JSON.stringify({ repo_id: STATE.repo_id, op, payload, expected_mtime: STATE.repo_mtime }),
  });
  STATE.repo = res.repo;
  STATE.repo_mtime = res.repo_mtime;
  document.getElementById("conflictBanner").hidden = true;
  if (successMsg) toast(successMsg);
  await loadState(STATE.repo_id);
}

async function triggerTask(taskId) {
  try {
    await api("/api/task/run", { method: "POST", body: JSON.stringify({ repo_id: STATE.repo_id, task_id: taskId }) });
    toast(`已启动任务：${taskId}`);
    setTimeout(() => loadState(STATE.repo_id), 1000);
  } catch (e) {
    toast("触发失败: " + e.message);
  }
}

function renderTopbar(title, sub, actionsHtml = "") {
  document.getElementById("pageTitle").textContent = title;
  document.getElementById("pageSubtitle").textContent = sub;
  document.getElementById("topbarActions").innerHTML = actionsHtml;
}

function render() {
  if (!STATE) return;
  const view = document.getElementById("view");
  if (TAB === "overview") renderOverview(view);
  else if (TAB === "tasks") renderTasks(view);
  else if (TAB === "tiers") renderTiers(view);
  else if (TAB === "runs") renderRuns(view);
  else renderAgents(view);
}

/* ==================== 1. OVERVIEW ==================== */
function renderOverview(el) {
  const tasks = (STATE.repo && STATE.repo.tasks) || [];
  const tMap = getTaskMap();
  const tMeta = STATE.task_meta || {};
  const runs = STATE.runs || [];
  const running = runs.filter(r => r.status === "running");
  const finished = runs.filter(r => r.status !== "running");
  const recent20 = finished.slice(0, 20);
  const okRate = recent20.length ? Math.round((recent20.filter(r => r.status === "succeeded").length / recent20.length) * 100) : 100;
  const enabledN = tasks.filter(t => t.enabled !== false).length;
  const agentsCfg = (STATE.machine && STATE.machine.agents) || {};
  const busy = STATE.agent_busy || {};

  renderTopbar(
    "实时驾驶舱",
    `${(STATE.repo && STATE.repo.project && STATE.repo.project.name) || STATE.repo_id} · 每 5 秒自动更新`,
    `<button type="button" class="btn btn-sm" onclick="loadModels(true)">探测 4 端模型</button>`
  );

  // Upcoming schedule (Cron next_run_utc + pending oneshots)
  const upcoming = [];
  for (const t of tasks) {
    const m = tMeta[t.id];
    if (t.enabled !== false && m && m.next_run_utc) {
      upcoming.push({ at: m.next_run_utc, title: t.name || t.id, id: t.id, tier: t.tier, kind: "cron" });
    }
  }
  for (const j of (STATE.oneshots || [])) {
    if (j.status === "pending") {
      upcoming.push({ at: j.run_at_utc, title: j.title || j.job_id, id: j.job_id, tier: "once", kind: "once" });
    }
  }
  upcoming.sort((a, b) => a.at.localeCompare(b.at));

  const liveHtml = running.length ? `
    <div class="live-list">
      ${running.map(r => {
        const t = tMap[r.task_id] || {};
        const elSec = Math.max(0, Math.round((Date.now() - new Date(r.started_at_utc).getTime()) / 1000));
        return `<div class="live-row">
          <span class="dot live"></span>
          <div class="live-row-main">
            <div class="live-row-title">${esc(t.name || r.task_id)} <span class="cell-id">${esc(r.task_id)}</span></div>
            <div class="live-row-desc">${esc(r.progress_text ? `实时进度：${r.progress_text}` : (t.description || "正在执行中…"))}</div>
          </div>
          <span class="pill live">已跑 ${fmtDur(elSec)}</span>
          ${r.tier_used ? `<span class="pill tier">${esc(r.tier_used)}</span>` : ""}
          <button type="button" class="btn btn-sm" onclick="openRunDrawer('${esc(r.run_id)}')">查看轨迹</button>
        </div>`;
      }).join("")}
    </div>` : "";

  el.innerHTML = `
    <div class="stat-strip">
      <div class="stat-cell">
        <div class="stat-label">正在运行</div>
        <div class="stat-value">${running.length}<span class="stat-meta">${running.length ? "活跃执行中" : "当前空闲"}</span></div>
      </div>
      <div class="stat-cell">
        <div class="stat-label">近 20 次成功率</div>
        <div class="stat-value" style="color:${okRate >= 85 ? "var(--ok)" : okRate >= 65 ? "var(--warn)" : "var(--bad)"}">${okRate}%<span class="stat-meta">${recent20.filter(r => r.status === "failed").length} 次失败</span></div>
      </div>
      <div class="stat-cell">
        <div class="stat-label">已启用定时任务</div>
        <div class="stat-value">${enabledN}<span class="stat-meta">/ 共 ${tasks.length} 项</span></div>
      </div>
      <div class="stat-cell">
        <div class="stat-label">4 端并发占用</div>
        <div class="stat-value">${Object.values(busy).reduce((a, b) => a + b, 0)}<span class="stat-meta">活跃槽位</span></div>
      </div>
    </div>

    ${liveHtml}

    <div class="two-col">
      <div>
        <div class="section-head">
          <h2 class="section-title">刚刚跑完</h2>
          <button type="button" class="btn-ghost btn-sm" onclick="switchTab('runs')">查看全部 ${runs.length} 条 →</button>
        </div>
        <div class="panel">
          <div class="feed-list">
            ${finished.slice(0, 14).map(r => {
              const t = tMap[r.task_id] || {};
              const sm = statusMeta(r.status);
              const runnerLabel = r.last_agent ? `${r.last_agent}${r.last_model ? " · " + r.last_model.replace(/^group\//, "") : ""}` : (r.tier_used || "shell");
              return `<div class="feed-row" onclick="openRunDrawer('${esc(r.run_id)}')">
                <div class="feed-time">${fmtTime(r.started_at_utc, { withDate: true })}</div>
                <div class="feed-main">
                  <div class="feed-head">
                    <span class="feed-title">${esc(t.name || r.task_id)}</span>
                    <span class="pill ${sm.cls}">${sm.label}</span>
                    <span class="muted">${esc(runnerLabel)}</span>
                  </div>
                  <div class="feed-summary">${esc(r.summary || t.description || "点击查看详细尝试链路")}</div>
                </div>
                <div class="muted num">${fmtDur(r.elapsed_seconds)}</div>
              </div>`;
            }).join("") || `<div class="empty-box">暂无运行记录。进入“任务中心”可立即试跑任意任务。</div>`}
          </div>
        </div>
      </div>

      <div>
        <div class="section-head">
          <h2 class="section-title">即将执行</h2>
          <span class="section-sub">${projectTz()}</span>
        </div>
        <div class="panel">
          ${upcoming.slice(0, 8).map(u => `
            <div class="upcoming-row">
              <div style="min-width:0">
                <div style="font-weight:600;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(u.title)}</div>
                <div class="muted">${fmtTime(u.at, { withDate: true })} · ${fmtRelMinutes(u.at)}</div>
              </div>
              <span class="pill tier">${esc(u.tier || "—")}</span>
            </div>
          `).join("") || `<div class="empty-box">当前没有已启用的定时或一次性任务。</div>`}
        </div>

        <div class="section-head">
          <h2 class="section-title">4 端 Agent 状态</h2>
          <button type="button" class="btn-ghost btn-sm" onclick="switchTab('tiers')">看可用模型 →</button>
        </div>
        <div class="panel">
          <div class="agent-mini-grid">
            ${AGENTS.map(ag => {
              const cfg = agentsCfg[ag] || {};
              const cat = CATALOG && CATALOG.agents && CATALOG.agents[ag];
              const used = busy[ag] || 0;
              const maxC = cfg.max_concurrency || 4;
              const okDot = cfg.enabled === false ? "warn" : (cat ? (cat.available ? "ok" : "bad") : "ok");
              return `<div class="agent-mini">
                <div class="agent-mini-top">
                  <span><span class="dot ${okDot}" style="margin-right:6px"></span>${AGENT_LABELS[ag]}</span>
                  <span class="muted num">${used}/${maxC} 槽</span>
                </div>
                <div class="muted">${cat ? `${cat.models.length} 个可用模型 · ${cat.mcps.length} MCP` : (MODELS_LOADING ? "探测模型中…" : "点击查看模型目录")}</div>
              </div>`;
            }).join("")}
          </div>
        </div>
      </div>
    </div>`;
}

/* ==================== 2. TASKS CENTER ==================== */
function renderTasks(el) {
  const tasks = (STATE.repo && STATE.repo.tasks) || [];
  const tMeta = STATE.task_meta || {};
  const categories = [...new Set(tasks.map(t => t.category || "未分组"))];

  renderTopbar(
    "任务中心",
    "看清每个任务做什么、何时跑、上次产出，并做日常启停与档位微调",
    `<span class="muted">共 ${tasks.length} 项任务 · 改动直接原子写回 scheduler.yaml</span>`
  );

  const filtered = tasks.filter(t => {
    const cat = t.category || "未分组";
    if (TASK_CAT !== "all" && cat !== TASK_CAT) return false;
    const last = (tMeta[t.id] && tMeta[t.id].last_run) || null;
    if (TASK_STATUS === "enabled" && t.enabled === false) return false;
    if (TASK_STATUS === "disabled" && t.enabled !== false) return false;
    if (TASK_STATUS === "failed" && (!last || last.status !== "failed")) return false;
    if (TASK_QUERY) {
      const hay = `${t.id} ${t.name || ""} ${t.description || ""} ${cat} ${t.tier || ""}`.toLowerCase();
      if (!hay.includes(TASK_QUERY.toLowerCase())) return false;
    }
    return true;
  });

  el.innerHTML = `
    <div class="toolbar">
      <div class="chip-group">
        <button type="button" class="chip ${TASK_CAT === "all" ? "active" : ""}" onclick="TASK_CAT='all';render()">全部分类 (${tasks.length})</button>
        ${categories.map(c => `<button type="button" class="chip ${TASK_CAT === c ? "active" : ""}" onclick="TASK_CAT='${esc(c)}';render()">${esc(c)}</button>`).join("")}
      </div>
      <div style="flex:1"></div>
      <select aria-label="状态筛选" onchange="TASK_STATUS=this.value;render()">
        <option value="all" ${TASK_STATUS === "all" ? "selected" : ""}>全部状态</option>
        <option value="enabled" ${TASK_STATUS === "enabled" ? "selected" : ""}>仅已启用</option>
        <option value="disabled" ${TASK_STATUS === "disabled" ? "selected" : ""}>仅已停用</option>
        <option value="failed" ${TASK_STATUS === "failed" ? "selected" : ""}>最近失败</option>
      </select>
      <input type="search" class="search-input" placeholder="搜索任务名、职责说明、ID…" value="${esc(TASK_QUERY)}" oninput="TASK_QUERY=this.value;render()" />
    </div>

    <div class="table-wrapper" tabindex="0" role="region" aria-label="定时任务目录">
      <table class="data-table">
        <thead>
          <tr>
            <th>任务与职责说明</th>
            <th>执行频率 &amp; 下次运行</th>
            <th>档位路由</th>
            <th>上次执行</th>
            <th>启用</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          ${filtered.map(t => {
            const m = tMeta[t.id] || {};
            const last = m.last_run;
            const sm = last ? statusMeta(last.status) : null;
            const humanSched = t.schedule_label || describeCronZh(t.schedule);
            return `<tr class="clickable" onclick="openTaskDrawer('${esc(t.id)}')">
              <th>
                <div class="cell-title">
                  <span>${esc(t.name || t.id)}</span>
                  ${t.category ? `<span class="pill">${esc(t.category)}</span>` : ""}
                </div>
                <div class="cell-id">${esc(t.id)}</div>
                <div class="cell-desc">${esc(t.description || "暂无中文说明（点击右侧抽屉可补充）")}</div>
              </th>
              <td>
                <div style="font-weight:500">${esc(humanSched)}</div>
                <div class="muted num">${m.next_run_utc ? `下次 ${fmtTime(m.next_run_utc, { withDate: true })}（${fmtRelMinutes(m.next_run_utc)}）` : (t.enabled === false ? "已停用" : "手动触发")}</div>
              </td>
              <td>
                <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap">
                  <span class="pill tier">${esc(t.tier || "shell")}</span>
                  ${t.escalate_tier ? `<span class="muted">→</span><span class="pill">${esc(t.escalate_tier)}</span>` : ""}
                </div>
                <div class="muted num" style="margin-top:3px">超时 ${t.timeout_seconds || 900}s</div>
              </td>
              <td>
                ${last ? `
                  <div style="display:flex;align-items:center;gap:6px">
                    <span class="pill ${sm.cls}">${sm.label}</span>
                    <span class="muted num">${fmtDur(last.elapsed_seconds)}</span>
                  </div>
                  <div class="muted num" style="margin-top:3px">${fmtTime(last.started_at_utc, { withDate: true })}</div>
                ` : `<span class="muted">尚未记录</span>`}
              </td>
              <td onclick="event.stopPropagation()">
                <label class="switch" aria-label="启用或停用 ${esc(t.id)}">
                  <input type="checkbox" ${t.enabled !== false ? "checked" : ""} onchange="toggleTaskEnabled('${esc(t.id)}', this.checked)" />
                  <span class="switch-track"></span>
                </label>
              </td>
              <td onclick="event.stopPropagation()">
                <div style="display:flex;gap:6px">
                  <button type="button" class="btn btn-sm" onclick="triggerTask('${esc(t.id)}')">立即跑</button>
                  <button type="button" class="btn-ghost btn-sm" onclick="openTaskDrawer('${esc(t.id)}')">详情</button>
                </div>
              </td>
            </tr>`;
          }).join("") || `<tr><td colspan="6" class="empty-box">没有符合筛选条件的任务。</td></tr>`}
        </tbody>
      </table>
    </div>`;
}

async function toggleTaskEnabled(taskId, enabled) {
  try {
    await patchRepo("toggle_task", { task_id: taskId, enabled }, `${taskId} 已${enabled ? "启用" : "停用"}`);
  } catch (e) {
    toast("更新失败: " + e.message);
    await loadState(STATE.repo_id);
  }
}

/* ==================== 3. TIERS & LIVE MODEL CATALOG ==================== */
function renderTiers(el) {
  if (!CATALOG && !MODELS_LOADING) loadModels(false);
  const tiers = TIER_DRAFTS;
  const tasks = (STATE.repo && STATE.repo.tasks) || [];
  const rt = (STATE.machine && STATE.machine.runtime) || {};
  const idleS = rt.idle_timeout_seconds ?? 240;
  const loopRep = rt.loop_repeat_threshold ?? 4;
  const loopErr = rt.loop_error_threshold ?? 6;

  renderTopbar(
    "档位与模型",
    "先选 Agent，再从实时探测到的真实模型与思考深度下拉编排容灾顺位",
    `
      <button type="button" class="btn btn-sm" onclick="loadModels(true)" ${MODELS_LOADING ? "disabled" : ""}>${MODELS_LOADING ? "探测中…" : "重新探测 4 端模型"}</button>
      <button type="button" class="btn btn-sm btn-primary" onclick="openAddTierModal()">+ 新建档位</button>
    `
  );

  const catAgents = (CATALOG && CATALOG.agents) || {};
  const activeCat = catAgents[CATALOG_AGENT] || { models: [], mcps: [], available: false };
  const filteredModels = (activeCat.models || []).filter(m => {
    if (!CATALOG_QUERY) return true;
    return `${m.id} ${m.label} ${m.description || ""}`.toLowerCase().includes(CATALOG_QUERY.toLowerCase());
  });
  const tierIds = Object.keys(tiers);

  const catalogHtml = `
    <div class="panel">
      <div class="panel-head">
        <div>
          <strong style="font-size:13.5px">4 端 Agent 实时可用模型目录</strong>
          <span class="muted" style="margin-left:8px">${CATALOG && CATALOG.cached_at_utc ? `探测于 ${fmtTime(CATALOG.cached_at_utc, { withSec: true })}` : (MODELS_LOADING ? "正在探测 4 端 CLI…" : "待加载")}</span>
        </div>
        <input type="search" style="width:220px" placeholder="搜索模型 ID 或名称…" value="${esc(CATALOG_QUERY)}" oninput="CATALOG_QUERY=this.value;render()" />
      </div>
      <div class="catalog-tabs">
        ${AGENTS.map(ag => {
          const info = catAgents[ag];
          const cnt = info ? info.models.length : "…";
          return `<button type="button" class="chip ${CATALOG_AGENT === ag ? "active" : ""}" onclick="CATALOG_AGENT='${ag}';render()">
            ${AGENT_LABELS[ag]} (${cnt})
          </button>`;
        }).join("")}
        <div style="flex:1"></div>
        <div class="muted">已挂 MCP：${(activeCat.mcps || []).length ? activeCat.mcps.map(m => `<code>${esc(m)}</code>`).join(" ") : "无"}</div>
      </div>
      ${MODELS_LOADING && !CATALOG ? `<div class="empty-box">正在并行读取 4 个 Agent CLI 的实时模型目录（约 2–4 秒）…</div>` : `
        <div class="model-grid">
          ${filteredModels.map(m => `
            <div class="model-item">
              <div class="model-item-top">
                <div style="min-width:0">
                  <div class="model-label">${esc(m.label || m.id)}</div>
                  <div class="model-id">${esc(m.id)}</div>
                </div>
                ${tierIds.length ? `
                  <select class="btn-sm" style="width:auto;padding:2px 6px;font-size:11.5px" aria-label="添加到档位" onchange="quickAddModelToTier(this.value,'${esc(CATALOG_AGENT)}','${esc(m.id)}','${esc((m.efforts || [])[1] || (m.efforts || [])[0] || "")}');this.value=''">
                    <option value="">+ 加入档位</option>
                    ${tierIds.map(tid => `<option value="${esc(tid)}">${esc(tid)}</option>`).join("")}
                  </select>` : ""}
              </div>
              ${m.description ? `<div class="muted" style="font-size:11.5px">${esc(m.description)}</div>` : ""}
              ${(m.efforts && m.efforts.length) ? `<div class="model-efforts">${m.efforts.map(ef => `<span class="effort-tag">${esc(ef)}</span>`).join("")}</div>` : ""}
            </div>
          `).join("") || `<div class="empty-box" style="grid-column:1/-1">该 Agent 暂无匹配模型，可点右上角“重新探测”。</div>`}
        </div>
      `}
    </div>`;

  const guardStripHtml = `
    <div class="guard-strip">
      <strong>三信号实时保护已开启</strong>
      <span>空闲僵死：${idleS}s 零输出秒切备胎</span>
      <span>·</span>
      <span>死循环拦截：同工具重复 ${loopRep} 次或连错 ${loopErr} 次自动止损</span>
      <span>·</span>
      <span>健康慢任务：按单顺位独立天花板跑完，不半路腰斩</span>
      <div style="flex:1"></div>
      <button type="button" class="btn-ghost btn-sm" onclick="switchTab('agents')">去本机底座调整阈值 →</button>
    </div>`;

  const tierCardsHtml = Object.entries(tiers).map(([tid, t]) => {
    const steps = t.steps || [];
    const dirty = DIRTY_TIERS.has(tid);
    const refTasks = tasks.filter(x => x.tier === tid || x.escalate_tier === tid);
    return `
      <section class="tier-card ${dirty ? "dirty" : ""}">
        <div class="tier-head">
          <span class="tier-id-badge">${esc(tid)}</span>
          <input type="text" style="width:220px;font-weight:600" value="${esc(t.name || "")}" placeholder="档位中文名称" oninput="markTierDirty('${esc(tid)}');TIER_DRAFTS['${esc(tid)}'].name=this.value" />
          <span class="pill">${refTasks.length} 个任务使用</span>
          ${dirty ? `<span class="pill warn">未保存修改</span>` : ""}
          <div style="flex:1"></div>
          ${refTasks.length === 0 ? `<button type="button" class="btn btn-sm btn-danger" onclick="deleteTier('${esc(tid)}')">删除档位</button>` : ""}
          <button type="button" class="btn btn-sm ${dirty ? "btn-primary" : ""}" onclick="saveSingleTier('${esc(tid)}')">保存此档位</button>
        </div>
        <div class="tier-body">
          <div class="tier-meta-grid">
            <div class="field-group" style="margin:0">
              <label>定位说明（人看）</label>
              <input type="text" value="${esc(t.description || "")}" placeholder="哪些任务走这个档位" oninput="markTierDirty('${esc(tid)}');TIER_DRAFTS['${esc(tid)}'].description=this.value" />
            </div>
            <div class="field-group" style="margin:0">
              <label>执行风格指令（自动拼入静态 Prompt 前缀）</label>
              <input type="text" value="${esc(t.prompt_hint || "")}" placeholder="可选，如：严格核对输出 Schema，禁止发散" oninput="markTierDirty('${esc(tid)}');TIER_DRAFTS['${esc(tid)}'].prompt_hint=this.value" />
            </div>
          </div>

          <div>
            <div class="step-table-head">
              <span>顺位</span><span>Agent</span><span>实时模型选择</span><span>思考深度</span><span>单步超时(s)</span><span>启用</span><span></span>
            </div>
            <div style="display:flex;flex-direction:column;gap:6px;margin-top:6px">
              ${steps.map((s, idx) => {
                const agInfo = catAgents[s.agent] || { models: [] };
                const mlist = agInfo.models || [];
                const matchedModel = mlist.find(m => m.id === s.model);
                const missingLive = Boolean(CATALOG && s.model && !matchedModel);
                const efforts = matchedModel ? (matchedModel.efforts || []) : [];
                return `<div class="step-row ${missingLive ? "invalid" : ""}">
                  <div class="step-order">
                    <span class="step-num">#${idx + 1}</span>
                    <button type="button" class="icon-btn" title="上移" onclick="moveTierStep('${esc(tid)}',${idx},-1)">↑</button>
                    <button type="button" class="icon-btn" title="下移" onclick="moveTierStep('${esc(tid)}',${idx},1)">↓</button>
                  </div>
                  <select aria-label="选择 Agent" onchange="onStepAgentChange('${esc(tid)}',${idx},this.value)">
                    ${AGENTS.map(a => `<option value="${a}" ${s.agent === a ? "selected" : ""}>${AGENT_LABELS[a]}</option>`).join("")}
                  </select>
                  <select aria-label="选择模型" onchange="onStepModelChange('${esc(tid)}',${idx},this.value)">
                    ${!s.model ? `<option value="">— 请选择模型 —</option>` : ""}
                    ${missingLive ? `<option value="${esc(s.model)}" selected>⚠ 未在当前列表: ${esc(s.model)}</option>` : ""}
                    ${mlist.length ? mlist.map(m => `<option value="${esc(m.id)}" ${m.id === s.model ? "selected" : ""}>${esc(m.label || m.id)} (${esc(m.id)})</option>`).join("")
                      : (s.model && !missingLive ? `<option value="${esc(s.model)}" selected>${esc(s.model)}</option>` : `<option value="" disabled>模型探测中…</option>`)}
                  </select>
                  <select aria-label="选择思考深度" ${efforts.length === 0 ? "disabled" : ""} onchange="markTierDirty('${esc(tid)}');TIER_DRAFTS['${esc(tid)}'].steps[${idx}].effort=this.value">
                    ${efforts.length === 0
                      ? `<option value="" selected>模型内置</option>`
                      : efforts.map(ef => `<option value="${esc(ef)}" ${s.effort === ef ? "selected" : ""}>${esc(ef)}</option>`).join("")}
                  </select>
                  <input type="number" min="30" max="3600" placeholder="自动" value="${s.timeout_seconds || ""}" oninput="markTierDirty('${esc(tid)}');const v=Number(this.value);if(v>0)TIER_DRAFTS['${esc(tid)}'].steps[${idx}].timeout_seconds=v;else delete TIER_DRAFTS['${esc(tid)}'].steps[${idx}].timeout_seconds" />
                  <label class="switch" aria-label="启用该顺位">
                    <input type="checkbox" ${s.enabled !== false ? "checked" : ""} onchange="markTierDirty('${esc(tid)}');TIER_DRAFTS['${esc(tid)}'].steps[${idx}].enabled=this.checked" />
                    <span class="switch-track"></span>
                  </label>
                  <button type="button" class="icon-btn danger-text" title="移除顺位" onclick="markTierDirty('${esc(tid)}');TIER_DRAFTS['${esc(tid)}'].steps.splice(${idx},1);render()">×</button>
                </div>`;
              }).join("") || `<div class="empty-box" style="padding:14px">该档位还没有执行顺位，请点击下方添加。</div>`}
            </div>
          </div>

          <div class="tier-foot">
            <button type="button" class="btn btn-sm" onclick="addStepToTier('${esc(tid)}')">+ 添加容灾顺位</button>
            <span class="muted">按从上到下顺序执行，上一步失败或超时后自动切换下一顺位</span>
          </div>
        </div>
      </section>`;
  }).join("");

  el.innerHTML = catalogHtml + guardStripHtml + tierCardsHtml;
}

function markTierDirty(tid) {
  DIRTY_TIERS.add(tid);
}

function onStepAgentChange(tid, idx, newAgent) {
  markTierDirty(tid);
  const st = TIER_DRAFTS[tid].steps[idx];
  st.agent = newAgent;
  const mlist = (CATALOG && CATALOG.agents && CATALOG.agents[newAgent] && CATALOG.agents[newAgent].models) || [];
  if (mlist.length) {
    st.model = mlist[0].id;
    st.effort = (mlist[0].efforts && (mlist[0].efforts.includes("medium") ? "medium" : mlist[0].efforts[0])) || "";
  } else {
    st.model = "";
    st.effort = "";
  }
  render();
}

function onStepModelChange(tid, idx, newModel) {
  markTierDirty(tid);
  const st = TIER_DRAFTS[tid].steps[idx];
  st.model = newModel;
  const mlist = (CATALOG && CATALOG.agents && CATALOG.agents[st.agent] && CATALOG.agents[st.agent].models) || [];
  const found = mlist.find(m => m.id === newModel);
  const efforts = (found && found.efforts) || [];
  if (efforts.length === 0) st.effort = "";
  else if (!efforts.includes(st.effort)) st.effort = efforts.includes("medium") ? "medium" : efforts[0];
  render();
}

function moveTierStep(tid, idx, delta) {
  const arr = TIER_DRAFTS[tid].steps;
  const ni = idx + delta;
  if (ni < 0 || ni >= arr.length) return;
  markTierDirty(tid);
  [arr[idx], arr[ni]] = [arr[ni], arr[idx]];
  render();
}

function addStepToTier(tid) {
  markTierDirty(tid);
  const ag = "dsh";
  const mlist = (CATALOG && CATALOG.agents && CATALOG.agents[ag] && CATALOG.agents[ag].models) || [];
  const first = mlist[0];
  TIER_DRAFTS[tid].steps.push({
    agent: ag,
    model: first ? first.id : "",
    effort: first && first.efforts && first.efforts.length ? (first.efforts.includes("medium") ? "medium" : first.efforts[0]) : "",
    enabled: true,
  });
  render();
}

function quickAddModelToTier(tid, agent, model, effort) {
  if (!tid || !TIER_DRAFTS[tid]) return;
  markTierDirty(tid);
  TIER_DRAFTS[tid].steps.push({ agent, model, effort: effort || "", enabled: true });
  toast(`已加入档位 ${tid}（别忘了点“保存此档位”）`);
  render();
}

async function saveSingleTier(tid) {
  try {
    const draft = TIER_DRAFTS[tid];
    await patchRepo("update_tier", { tier_id: tid, tier: draft }, `档位 ${tid} 已原子写入 scheduler.yaml`);
    DIRTY_TIERS.delete(tid);
    render();
  } catch (e) {
    toast("保存档位失败: " + e.message);
  }
}

async function deleteTier(tid) {
  try {
    await patchRepo("delete_tier", { tier_id: tid }, `已删除档位 ${tid}`);
    DIRTY_TIERS.delete(tid);
    delete TIER_DRAFTS[tid];
    render();
  } catch (e) {
    toast("无法删除: " + e.message);
  }
}

async function saveBudgetRatio(ratio) {
  try {
    await patchRepo("update_defaults", { first_attempt_budget_ratio: ratio }, `首顺位预算上限已更新为 ${Math.round(ratio * 100)}%`);
  } catch (e) {
    toast("更新失败: " + e.message);
  }
}

function openAddTierModal() {
  const dlg = document.getElementById("addTierDialog");
  document.getElementById("newTierId").value = "";
  document.getElementById("newTierName").value = "";
  document.getElementById("newTierDesc").value = "";
  dlg.showModal();
}

/* ==================== 4. RUNS INSPECTOR (SERVER-PAGINATED) ==================== */
function renderRuns(el) {
  const tMap = getTaskMap();
  const tasks = (STATE.repo && STATE.repo.tasks) || [];
  const p = RUNS_PAGED;
  const items = p.items || [];

  renderTopbar("运行透视", `共 ${p.total} 条历史记录 · 第 ${p.page}/${p.total_pages} 页 · 点击任意行查看容灾链路与原始错误`, "");

  el.innerHTML = `
    <div class="toolbar">
      <div class="chip-group">
        ${[["all", "全部"], ["running", "运行中"], ["succeeded", "成功"], ["failed", "失败"], ["skipped", "跳过"], ["deferred_quota", "配额暂缓"]].map(([v, l]) =>
          `<button type="button" class="chip ${RUN_STATUS_FILTER === v ? "active" : ""}" onclick="RUN_STATUS_FILTER='${v}';loadRunsPage(1)">${l}</button>`
        ).join("")}
      </div>
      <div class="chip-group">
        ${[["all", "全部来源"], ["scheduled", "定时常规"], ["workflow", "工作流"]].map(([v, l]) =>
          `<button type="button" class="chip ${RUN_SOURCE_FILTER === v ? "active" : ""}" onclick="RUN_SOURCE_FILTER='${v}';loadRunsPage(1)">${l}</button>`
        ).join("")}
      </div>
      <div style="flex:1"></div>
      <select aria-label="按任务筛选" style="max-width:175px" onchange="RUN_TASK_FILTER=this.value;loadRunsPage(1)">
        <option value="all">全部任务</option>
        ${tasks.map(t => `<option value="${esc(t.id)}" ${RUN_TASK_FILTER === t.id ? "selected" : ""}>${esc(t.name || t.id)}</option>`).join("")}
      </select>
      <input type="search" class="search-input" style="width:155px;min-width:130px" placeholder="搜 Run ID / 摘要…" value="${esc(RUN_QUERY)}" onkeydown="if(event.key==='Enter'){RUN_QUERY=this.value;loadRunsPage(1)}" oninput="RUN_QUERY=this.value" />
      <button type="button" class="btn btn-sm" onclick="loadRunsPage(1)">查询</button>
    </div>

    <div class="table-wrapper" tabindex="0" role="region" aria-label="运行历史记录">
      <table class="data-table">
        <thead>
          <tr>
            <th>开始时间 (${esc(projectTz())})</th>
            <th>任务</th>
            <th>档位 / 实际执行</th>
            <th>状态</th>
            <th>耗时</th>
            <th>结果摘要 / 报错主因</th>
          </tr>
        </thead>
        <tbody>
          ${RUNS_LOADING && !items.length ? `<tr><td colspan="6" class="empty-box">加载运行记录中…</td></tr>` : items.map(r => {
            const t = tMap[r.task_id] || {};
            const sm = statusMeta(r.status);
            return `<tr class="clickable" onclick="openRunDrawer('${esc(r.run_id)}')">
              <td class="num" style="white-space:nowrap">${fmtTime(r.started_at_utc, { withDate: true })}</td>
              <th>
                <div class="cell-title">${esc(t.name || r.task_id)}${r.trigger_kind === "workflow" ? ` <span class="pill tier">工作流</span>` : (!tMap[r.task_id] ? ` <span class="pill">临时</span>` : "")}</div>
                <div class="cell-id">${esc(r.run_id)}</div>
              </th>
              <td>
                <div>${r.tier_used ? `<span class="pill tier">${esc(r.tier_used)}</span>` : ""} ${r.last_agent ? `<span class="muted">${esc(r.last_agent)}/${esc((r.last_model || "").replace(/^group\//, ""))}</span>` : ""}</div>
                ${r.attempts_count > 1 ? `<div class="muted">共尝试 ${r.attempts_count} 顺位</div>` : ""}
              </td>
              <td><span class="pill ${sm.cls}">${sm.label}</span></td>
              <td class="num" style="white-space:nowrap">${fmtDur(r.elapsed_seconds)}</td>
              <td><div class="truncate" title="${esc(r.summary)}">${esc(r.summary || r.progress_text || "—")}</div></td>
            </tr>`;
          }).join("") || `<tr><td colspan="6" class="empty-box">当前筛选条件下暂无运行记录。</td></tr>`}
        </tbody>
      </table>
      <div class="pagination-bar">
        <span class="num">共 ${p.total} 条 · 每页 ${p.page_size} 条 · 当前第 ${p.page} / ${p.total_pages} 页</span>
        <div class="pagination-btns">
          <button type="button" class="btn btn-sm" ${p.page <= 1 ? "disabled" : ""} onclick="loadRunsPage(${p.page - 1})">上一页</button>
          <button type="button" class="btn btn-sm" ${p.page >= p.total_pages ? "disabled" : ""} onclick="loadRunsPage(${p.page + 1})">下一页</button>
        </div>
      </div>
    </div>`;
}

/* ==================== 5. MACHINE AGENTS, BREAKERS & VERSIONS ==================== */
function renderAgents(el) {
  const agents = (STATE.machine && STATE.machine.agents) || {};
  const rt = (STATE.machine && STATE.machine.runtime) || {};
  const busy = STATE.agent_busy || {};
  const caps = STATE.agent_caps || {};
  const versions = STATE.versions || {};
  const breakers = STATE.breakers || [];

  renderTopbar(
    "本机 4 端底座",
    "直写 ~/.agent-scheduler/config.yaml · 4 端能力自描述配置、版本指纹、熔断管理与三信号阈值",
    `
      <button type="button" class="btn btn-sm" onclick="checkContracts()">运行 4 端契约冒烟</button>
      <button type="button" class="btn btn-sm" onclick="runDoctor()">全量体检</button>
      <button type="button" class="btn btn-sm btn-primary" onclick="saveMachine()">保存本机配置</button>
    `
  );

  const breakerHtml = `
    <div class="panel">
      <div class="panel-head">
        <strong>顺位熔断与冷却状态（SQLite 持久态）</strong>
        ${breakers.length ? `<button type="button" class="btn btn-sm" onclick="resetBreaker('')">全部一键解封</button>` : `<span class="pill ok">当前无熔断</span>`}
      </div>
      ${breakers.length ? `
        <table class="data-table">
          <thead><tr><th>目标顺位</th><th>原因</th><th>状态</th><th>冷却至 (${esc(projectTz())})</th><th>最后报错</th><th></th></tr></thead>
          <tbody>
            ${breakers.map(b => `<tr>
              <th class="mono">${esc(b.target_key)}</th>
              <td><span class="pill warn">${esc(b.error_kind)}</span></td>
              <td><span class="pill ${b.is_open ? "bad" : "ok"}">${b.is_open ? "熔断跳过中" : "已恢复"}</span></td>
              <td class="num">${b.open_until_utc ? fmtTime(b.open_until_utc, { withDate: true }) : "—"}</td>
              <td><div class="truncate">${esc(b.last_error)}</div></td>
              <td><button type="button" class="btn btn-sm" onclick="resetBreaker('${esc(b.target_key)}')">解封</button></td>
            </tr>`).join("")}
          </tbody>
        </table>` : `<div class="panel-pad muted">所有 Agent 与模型通道畅通。当某模型连续配额耗尽、下线或升级协议破损时，系统会自动进入短熔断绕行，防止反复撞墙。</div>`}
    </div>`;

  const guardCfgHtml = `
    <div class="panel">
      <div class="panel-head"><strong>三信号监管与自动清理阈值</strong><span class="muted">保存后全局生效</span></div>
      <div class="panel-pad" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px">
        <div class="field-group" style="margin:0">
          <label>空闲僵死秒数（idle_timeout）</label>
          <input type="number" min="0" max="1800" value="${rt.idle_timeout_seconds ?? 240}" oninput="STATE.machine.runtime.idle_timeout_seconds=Number(this.value)" />
        </div>
        <div class="field-group" style="margin:0">
          <label>死循环同参重复上限</label>
          <input type="number" min="0" max="20" value="${rt.loop_repeat_threshold ?? 4}" oninput="STATE.machine.runtime.loop_repeat_threshold=Number(this.value)" />
        </div>
        <div class="field-group" style="margin:0">
          <label>死循环连续工具报错上限</label>
          <input type="number" min="0" max="20" value="${rt.loop_error_threshold ?? 6}" oninput="STATE.machine.runtime.loop_error_threshold=Number(this.value)" />
        </div>
        <div class="field-group" style="margin:0">
          <label>产物目录自动保留（天）</label>
          <input type="number" min="1" max="365" value="${rt.run_retention_days ?? 14}" oninput="STATE.machine.runtime.run_retention_days=Number(this.value)" />
        </div>
      </div>
    </div>`;

  const docHtml = DOCTOR ? `
    <div class="panel">
      <div class="panel-head">
        <strong>4 端能力体检结果</strong>
        <span class="pill ${DOCTOR.ok && !(DOCTOR.warnings || []).length ? "ok" : "warn"}">${DOCTOR.ok && !(DOCTOR.warnings || []).length ? "0 错 0 警" : `${(DOCTOR.errors || []).length} 错 · ${(DOCTOR.warnings || []).length} 警`}</span>
      </div>
      <div class="panel-pad" style="display:flex;flex-direction:column;gap:10px">
        ${(DOCTOR.warnings || []).length ? `<div class="attempt-err" style="background:var(--warn-bg);color:var(--warn)">${DOCTOR.warnings.map(w => `• ${esc(w)}`).join("<br>")}</div>` : `<div class="muted" style="color:var(--ok)">✓ 4 端 CLI、模型引用、MCP 与技能镜像全部对齐。</div>`}
      </div>
    </div>` : "";

  el.innerHTML = `
    <div class="table-wrapper" tabindex="0" role="region" aria-label="本机 Agent 配置" style="margin-bottom:18px">
      <table class="data-table">
        <thead>
          <tr><th>Agent &amp; 版本指纹</th><th>契约状态</th><th>启用</th><th>并发上限</th><th>专属配置 &amp; 路径覆盖</th></tr>
        </thead>
        <tbody>
          ${AGENTS.map(k => {
            const v = agents[k] || { enabled: true, max_concurrency: 4, binary: "" };
            const cat = CATALOG && CATALOG.agents && CATALOG.agents[k];
            const ver = versions[k];
            const extra = (caps[k] && caps[k].extra_settings) || [];
            return `<tr>
              <th>
                <div><strong>${AGENT_LABELS[k]}</strong> <span class="cell-id">${k}</span></div>
                <div class="muted mono" style="font-size:11px;margin-top:2px">${esc((cat && cat.version) || (ver && ver.version) || "未探测版本")}</div>
              </th>
              <td>
                <span class="pill ${ver ? (ver.contract_ok ? "ok" : "bad") : (cat && cat.available ? "ok" : "")}">${ver ? (ver.contract_ok ? "契约通过" : "协议异常") : (cat && cat.available ? "在线" : "待检")}</span>
                <div class="muted num" style="margin-top:3px">占槽 ${busy[k] || 0}/${v.max_concurrency || 4}</div>
              </td>
              <td>
                <label class="switch"><input type="checkbox" ${v.enabled !== false ? "checked" : ""} onchange="STATE.machine.agents['${k}'].enabled=this.checked" /><span class="switch-track"></span></label>
              </td>
              <td><input type="number" min="1" max="32" style="width:74px" value="${v.max_concurrency || 4}" oninput="STATE.machine.agents['${k}'].max_concurrency=Number(this.value)" /></td>
              <td>
                <div style="display:flex;flex-direction:column;gap:6px">
                  <input type="text" style="width:100%" value="${esc(v.binary || "")}" placeholder="可执行路径覆盖（留空自动发现，新版故障时可指回旧版）" oninput="STATE.machine.agents['${k}'].binary=this.value" />
                  ${extra.map(f => `<div style="display:flex;align-items:center;gap:8px"><span class="muted">${esc(f.label)}</span><input type="text" style="width:180px" value="${esc(v[f.key] ?? f.default ?? "")}" placeholder="${esc(f.placeholder || "")}" oninput="STATE.machine.agents['${k}']['${esc(f.key)}']=this.value" /></div>`).join("")}
                </div>
              </td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>
    </div>
    ${breakerHtml}${guardCfgHtml}${docHtml}`;
}

async function resetBreaker(targetKey) {
  try {
    const res = await api("/api/breakers/reset", { method: "POST", body: JSON.stringify({ target_key: targetKey }) });
    toast(`已解封 ${res.cleared} 条熔断记录`);
    await loadState(STATE.repo_id);
  } catch (e) {
    toast("解封失败: " + e.message);
  }
}

async function checkContracts() {
  try {
    toast("正在运行 4 端 CLI 版本与契约冒烟…");
    const res = await api("/api/agent/check", { method: "POST", body: JSON.stringify({}) });
    STATE.versions = res.versions;
    const bad = Object.entries(res.results || {}).filter(([, r]) => !r.ok).map(([k]) => k);
    toast(bad.length ? `发现协议异常：${bad.join(", ")}` : "4 端 CLI 契约冒烟全部通过");
    render();
  } catch (e) {
    toast("冒烟失败: " + e.message);
  }
}

async function runDoctor() {
  try {
    toast("正在运行 4 端体检…");
    DOCTOR = await api("/api/doctor?repo=" + encodeURIComponent(STATE.repo_id || ""));
    toast(DOCTOR.next_action || "体检完成");
    render();
  } catch (e) {
    toast("体检失败: " + e.message);
  }
}

async function saveMachine() {
  try {
    const res = await api("/api/machine/save", {
      method: "POST",
      body: JSON.stringify({ config: STATE.machine, expected_mtime: STATE.machine_mtime }),
    });
    STATE.machine_mtime = res.machine_mtime;
    toast("已原子写回 ~/.agent-scheduler/config.yaml");
  } catch (e) {
    toast("保存失败: " + e.message);
  }
}

/* ==================== SLIDE-OVER DRAWERS ==================== */
function openDrawer(title, sub, html) {
  const dlg = document.getElementById("drawerDialog");
  document.getElementById("drawerTitle").textContent = title;
  document.getElementById("drawerSub").textContent = sub;
  document.getElementById("drawerBody").innerHTML = html;
  if (!dlg.open) dlg.showModal();
}

async function openTaskDrawer(taskId) {
  const t = getTaskMap()[taskId];
  if (!t) return;
  const tiers = Object.keys((STATE.repo && STATE.repo.tiers) || {});
  const tRuns = (STATE.runs || []).filter(r => r.task_id === taskId).slice(0, 10);
  const m = (STATE.task_meta || {})[taskId] || {};

  const bodyHtml = `
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
      <button type="button" class="btn btn-sm btn-primary" onclick="saveTaskFromDrawer('${esc(taskId)}')">保存此任务设置</button>
      <button type="button" class="btn btn-sm" onclick="triggerTask('${esc(taskId)}')">立即试跑一次</button>
      <div style="flex:1"></div>
      <span class="muted">${m.next_run_utc ? `下次触发：${fmtTime(m.next_run_utc, { withDate: true })}` : "未排期"}</span>
    </div>

    <div class="field-group">
      <label for="edTaskName">中文任务名</label>
      <input id="edTaskName" type="text" value="${esc(t.name || "")}" />
    </div>
    <div class="field-group">
      <label for="edTaskDesc">这个任务具体干什么（人话说明）</label>
      <textarea id="edTaskDesc" rows="3" placeholder="说明它的触发条件、执行内容和产出结果">${esc(t.description || "")}</textarea>
    </div>
    <div class="field-row-2">
      <div class="field-group">
        <label for="edTaskCat">业务分类</label>
        <input id="edTaskCat" type="text" value="${esc(t.category || "")}" placeholder="如：监控雷达 / 线索挖掘" />
      </div>
      <div class="field-group">
        <label for="edTaskTimeout">总超时上限（秒）</label>
        <input id="edTaskTimeout" type="number" min="60" max="7200" value="${t.timeout_seconds || 900}" />
      </div>
    </div>
    <div class="field-row-2">
      <div class="field-group">
        <label for="edTaskTier">主执行档位</label>
        <select id="edTaskTier">
          ${tiers.map(id => `<option value="${esc(id)}" ${t.tier === id ? "selected" : ""}>${esc(id)} · ${esc((STATE.repo.tiers[id] || {}).name || "")}</option>`).join("")}
        </select>
      </div>
      <div class="field-group">
        <label for="edTaskEsc">失败/高优升级档位</label>
        <select id="edTaskEsc">
          <option value="">不自动升级</option>
          ${tiers.map(id => `<option value="${esc(id)}" ${t.escalate_tier === id ? "selected" : ""}>${esc(id)} · ${esc((STATE.repo.tiers[id] || {}).name || "")}</option>`).join("")}
        </select>
      </div>
    </div>
    <div class="field-group">
      <label for="edTaskCron">Cron 调度表达式（时区：${esc(t.timezone || projectTz())}）</label>
      <input id="edTaskCron" type="text" class="mono" value="${esc(t.schedule || "")}" oninput="document.getElementById('cronPreview').textContent=describeCronZh(this.value)" />
      <div id="cronPreview" class="muted">人话翻译：${esc(t.schedule_label || describeCronZh(t.schedule))}</div>
    </div>

    <details class="disclosure" id="promptDetails">
      <summary><span>查看任务提示词 / 执行命令（只读）</span><span class="muted">${esc(m.prompt_ref || m.prompt_kind || "")}</span></summary>
      <pre id="promptContent">加载中…</pre>
    </details>

    <div>
      <div style="font-weight:600;font-size:13px;margin-bottom:8px">最近 10 次运行记录</div>
      <div class="panel" style="margin:0">
        ${tRuns.map(r => {
          const sm = statusMeta(r.status);
          return `<div class="feed-row" style="grid-template-columns:82px minmax(0,1fr) auto" onclick="openRunDrawer('${esc(r.run_id)}')">
            <div class="feed-time">${fmtTime(r.started_at_utc, { withDate: true })}</div>
            <div class="feed-main">
              <div class="feed-head"><span class="pill ${sm.cls}">${sm.label}</span><span class="muted">${esc(r.last_agent || r.tier_used || "")}</span></div>
              <div class="feed-summary">${esc(r.summary || "—")}</div>
            </div>
            <div class="muted num">${fmtDur(r.elapsed_seconds)}</div>
          </div>`;
        }).join("") || `<div class="empty-box" style="padding:14px">暂无历史运行。</div>`}
      </div>
    </div>`;

  openDrawer(t.name || taskId, `${taskId} · 改动仅更新此任务，不会覆盖其他档位`, bodyHtml);

  // Lazy load prompt content on disclosure open
  const det = document.getElementById("promptDetails");
  det.addEventListener("toggle", async () => {
    if (!det.open || det.dataset.loaded) return;
    det.dataset.loaded = "1";
    try {
      const p = await api(`/api/prompt?repo=${encodeURIComponent(STATE.repo_id)}&task=${encodeURIComponent(taskId)}`);
      document.getElementById("promptContent").textContent = p.content || "（无关联提示词或命令）";
    } catch (e) {
      document.getElementById("promptContent").textContent = "读取失败：" + e.message;
    }
  });
}

async function saveTaskFromDrawer(taskId) {
  const changes = {
    name: document.getElementById("edTaskName").value.trim(),
    description: document.getElementById("edTaskDesc").value.trim(),
    category: document.getElementById("edTaskCat").value.trim(),
    timeout_seconds: Number(document.getElementById("edTaskTimeout").value) || 900,
    tier: document.getElementById("edTaskTier").value,
    escalate_tier: document.getElementById("edTaskEsc").value,
    schedule: document.getElementById("edTaskCron").value.trim(),
  };
  try {
    await patchRepo("update_task", { task_id: taskId, changes }, `任务 ${taskId} 已保存回 scheduler.yaml`);
    document.getElementById("drawerDialog").close();
  } catch (e) {
    toast("保存失败: " + e.message);
  }
}

async function openRunDrawer(runId) {
  openDrawer("运行透视", runId, `<div class="empty-box">正在读取步骤与顺位尝试记录…</div>`);
  try {
    const { run } = await api("/api/runs/" + encodeURIComponent(runId));
    const t = getTaskMap()[run.task_id] || {};
    const sm = statusMeta(run.status);
    const renderAttempts = st => {
      const atts = st.attempts || [];
      return atts.map(a => {
        const isOk = a.exit_code === 0;
        return `<div class="attempt-card ${isOk ? "ok" : "bad"}">
          <div class="attempt-top">
            <div>
              <strong>顺位 #${a.seq} · ${AGENT_LABELS[a.agent] || a.agent}</strong>
              <span class="mono" style="margin-left:6px">${esc(a.model)}</span>
              ${a.effort ? `<span class="effort-tag" style="margin-left:4px">${esc(a.effort)}</span>` : ""}
            </div>
            <div style="display:flex;align-items:center;gap:6px">
              <span class="pill ${isOk ? "ok" : "bad"}">${isOk ? (a.error_kind === "recovered_timeout" ? "超时抢救成功" : "成功") : (a.error_kind || `exit ${a.exit_code}`)}</span>
              <span class="muted num">${fmtDur(a.elapsed_seconds)}</span>
            </div>
          </div>
          ${a.raw_error ? `<div class="attempt-err">${esc(a.raw_error)}</div>` : ""}
        </div>`;
      }).join("") || `<div class="muted">（Shell 步骤，无模型顺位尝试）${st.error_summary ? `：${esc(st.error_summary)}` : ""}</div>`;
    };

    const groupedChildren = {};
    const topSteps = [];
    for (const st of (run.steps || [])) {
      const idx = String(st.step_id || "").indexOf(":");
      if (idx > 0 && (st.kind === "parallel" || st.kind === "relay")) {
        const parentId = st.step_id.slice(0, idx);
        (groupedChildren[parentId] = groupedChildren[parentId] || []).push(st);
      } else {
        topSteps.push(st);
      }
    }
    const parentIdsSeen = new Set(topSteps.map(s => s.step_id));
    for (const [pid, kids] of Object.entries(groupedChildren)) {
      if (!parentIdsSeen.has(pid)) {
        const anyFail = kids.some(k => k.status !== "succeeded");
        topSteps.push({ step_id: pid, kind: kids[0].kind, tier_used: kids[0].tier_used, status: anyFail ? "failed" : "running", elapsed_seconds: 0, attempts: [] });
      }
    }

    const stepsHtml = topSteps.map(st => {
      const kids = groupedChildren[st.step_id] || [];
      if (kids.length) {
        const okN = kids.filter(k => k.status === "succeeded").length;
        const hasFail = kids.some(k => k.status !== "succeeded");
        const modeLbl = st.kind === "relay" ? "接力棒次" : "并发分片";
        return `
          <details class="disclosure" ${hasFail ? "open" : ""}>
            <summary>
              <span><strong>步骤：${esc(st.step_id)}</strong> · ${modeLbl} ${okN}/${kids.length} 成功</span>
              <span class="pill ${hasFail ? "bad" : "ok"}">${hasFail ? "有异常（已展开）" : "全部通过"}</span>
            </summary>
            <div style="padding:10px 12px;display:flex;flex-direction:column;gap:10px">
              ${kids.map(k => {
                const ksm = statusMeta(k.status);
                return `<div style="border-left:2px solid var(--border);padding-left:10px">
                  <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px">
                    <span class="mono" style="font-size:12px"><strong>${esc(k.step_id.split(":").slice(1).join(":"))}</strong></span>
                    <div style="display:flex;align-items:center;gap:6px">
                      <span class="pill ${ksm.cls}">${ksm.label}</span>
                      <span class="muted num">${fmtDur(k.elapsed_seconds)}</span>
                    </div>
                  </div>
                  <div style="display:flex;flex-direction:column;gap:6px">${renderAttempts(k)}</div>
                </div>`;
              }).join("")}
            </div>
          </details>`;
      }
      return `
        <div>
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
            <strong>步骤：${esc(st.step_id)}</strong>
            <span class="muted">档位 ${esc(st.tier_used || "shell")} · 耗时 ${fmtDur(st.elapsed_seconds)}</span>
          </div>
          <div style="display:flex;flex-direction:column;gap:8px">${renderAttempts(st)}</div>
        </div>`;
    }).join("");

    const html = `
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <span class="pill ${sm.cls}">${sm.label}</span>
        <span class="muted num">开始：${fmtTime(run.started_at_utc, { withDate: true })}</span>
        <span class="muted num">总耗时：${fmtDur(run.elapsed_seconds)}</span>
        <span class="muted">触发：${esc(run.trigger_kind)}</span>
      </div>
      ${run.summary ? `<div class="panel panel-pad" style="margin:0;font-size:13px">${esc(run.summary)}</div>` : ""}
      ${stepsHtml}
      ${run.output_preview ? `
        <details class="disclosure">
          <summary><span>输出产物 JSON 预览</span><span class="muted mono">${esc(run.output_path || "")}</span></summary>
          <pre>${esc(run.output_preview)}</pre>
        </details>` : ""}
      <details class="disclosure">
        <summary><span>原始记录（调试用）</span><span class="muted">JSON</span></summary>
        <pre>${esc(JSON.stringify(run, null, 2))}</pre>
      </details>`;
    openDrawer(t.name || run.task_id, `${run.run_id} · ${run.task_id}`, html);
  } catch (e) {
    openDrawer("读取失败", runId, `<div class="attempt-err">${esc(e.message)}</div>`);
  }
}

/* ==================== NAVIGATION & EVENTS ==================== */
function switchTab(nextTab) {
  TAB = nextTab;
  if (location.hash !== "#" + TAB) history.replaceState(null, "", "#" + TAB);
  document.querySelectorAll(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.tab === TAB));
  if (TAB === "tiers" && !CATALOG && !MODELS_LOADING) loadModels(false);
  if (TAB === "runs") loadRunsPage(RUN_PAGE);
  render();
}
const initHash = (location.hash || "").replace(/^#/, "");
if (["overview", "tasks", "tiers", "runs", "agents"].includes(initHash)) {
  TAB = initHash;
  document.querySelectorAll(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.tab === TAB));
}

document.querySelectorAll(".nav-item").forEach(b => b.addEventListener("click", () => switchTab(b.dataset.tab)));
document.getElementById("repoSelect").addEventListener("change", e => {
  DIRTY_TIERS.clear();
  TIER_DRAFTS = {};
  loadState(e.target.value);
});
document.getElementById("btnRefreshAll").addEventListener("click", () => loadState(STATE && STATE.repo_id));
document.getElementById("btnReloadAfterConflict").addEventListener("click", () => {
  DIRTY_TIERS.clear();
  TIER_DRAFTS = {};
  document.getElementById("conflictBanner").hidden = true;
  loadState(STATE && STATE.repo_id);
  toast("已重新加载磁盘最新配置");
});
document.getElementById("btnCloseDrawer").addEventListener("click", () => document.getElementById("drawerDialog").close());
document.getElementById("btnCancelAddTier").addEventListener("click", () => document.getElementById("addTierDialog").close());
document.getElementById("addTierForm").addEventListener("submit", async e => {
  e.preventDefault();
  const id = document.getElementById("newTierId").value.trim();
  const name = document.getElementById("newTierName").value.trim();
  const desc = document.getElementById("newTierDesc").value.trim();
  if (!id) return;
  try {
    await patchRepo("update_tier", {
      tier_id: id,
      tier: { name: name || id, description: desc, prompt_hint: "", steps: [] },
    }, `已创建档位 ${id}`);
    document.getElementById("addTierDialog").close();
  } catch (err) {
    toast("创建失败: " + err.message);
  }
});
document.getElementById("btnShutdown").addEventListener("click", async () => {
  clearInterval(POLL_TIMER);
  await api("/api/shutdown", { method: "POST", body: "{}" });
  document.body.innerHTML = `<div style="padding:48px;text-align:center"><h2>控制台服务已安全关闭</h2><p class="muted">可随时在终端运行 <code>agent-scheduler ui</code> 重新打开。</p></div>`;
});

// Light-dismiss fallback for browsers without native dialog closedby="any"
if (!("closedBy" in HTMLDialogElement.prototype)) {
  const dlg = document.getElementById("drawerDialog");
  let downOut = false;
  const outside = e => {
    const r = dlg.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  dlg.addEventListener("pointerdown", e => { downOut = outside(e); });
  dlg.addEventListener("pointerup", e => { if (downOut && outside(e)) dlg.close(); });
}

// Initial load + gentle 5s silent polling for live dashboard
loadState().then(() => {
  if (!CATALOG) loadModels(false);
  POLL_TIMER = setInterval(() => {
    if (!document.hidden && !document.getElementById("drawerDialog").open) {
      loadState(STATE && STATE.repo_id, { silent: true }).catch(() => {});
    }
  }, 5000);
});
