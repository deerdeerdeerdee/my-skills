---
name: agent-hands
description: >-
  Cross-agent stateful UI, browser, desktop GUI, and notification kernel v2.1
  (`agent-hands` / `ahands`) providing identity-based routing (`anonymous`,
  `account:platform:ref`, `user_daily`, `desktop_app:target`), fenced surface
  leases with Win32 JobObject stop-hand cleanup, atomic `hands_commit` write
  gate (`dispatching`-first + `unknown` read-only reconcile), decoupled channel
  cooldowns, `CommitFree` memory watermarks, lock-free `Persist-Then-ACK` OS
  notification bus, and 5-tool Lazy MCP (<= 600 tokens). Browser split:
  `chrome-devtools-plugin` for frontend/LCP/a11y debugging; `agent-browser` for
  stateless public pages; `ego-browser` only for bound logged-in accounts. Use
  when acquiring UI leases, routing browsers/profiles, guarding external sends,
  polling OS notifications, or syncing 4-host configs (`agy`/`claude`/`codex`/
  `dsh`). Do NOT use for static scraping (use `agent-web-gateway`), B2B email
  enrichment (use `agent-contact-gateway`), or cron jobs (use
  `multi-agent-scheduler`).
---

# Agent Hands v2.1 — Stateful UI, Lease Fencing & Notification Kernel

`agent-hands` (alias: `ahands`) is a zero-dependency Python stdlib kernel backed by `~/.agent-hands/state.db` (SQLite WAL; override via `AHANDS_HOME`). Business repos declare `identity + effect + mode` — never hardcoded browser names, workspace IDs, or machine paths.

## 1. Identity Routing Matrix (`effect`: `read | prefill | write`, `mode`: `unattended | interactive | explicit_assist`)

| Identity | `interactive` / `explicit_assist` | `unattended` (Scheduled Headless) | Guardrail |
| --- | --- | --- | --- |
| `anonymous` | `agent-browser` + real Chrome (stateless, no profile) | Same | Zero private cookies; `CommitFree < 2 GiB` degrades to `web-gateway` HTTP |
| `account:<platform>:<ref>` | Bound container (`ego-lite` work space or verified profile) | Graduated channels only (e.g. `whatsapp` with triple-verify); others observe + prefill | Atomic `hands_commit` (`dispatching` before click); never sleep cooldowns inside surface lock |
| `user_daily` | `Chrome Default` bottom-Z managed window + UIA | Read-only fallback only if opt-in; writes denied | Close ONLY `managed_resources` HWNDs; never touch unmanaged user windows |
| `desktop_app:<target>` | `cua-driver` locked to `(pid, window_id)` | Background UIA read only (`allow_foreground: false`) | `explicit_assist` halts immediately on human mouse/input takeover |

## 2. Core CLI & Lazy MCP (`<= 600` Tokens)

```bash
# Environment & routing
ahands init --allow-profile Default --json
ahands doctor --json                                        # L0/L1/L2 + CommitFree + 4-host MCP audit
ahands route --identity account:whatsapp:main --effect write --mode unattended --json

# Fenced surface leases & delegated parent-child tickets (solves deadlock & premature release)
ahands lease acquire --surface surface:ego:work --project-id myproj --effect write --json
ahands lease delegate --parent-ticket <tk> --effect write --json
ahands lease pulse --ticket-id <tk> --ttl 300 --json
ahands lease release --ticket-id <tk> --json                # kills worker tree + reaps temp tabs

# Decoupled cooldowns, commit gate inspection & PreToolUse anti-bypass hook
ahands cooldown check --account account:whatsapp:main --json
ahands commit status --idempotency-key <key> --json
ahands commit resolve --idempotency-key <key> --decision force_mark_not_performed --json
ahands hook pre-tool-use --tool-name <tool> --ticket-id <tk> --json

# Lock-free OS/browser notification bus (Persist-Then-ACK + gap_detected)
ahands events poll --consumer myproj --json
ahands events ack --consumer myproj <event_id...> --json

# Warm window management (managed_resources ledger enforced by default; --allow-unmanaged opt-in only)
ahands open-warm --profile Default --background --urls "https://example.com" --json
ahands close-window --window-id <hwnd> --json

# Four-host Lazy MCP sync, v1 backup & rollback
ahands backup --backup-dir ~/.agent-hands-v1-backup --json
ahands sync-hosts --all --dry-run --json
ahands mcp                                                  # 5-tool stdio Lazy MCP server
```

## 3. Five Hard Safety Invariants

1. **Stop-Hand Fencing (`draining_fencing`)**: Expired leases or dead PIDs never hand off directly; old worker trees are killed via Win32 JobObject, ephemeral tabs reaped & verified closed, and quiesce-probed before incrementing `generation` (failure enters `quarantined`).
2. **Atomic Write Gate (`hands_commit`)**: Persists `dispatching` + pre-snapshot before firing the final send click; post-click crash enters `unknown` (never auto-retried — read-only reconcile to `confirmed` or human `unresolved`).
3. **Rollback Double-Send Immunity**: Queue items entering `dispatching`/`unknown` transition to `pending_reconcile` with v1 approval markers archived so emergency rollback cannot double-send.
4. **Unmanaged Window Protection**: `close-window` enforces `managed_resources` by default (hard-blocking any personal Chrome HWND unless `--allow-unmanaged` is explicitly passed).
5. **Zero Non-UI Context Bloat**: Headless non-UI tasks strip `agent-hands` & `cua-driver` MCP (`0` token delta); interactive hosts use native Lazy MCP (`<= 600` tokens).

## References

- Migration & multi-host setup: [migration-and-setup.md](references/migration-and-setup.md)
- Phase 1–3 verification reports: [v2-h1-h2-baseline-report.md](references/v2-h1-h2-baseline-report.md) · [v2-h3-live-chaos-report.md](references/v2-h3-live-chaos-report.md) · [v2-h4-h5-verification-report.md](references/v2-h4-h5-verification-report.md)
