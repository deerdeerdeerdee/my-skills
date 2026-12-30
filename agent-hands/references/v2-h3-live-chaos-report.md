# Agent Hands v2.1 Phase 2 (Session H3) Live Chaos Verification & Driver Capability Report

> **Executed**: `2026-12-30T18:52–19:05` Beijing (`10:52–11:05Z`) on live Windows 11 host  
> **Isolation**: Strictly inside `AHANDS_HOME=~/.agent-hands-canary/` and worktree `feat/agent-hands-v2-h1-h2` (zero modifications to global `agent-hands 0.2.0`, `~/.agent-hands/`, four-host configs, or real buyer records)  
> **Independent Pilot Target**: WhatsApp Business `+86 130 3285 9610` (`Jack Peng Sourcing`, `last-wid-md="8613032859610:4@c.us"`) → **Message Yourself (`@jackpengjj1 (自己)`)** (zero external buyer disturbance)  
> **Container Pair**: `Ego Lite Space 1` (`ego-browser 0.6.6.28`) ↔ `Chrome Default` bottom-Z-order managed window (`open-warm --background`, `Chrome 159.0.8154.113`)

---

## 1. H3 Acceptance Checklist Summary (All Passed Live)

| # | H3 Verification Item | Live Evidence & Key Metrics | Verdict |
| --- | --- | --- | :---: |
| **0** | **Notification Bus + First End-to-End WhatsApp Reply Chain** | `events_bus` read-only `wpndatabase.db` poll + `Persist-Then-ACK` (`gap_detected=false`) → `agov` Class A receipt (`rcpt_h3_*`) → `hands_acquire(surface:ego:space1)` → live DOM triple-verify → `hands_commit` (`act_64279a20cbe9`) → **1** confirmed double-blue-tick bubble (`matched_bubbles=1`) + `+300s` cooldown + canary project ledger write → temp tab closed (`tabs_before=12`, `tabs_after=12`) | **PASS** |
| **1a** | **Wrong Logged-In Account Interception** | Expected `+1 555 000 9999` vs live `last-wid-md` `8613032859610` → rejected `wrong_account_identity`, `state=not_performed`, `dispatched_click=False` | **PASS** |
| **1b** | **Unlogged-in / QR Screen Interception** | QR/unlogged DOM check → rejected `not_logged_in_or_qr_required`, `state=not_performed`, `dispatched_click=False` | **PASS** |
| **1c** | **Same-Window Same-Domain Recipient Switch Interception** | Live `web.whatsapp.com` prefill on `@jackpengjj1 (自己)` then safe `Escape` away from chat (header cleared, zero touch on any real buyer) → rejected `recipient_anchor_mismatch`, `state=not_performed`, `dispatched_click=False` | **PASS** |
| **1d** | **Same-Window Same-Domain Post-Approval Draft Tamper Interception** | Approved `USD 62/set` tampered to `USD 26/set` in live WhatsApp Web composer box → SHA-256 mismatch rejected `draft_content_tampered`, `state=not_performed`, `dispatched_click=False` (screenshot verified) | **PASS** |
| **1e** | **`PreToolUse` Anti-Bypass Guard** | Direct `ego-browser` send click & `cua-driver` `Enter` without `commit_token` both returned `decision=block` (`total_forbidden_clicks=0`); valid `commit_token` allowed | **PASS** |
| **2A-B1** | **Crash Right After Real Send Click → `unknown` → Read-Only Reconcile → `confirmed`** | `act_229e3b8013c0` (`ft:h3-pilot:wa:crash2a:323eed`): real send fired then `ConnectionAbortedError` raised 1ms later → `state=unknown`; blind retry hard-blocked (`blocked_requires_reconcile`, `0` clicks); fresh read-only ticket ran `reconcile_readonly` on live WhatsApp → found **exactly 1** outgoing bubble (`reconcile.png` visually verified) → healed `unknown -> reconciling -> confirmed` (**total clicks = 1, bubbles = 1**) | **PASS** |
| **2A-B2** | **Unconfirmed `unknown` (No Positive Bubble) → `unresolved` (No Auto-Resend)** | Ghost action with 0 outgoing bubbles on live WhatsApp reconcile → moved to `unresolved`, `requires_human_review=True` with evidence bundle (never auto-retried); cleared via explicit `force_mark_not_performed` | **PASS** |
| **2B** | **Hands Already `confirmed`, Project Crashed Before Ledger Write** | Simulated missing row in `pilot_outreach.db`; retried `hands_commit` with same `idempotency_key` → Hands short-circuited (`already_confirmed=True`, `dispatched_click=False`) returning original `act_229e3b8013c0` → project backfilled ledger with **0 extra clicks** | **PASS** |
| **3A** | **Shared Browser Stop-Hand Fencing (`draining_fencing`) & Out-of-Band Tab Reap** | Spawned real slow Ego worker (`PID 66936`) inside real Win32 `WindowsJobObject` (`Local\AgentHands_surface_ego_space1_g22_9439fc`) with registered ephemeral tab (`res_f98227a85f22`) → new task triggered takeover → `TerminateJobObject` killed tree (`job_active_remaining=0`, `old_worker_alive=False`) → out-of-band reaped ephemeral tab (`closed_verified=True`) → 2.5s live `quiesce_probe` passed (`quiescent=True`, `tab_count=12 -> 12`) → granted `gen=23`; late `gen=22` commit blocked (`ticket_not_active`) | **PASS** |
| **3B** | **Desktop `explicit_assist` Mouse-Takeover Stop-Dispatch & Unmanaged Window Guard** | Launched isolated Tkinter test window (`hwnd=41813638`, registered in `managed_resources`) → Step 1 dispatched cleanly while stationary → real Win32 `SendInput` mouse move (`delta=104px`, `GetLastInputInfo` tick `536673890->536692687`) immediately halted Step 2 (`human_mouse_takeover_detected`) → managed test window closed & verified; closing unmanaged personal Chrome `hwnd=5835806` raised `PermissionError` (**100% blocked**) | **PASS** |
| **4A** | **Container Cutover & Rollback (`Ego Space 1 ↔ Chrome Default`)** | Launched bottom-Z-order Chrome `Default` (`open-warm --background`, `hwnd=38274152`) → `draining_for_switch` blocked new writes (`account_cutover_draining_for_switch`) → wrong target identity rejected (`target_identity_mismatch`) → verified cutover preserved `action_journal` idempotency across containers (`already_confirmed=True`, `0` clicks) → rolled back cleanly to Ego Space 1 → closed ONLY managed Chrome `hwnd=38274152` (`closed_verified=True`) | **PASS** |
| **4B** | **Emergency Rollback to Unmodified v1 with Active `unknown` (`pending_reconcile`)** | Tested against **unmodified production `scripts/run-multichannel.py` `evaluate_queue()`** with a QA-passing WhatsApp draft: naive `status="pending_reconcile"` alone leaked (`eligible=1`!), whereas hardened `mark_queue_item_pending_reconcile()` (sets `status="pending_reconcile"` + strips/archives `approved_by`/`approved_at` into `v2_prev_approved_*`) caused unmodified v1 to hard-block (`status="blocked"`, `eligible=0`, blocker: `未见老板批复标记（approved_by / approved_at），禁止执行`); cutover also blocked while `unknown` existed (`inflight_actions_not_drained`) | **PASS** |

---

## 2. Three High-Value Real-Machine Discoveries Caught During H3 (Prevented H4 Prod Bugs)

1. **Ego Lite Narrow-Viewport Send Button Clipping**:
   - At Ego Lite's real desktop split width (`innerWidth=706px`), WhatsApp Web's right-edge green Send button renders at `x=710.4` (clipped past viewport right edge). A raw coordinate click silently missed, leaving the draft unsent — which `CommitGate` accurately caught as `unknown` instead of false-confirming.
   - **Fix baked into `whatsapp_ego_adapter.py`**: Check `inViewport` bounds (`4 < x < innerWidth - 4`); if clipped, focus `#main footer div[contenteditable="true"]` and press native `Enter`.
2. **2026 WhatsApp Web Outgoing Bubble DOM Shift**:
   - Legacy selectors `div.message-out` / `[data-id^="true_"]` no longer match 2026 WhatsApp Web outgoing messages.
   - **Fix baked into `whatsapp_ego_adapter.py`**: Detect outgoing rows via `#main [role="row"]` containing `span[aria-label="你："]` / `span[aria-label="You:"]` / `[data-testid="tail-out"]` / `[data-icon*="dblcheck"]` / `[data-icon*="msg-check"]` / `[data-icon*="msg-time"]` (plus legacy fallback) and capture `data-id` + `[data-pre-plain-text]`.
3. **Unmodified v1 Rollback Double-Send Trap in `scripts/run-multichannel.py`**:
   - Production v1 `evaluate_queue()` computes `approved_ok = bool(approved_by and approved_at) or status == "approved"`, and `NON_EXECUTABLE_STATUSES` does not include `pending_reconcile`. Setting only `status = "pending_reconcile"` still evaluated as `eligible: 1` under unmodified v1!
   - **Fix baked into `commit_gate.py` (`mark_queue_item_pending_reconcile`)**: Atomically sets `status = "pending_reconcile"` **AND strips/archives `approved_by` & `approved_at`** into `v2_prev_approved_*`, guaranteeing 100% double-send immunity even on emergency rollback to unmodified v1 (with clean restore via `restore_queue_item_after_human_not_performed` only after explicit human `force_mark_not_performed`).

---

## 3. Updated Local Driver Version & Capability Matrix (Post-H3 Live Verification)

| Driver | Version | Transport | Named Session & JobObject Fencing | Triple-Verify (Identity + Recipient + Draft SHA-256) | Post-H3 Graduation Status |
| --- | --- | --- | :---: | :---: | --- |
| `ego-browser` | `0.6.6.28` | Local IPC (`nodejs -e`) | **Live-Verified** (`--session ahands-g<N>` + Win32 `JobObject` + out-of-band temp-tab reap + 2.5s quiesce probe) | **Live-Verified on `web.whatsapp.com`** (`last-wid-md` + `#main header` + composer SHA-256 + narrow-viewport `Enter` fallback + 2026 outgoing bubble verification) | **`WhatsApp` Graduated for H4 Unattended Pilot**; other channels (`1688`/`FB`/`IG`/`LinkedIn`) remain observe + prefill + human/guarded submit until channel verifiers graduate |
| `cua-driver` | `0.87.0` | Stdio MCP + CLI (UIA + isolated CDP) | Verified (exact `(pid, window_id)` binding + `ExplicitAssistTakeoverGuard` live Win32 mouse/input halt) | Capable (needs per-channel verifier for unattended write) | Read-only + prefill + `explicit_assist` (with mouse-takeover halt) verified |
| `agent-browser` | `0.45.1` | Stateless CLI + system Chrome | Verified (`--session ahands-g<N>` + JobObject) | N/A | `anonymous` public batch only (zero private cookies) |
| `system-chrome` | `159.0.8154.113` | Native executable (`open-warm --background`) | **Live-Verified** (`managed_resources` HWND ledger + `WM_CLOSE` verify; unmanaged personal HWND `100%` blocked) | N/A | Managed HWNDs only (bottom-Z-order background warm windows verified) |
| `system-edge` | `159.0.4402.78` | Native executable | Verified (`managed_resources` HWND ledger) | N/A | Managed HWNDs only |

---

## 4. Evidence Artifacts (Stored in Isolated `~/.agent-hands-canary/evidence/`)

- Part 1 Live WhatsApp E2E, Tamper & Dual-Disconnect Report: `h3_part1_report_323eed.json`
- Part 2 Live Fencing, Mouse-Takeover, Cutover & v1 Rollback Report: `h3_part2_report_5d650f.json`
- Visual Proof Screenshots: `e2e_verify_323eed_pre.png`, `e2e_send_323eed_post.png`, `d1c_switch_323eed_pre.png`, `d1d_tamper_323eed_pre.png`, `d2a_pre_323eed_pre.png`, `d2a_rec_323eed_reconcile.png`, `d2b2_rec_323eed_reconcile.png`
