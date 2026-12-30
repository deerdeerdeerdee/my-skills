# Agent Hands v2.1 Phase 1 (Session H1 + H2) Baseline & Capability Report

> Sampled on Windows 11 host (`2026-12-30T10:15Z`, Beijing `18:15`), strictly inside isolated worktree `feat/agent-hands-v2-h1-h2` + isolated `AHANDS_HOME` (zero modification to global `agent-hands 0.2.0`, `~/.agent-hands/`, or four-host configs).

## 1. Real-Machine Ego Lite Memory Attribution Baseline

### 1.1 Host Virtual Commit & Browser Comparison

| Metric | Host Snapshot (`18:15` BJT) | `ego.exe` (Uptime ~2.4d, since `12-28 00:57Z`) | `chrome.exe` (Uptime ~6.2d, since `12-24 06:13Z`) |
| --- | ---: | ---: | ---: |
| System `CommitLimit` / `CommitUsed` | `65.514 GiB` / `54.827–56.535 GiB` (`83.7%–86.3%`) | — | — |
| System `CommitFree` (`GlobalMemoryStatusEx`) | **`8.979–10.686 GiB`** (Green `>= 6.0 GiB`) | — | — |
| Physical RAM Total / Avail | `31.458 GiB` / `4.56–5.22 GiB` | — | — |
| Process Count | — | **34** | 23 |
| **Total Private Commit** | — | **`11,034.8–11,050.0 MB` (`10.79 GiB`)** | `4,337.11 MB` (`4.24 GiB`) |
| Total Working Set (Resident RAM) | — | `2,151.0–2,973.8 MB` (**~73–80% paged out**) | `3,651.83 MB` |
| Total OS Handles | — | **23,142** | 12,812 |

### 1.2 `ego.exe` Breakdown by Process Role

| Process Role | Count | Private Commit (MB) | Share of Ego Commit | Working Set (MB) | Attribution & Root Cause |
| --- | ---: | ---: | ---: | ---: | --- |
| `renderer_tab` | **25** | **8,950.35** | **81.0%** | 2,242.17 | Only 2 spaces (6 visible top-level tabs: Space 0 x3, Space 1 x3: `1688旺旺聊天`, `1688-买家工作台`, `Kate Tregillus - Apollo`); remaining ~19 renderers are cross-origin subframes, BFCache/service workers, and leaked orphan tabs from historical external timeouts. |
| `utility:ego.mojom.nodeservice` | 1 | **780.21** | **7.1%** | 112.71 | Built-in Node.js runtime hosting `ego-browser nodejs -e` evals (`PID 34552`, alive since `12-28 01:05Z`). Retains ESM module cache & V8 heap across days of 5-minute polling! |
| `gpu-process` | 1 | **702.07** | **6.4%** | 164.92 | Long-lived GPU compositor (`PID 67168`, 1,336 handles). |
| `browser_main` | 1 | 323.01 | 2.9% | 237.37 | Main browser coordinator (`PID 51916`, 3,135 handles). |
| `renderer_extension` | 1 | 154.93 | 1.4% | 142.91 | Extension background worker. |
| Other utilities (`video_capture`, `network`, `storage`, `audio`, `crashpad`) | 5 | 139.47 | 1.3% | 73.70 | Normal Chromium baseline services. |

### 1.3 Top 8 `ego.exe` Heavyweight Processes

| PID | Role | Private Commit (MB) | Working Set (MB) | Handles | Created (UTC) | Observation |
| --- | --- | ---: | ---: | ---: | --- | --- |
| `18656` | `renderer_tab` | **1,830.19** | 156.59 | 827 | `2026-12-29T08:04:50Z` | Same `#1` offender cited in design doc (was 2.56 GB earlier); 91% paged out to pagefile. |
| `34296` | `renderer_tab` | **1,111.23** | 518.00 | 1,489 | `2026-12-28T15:33:46Z` | High active WS + 1,489 handles (resident heavy IM/web SPA). |
| `72228` | `renderer_tab` | **1,041.30** | 393.70 | 1,033 | `2026-12-30T05:47:21Z` | Reached > 1 GiB Private Commit within < 4.5 hours. |
| `37800` | `renderer_tab` | 817.14 | 159.93 | 765 | `2026-12-28T01:05:07Z` | Long-lived since Ego startup. |
| `50344` | `renderer_tab` | 808.36 | 71.41 | 1,140 | `2026-12-28T10:23:08Z` | 91% paged out, high handle retention. |
| `34552` | `utility:ego.mojom.nodeservice` | 780.21 | 112.71 | 672 | `2026-12-28T01:05:04Z` | Persistent Node eval runtime; grows slightly with repeated `nodejs -e` probes. |
| `67168` | `gpu-process` | 702.07 | 164.92 | 1,336 | `2026-12-29T11:02:20Z` | GPU compositor. |
| `25812` | `renderer_tab` | 686.49 | 198.02 | 577 | `2026-12-29T09:05:34Z` | Long-lived SPA renderer. |

### 1.4 Multi-Sample Ego IPC Latency & Memory Drift (3 Consecutive Read-Only Samples)

| Sample | System `CommitFree` (GiB) | `ego.exe` Private (MB) | `ego.exe` WS (MB) | `listTaskSpaces()` IPC (ms) | CLI Wall Time (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | `8.996` | `11,034.81` | `2,151.04` | `1` | `173.50` |
| 2 | `9.018` | `11,036.03` | `2,155.33` | `1` | `196.17` |
| 3 | `8.979` | `11,043.65` | `2,154.43` | `1` | `198.06` |

### 1.5 Recommended `CommitFree` Parameters & Safe Refresh Whitelist Policy

- **`CommitFree` Admission Watermarks (Confirmed)**:
  - **Green (`>= 6.0 GiB`)**: Normal on-demand headless & warm-window launches.
  - **Yellow (`2.0–6.0 GiB`)**: Reap `orphan_pending_reap` ephemeral resources first; serialize headless Chromium launches (max 1 concurrent).
  - **Red (`< 2.0 GiB`)**: Hard-reject new Chromium processes (`deferred_low_commit`); degrade `anonymous` reads to `web-gateway` HTTP.
- **Safe Refresh Whitelist (Zero Blind Reload Policy)**:
  - **NEVER auto-reload**: `1688` (`air.1688.com` / `work.1688.com`, cold reload risks `/punish` slider), any page with unsent draft text, or `Space 0` user tabs.
  - **Primary memory relief**: Replace 5-minute blind `ego-browser nodejs` polling (which keeps `nodeservice` + SPAs permanently awake) with `events_bus.py` (`4.57 ms` SQLite online backup, `0` Ego wakeups) + out-of-band `managed_resources` ephemeral tab reaping; issue a non-blocking diagnostic advisory when `ego.exe` Private Commit exceeds `8.0 GiB` or `nodeservice > 600 MB` so the owner can soft-restart Ego at leisure.

---

## 2. Shadow `wpndatabase.db` Zero-Lock-Conflict Comparison

Live host `wpndatabase.db` (`151` rows across `11` handlers including `egolite`, `Antigravity`, `magpie`, `Codex`, etc.) tested in the same time window:

| Dimension | Shadow `events_bus.py` (`sqlite_uri_ro_backup`) | Legacy `win_notify_watch.py` (`shutil.copy2`) |
| --- | --- | --- |
| Live 20x Stress Latency (avg / p95) | **`4.57 ms` / `5.53 ms`** | `11.45 ms` (2.5x slower) |
| Live 10x CLI Shadow Stress (`AHANDS_HOME=<tmp>`) | **10/10 OK, `0` lock errors** | N/A |
| Synthetic Windows `-shm` Byte-Range Lock (`msvcrt.LK_NBLCK`) | **`0` lock errors** (captures event via SQLite online backup) | Triggers OS `[WinError 33]` on raw copy |
| Temp Files Left / Written per Poll | **`0`** (pure `:memory:` backup) | 3 files (`db`, `-wal`, `-shm`) per scan |
| Full-History Business Notification Parity (`432000m`, 151 rows) | `0` actionable (`egolite` `www.instagram.com` generic noise filtered; `web.telegram.org` excluded) | `0` actionable (100% parity) |
| Persist-Then-ACK & Multi-Consumer Replay | Verified (lost ACK replays identically; independent consumers isolated) | Single-consumer watermark advances before project durability |
| Reboot / Truncation / Poll-Gap Detection | Verified (`os_reboot_detected`, `wpndatabase_reset_or_recreated`, `poll_interval_exceeded`) | Not supported |

---

## 3. Local Driver Version & Capability Matrix (H1/H2 Verified Record)

| Driver | Installed Version | Transport | Named Session Isolation | Explicit Teardown Mechanism | Triple-Verify Capable (Identity + Recipient + Draft SHA-256) | Current Graduation Status |
| --- | --- | --- | :---: | --- | :---: | --- |
| `ego-browser` | `ego-browser 0.6.6.28` | Local IPC (`nodejs -e`) | Yes | `--session ahands-g<N>` + Win32 JobObject + `managed_resources` temp-tab close | Yes | H1 unit-verified; H3 live WhatsApp pilot pending |
| `cua-driver` | `cua-driver 0.87.0` | Stdio MCP + CLI (UIA + isolated CDP) | Yes | Exact `(pid, window_id)` binding + isolated named profile | Yes | Read-only & prefill verified; unattended write requires channel verifier |
| `agent-browser` | `agent-browser 0.45.1` | Stateless CLI + system Chrome | Yes | Stateless `--session ahands-g<N>` + JobObject | No | `anonymous` public batch only (zero private cookies) |
| `system-chrome` | `159.0.8154.113` | Native executable | Yes | `managed_resources` HWND ledger + `WM_CLOSE` verified | No | Managed HWNDs only (unmanaged personal windows hard-blocked) |
| `system-edge` | `159.0.4402.78` | Native executable | Yes | `managed_resources` HWND ledger + `WM_CLOSE` verified | No | Managed HWNDs only |
