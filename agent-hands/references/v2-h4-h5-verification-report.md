# Agent Hands v2.1 Phase 3 (Session H4 + H5) Verification & Cutover Readiness Report

> **Executed**: `2026-12-30` Beijing (`20:05–20:26`) on live Windows 11 host  
> **Isolation**: Strictly inside isolated git worktrees (`my-skills`: `feat/agent-hands-v2-h1-h2`, `foreign-trade`: `feat/v3.3-h4-h5-hands-integration`). Zero modifications to global `agent-hands 0.2.0`, `~/.agent-hands/`, live 4-host configs, or local `main`/`master` branches pending owner cutover confirmation.

---

## 1. Four-Host 0-Token Non-UI Context Benchmark (Live CLI Measurements)

Standard non-UI work packets (`quote_engine` pure EXW/FOB arithmetic & `cold_redteam` cold-email blind review) executed live across all 4 agent hosts (`dsh`, `codex`, `claude`, `agy`) with `allowed_mcps=()` comparing baseline vs `agent-hands` + `cua-driver` configured and stripped:

| Host | Model & Effort | `quote_engine` Base → Stripped (`Δ`) | `cold_redteam` Base → Stripped (`Δ`) | Headless MCP Strip / Lazy Mechanism | Verdict |
| --- | --- | ---: | ---: | --- | :---: |
| **DSH** | `group/deepseek-v4.1-flash` (`low`) | `17,995 → 17,995` (**`0`**) | `18,009 → 18,009` (**`0`**) | `--patch` disables `mcp-agent-hands` & `mcp-cua-driver`; interactive uses `@yilinxiao/dsh-mcp-lazy` | **PASS** |
| **Codex** | `group/gpt-6.2-sol` (`low`) | `10,869` (`0` MCPs; prompt diff `+12` exact match vs base `19,340→19,352`) | `10,881` (`0` MCPs; `Δ <= 0`) | Isolated `CODEX_HOME` with `[mcp_servers.agent-hands]` stripped via `-c mcp_servers.<name>.enabled=false` | **PASS** |
| **Claude Code** | `group/claude-sonnet-5-5[1m]` (`low`) | `40,453` (`system.init.mcp_servers=[]`) | `40,485` (`system.init.mcp_servers=[]`) | `--strict-mcp-config` mounts `{}`; `agent-hands` & `cua-driver` 100% absent from `system.init.mcp_servers` | **PASS** |
| **Antigravity** | `gemini-4-neon-low` | `23,184 → 23,184` (**`0`**) | `23,190 → 23,184` (**`-6`**) | Native Lazy MCP (schemas not expanded in prompt; full 5-tool schema `1,676 B` / **`419 tokens <= 600`**) | **PASS** |

- **Lazy MCP Schema Budget**: `5` tools (`hands_acquire`, `hands_pulse`, `hands_commit`, `hands_release`, `hands_events`) = **`1,676 bytes` / `419 tokens`** (budget `<= 600 tokens`).
- **`PreToolUse` Anti-Bypass Guard**: Live verified (`decision="block"` on direct `cua-driver` `Enter`/send click on write-protected surface; `decision="allow"` on `hands_commit`).
- **Four-Host `sync-hosts` Idempotency & Rollback**: Verified in isolated synthetic home across `agy` / `claude` / `codex` / `dsh` (`headless`/`web`/`desktop`) + repo `PreToolUse` hooks; 2nd run changes `0` files; `restore` reverts all 4 hosts cleanly while preserving `state.db`.

---

## 2. Foreign-Trade Worktree `ctx.hands` Integration & `ARCH-007` AST Seal

- **IoC Facade**: Added `scripts/runtime/hands_service.py` (`HandsService` + `FakeHandsBackend`) wired into `RuntimeContext.hands` (`ctx.hands`) with **29 live production AST call sites** verified by `arch_ast_guard.py`.
- **Parent-Child Ticket Delegation**: `scripts/ego_guard.py` delegates child tickets from `AHANDS_TICKET` / `parent_ticket_id` without deadlocking or releasing the parent's lease; `scripts/gateway/browser_and_social.py` & `scripts/gateway/multichannel_tasks.py` run the 3-step sandwich (`acquire_surface` → pass `AHANDS_TICKET` → `finally: release_ticket`).
- **First Graduated WhatsApp Reply Chain & `pending_reconcile` v1 Rollback Guard**: `dispatch_whatsapp_item_via_hands()` + `run-multichannel.py` (`pending_reconcile` in `NON_EXECUTABLE_STATUSES` + strips/archives `approved_by`/`approved_at` before commit click; crash into `unknown` stays blocked under unmodified v1 `evaluate_queue` and heals via read-only reconcile with `0` extra clicks).
- **Decoupled Channel Cooldowns Back-to-Queue**: `multichannel_tasks.py` checks `ctx.hands.check_cooldown()` before acquiring the browser lock and limits each cooldown-governed channel to 1 item per micro-session (abolishing `300s/600s` sleeps inside the lock).
- **Lock-Free `Persist-Then-ACK` Notifications**: `win_notify_watch.py` routes via `ctx.hands.poll_events()` / `ack_events()` (and pure SQLite `:memory:` online backup fallback, zero `shutil.copy2`), surfacing `gap_detected` to `im_watch_tasks.py`.
- **`ARCH-007` Static AST Seal**: `scripts/alignment/arch_ast_guard.py` enforces **0 violations across 128 production Python scripts** against raw `smtplib`, hardcoded browser paths (`Citro Labs` / `ego.exe` / `chrome.exe` / `msedge.exe`), `shutil.copy` on `wpndatabase.db`, and hardcoded legacy `"resource:space1"` (while keeping `ARCH-001..009` 100% green).

---

## 3. Independent Second-Project Reuse Verification (H5)

Verified via both automated fault suite (`test_second_project_cross_repo_reuse_and_isolated_event_cursors`) and standalone CLI smoke (`second-project-demo` in an isolated temp repo with shared `AHANDS_HOME`):
- `route --identity anonymous --effect read --mode unattended` → `agent-browser` / `surface:headless:anonymous`
- `lease acquire` / `release` → succeeded concurrently alongside `foreign-trade`
- `events poll` / `ack` → independent consumer cursor (`1` polled → ACK → `0` remaining) with zero coupling to `foreign-trade`.

---

## 4. V1 Backup & Controlled 5-Minute Tick-Gap Cutover Readiness

- **Read-Only v1 Backup Created**: `~/.agent-hands-v1-backup-20261230/` (7/7 host & v1 config files backed up with SHA-256 `manifest.json` + `cutover_meta.json`: `agent-hands 0.2.0`, `my-skills` `c90becc`, `foreign-trade` `4d04bae`).
- **Cutover & Rollback Orchestrator**: `agent-hands/scripts/cutover_v2.py` (`--mode backup | preflight | cutover | rollback`).
  - `preflight`: `ready_for_cutover = true` (`0` active `work_leases`, `0` claimed queue items, `0` active `surface_leases`).
  - `cutover` (`--dry-run`): verified all planned steps (local `git merge --ff-only`, `uv tool install --reinstall --no-cache`, `sync-hosts --all`, 3-target global skill copy, `git_push: FORBIDDEN`).
  - `rollback` (`--dry-run`): verified SHA-256 restore of all 7 backed-up files while preserving `state.db` & `pending_reconcile` double-send locks.
