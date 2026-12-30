---
name: agent-hands
description: >-
  Top-level router for browser, desktop GUI, and human-gate actions across 6
  capability slots (`cap:web-public-batch`, `cap:web-trusted-warm`,
  `cap:web-account-im`, `cap:desktop-background-observe`,
  `cap:desktop-active-assist`, `cap:human-gate-ondemand`) via
  `~/.agent-hands/config.json`, Chrome profile allowlists, soft probing, and
  detached warm windows. Browser split: `chrome-devtools-plugin` for
  frontend/network/LCP/cookie/a11y debugging; `agent-browser` for `localhost` QA
  and stateless public-web automation (`cap:web-public-batch`); `ego-browser`
  only for user-logged-in sessions/personal context (`cap:web-account-im`). Use
  when choosing a browser/profile/driver, launching a warm window, diagnosing
  host setup, or adopting capability routing. Do NOT use for static web
  search/scraping (use `agent-web-gateway`), B2B email enrichment (use
  `agent-contact-gateway`), video OCR/transcription (use `video2agent-cli`), or
  cron jobs (use `multi-agent-scheduler`).
---

# Agent Hands — Browser & Desktop Capability Router

`agent-hands` (alias: `ahands`) is a zero-dependency Python stdlib router that keeps business repositories free of hardcoded browser names, workspace IDs, or machine paths. Every host (`agy`, `dsh`, `codex`, `claude`) reads the same machine-local `~/.agent-hands/config.json` and degrades gracefully when optional drivers are absent.

## 6 Capability Slots (Interactive vs. Headless)

| Capability | Purpose | Interactive Mode | Headless / Scheduled Mode | Guardrail |
| --- | --- | --- | --- | --- |
| `cap:web-public-batch` | `localhost` web-app QA, public JS directories, Maps sweeps, unauthenticated web forms | `agent-browser` + real system Chrome (`--executable-path`) | Same (stateless, no profile) | Avoid Chrome-for-Testing on Turnstile/hCaptcha; never claim account locks |
| `cap:web-trusted-warm` | Turnstile/hCaptcha-heavy sites, strict anti-bot portals, bottom-Z-order logged-in `Default` Chrome window | `agent-hands open-warm` (allowlisted Chrome profile) + host Computer-Use MCP bound by exact `(pid, window_id)` | Opt-in (`allow_headless_readonly_fallback: true`): launch allowlisted Chrome window pushed to `HWND_BOTTOM` (`open-warm --background`), operate strictly in background-only UIA mode (`allow_foreground: false`), close ONLY `new_window_ids` | Never touch forbidden profiles; never steal foreground focus in headless runs; auto-close temp window on completion or real CAPTCHA |
| `cap:web-account-im` | Persistent logged-in accounts & IM (B2B portals, IM, social accounts, webmail) | Configured provider (`ego-lite` or dedicated `chrome-profile`, fallback `cap:web-trusted-warm`) | Same (serialized, agents may freely open/restore tabs and close only own temp tabs) | Hold `resource:account-im`; never mix public forms or sweep CAPTCHAs here; when provider is `ego-lite` and live JS/Node API syntax is needed, run `ego-browser skill` directly |
| `cap:desktop-background-observe` | Non-focus-stealing background Computer Use (UIA tree reads, background Chrome windows, visible desktop IM windows) | Host-mounted Computer-Use MCP bound by exact `(pid, window_id)` (`background_only: true`, `allow_foreground: false`) | **Allowed (`background_only: true`, `allow_foreground: false`)** | Never switch to foreground input or steal the user's mouse; if a control refuses background delivery, stop cleanly or fall back to browser |
| `cap:desktop-active-assist` | User explicitly asks to operate their active foreground window or native desktop app | Host-mounted Computer-Use / Desktop GUI MCP bound strictly by unique `(pid, window_id)` | **Denied (`allowed: false`)** | Never guess profiles/windows; headless jobs may never grab foreground focus |
| `cap:human-gate-ondemand` | Genuine login, QR scan, 2FA, or interactive CAPTCHA | On-demand detached warm Chrome window (`<= max_tabs`), never auto-closes on idle | `queue-only` (`keep_tabs_on_block: false`) | Never leave overnight zombie verification tabs in shared spaces |

## Core CLI Commands (all support `--json`)

```bash
# 1. Detect local browsers/profiles and write ~/.agent-hands/config.json
agent-hands init --allow-profile Default --json

# 2. Read-only L0/L1/L2 environment audit across all 4 agent hosts + install hints
agent-hands doctor --json

# 3. Fast runtime probe (browsers, CLI tools, profiles)
agent-hands probe --json

# 4. Resolve primary provider, executable, lock scope, and fallback chain
agent-hands route --cap cap:web-trusted-warm --mode interactive --json
agent-hands route --cap cap:desktop-active-assist --mode headless --json

# 5. Read-only Chrome profile listing with allowlist policy labels
agent-hands profiles --json

# 6. Launch a detached warm Chrome window (escapes Job Object on Windows; rejects forbidden profiles)
agent-hands open-warm --profile Default --urls "https://example.com" --json
agent-hands open-warm --profile Default --background --urls "https://example.com" --json  # push to HWND_BOTTOM + restore foreground + return new_window_ids
agent-hands open-warm --profile Default --urls "https://example.com" --dry-run --json

# 7. Close ONLY the exact newly created Chromium window_id (never touches user's sibling windows)
agent-hands close-window --window-id 123456 --json

# 8. Opt-in Tier-3 read-only warm Chrome fallback in scheduled runs (all-day, auto-close, serialized lease)
agent-hands set-warm-policy --allow-headless-readonly --auto-close --lock-scope resource:warm-chrome --json
```

## Driver-Agnostic Computer-Use Contract (Decoupled from Internal Tool Names)

Never hardcode driver-specific MCP tool names (e.g., individual legacy names vs. packed `apps`/`computer` names) inside business prompts or skills — Computer-Use drivers evolve rapidly and may be swapped across machines. Instead, follow `route.operation_contract` and map these **5 abstract primitives** to whichever Computer-Use / Desktop GUI MCP is currently mounted on the host (inspecting its live MCP tool schema or built-in guide at runtime):

1. **Exact Window Binding (`window_binding: exact_pid_window_id_only`)**: Use the window-enumeration primitive (or `open-warm --background`'s returned `new_window_ids`) to lock ONLY the exact target `(pid, window_id)`. Never touch sibling user windows.
2. **OS Accessibility / UIA Read (`read_mode: os_accessibility_uia_first`, `cdp_attach_everyday_profile: false`)**: When reading an allowlisted everyday `Default` warm Chrome window opened by `open-warm`, use the driver's OS accessibility/UIA text, DOM-link, and semantic-tree read primitives — **do NOT attach CDP remote debugging to the everyday `Default` profile** (avoids Chrome 136+'s native "Allow remote debugging?" dialog and 30-min idle expiry).
3. **Background-First Semantic Actions (`input_delivery: background_first_escalate_foreground_only_on_refusal`)**: Dismiss routine banners and interact with controls via semantic element handles/refs in background mode first; escalate a single action to foreground only if the driver explicitly refuses background delivery.
4. **Isolated Persistent CDP Lane (`cdp_isolated_profile_mode: persistent_named_isolated`)**: Only when complex CDP capabilities (Shadow DOM, virtual scroll, network capture, silent file upload, nested cross-origin iframes) are genuinely needed, launch a separate persistent named isolated profile (`isolated_named_profile`, e.g., `agent-hands-warm`) via the host Computer-Use driver — persistent cookies, zero Chrome remote-debugging popup, never touches everyday `Default`.
5. **Deterministic Window Cleanup (`window_cleanup: close_only_new_window_id_via_agent_hands`)**: Close ONLY the newly created `window_id` via `agent-hands close-window --window-id <new_id>` (pure OS API, zero driver coupling).

## Safety & Degradation Rules

- **Zero hard dependencies**: Missing `ego-browser`, `cua-driver`, or `agent-browser` never crashes routing; run `agent-hands doctor --json` for OS-specific install commands.
- **Strict profile allowlist**: `open-warm` permits only profiles listed in `warm_profiles.allowed` and rejects any profile in `warm_profiles.forbidden`.
- **Auto-dismiss routine banners (NEVER escalate as human gates)**: Cookie/GDPR consent banners (`Accept all`, `Allow all`, `Agree`, `Alle akzeptieren`, `Tout accepter`, `すべて同意`, Google `consent.google.com`), region/currency popups, and newsletter overlays are NOT anti-bot challenges — click accept/close automatically and continue.
- **Never bypass genuine security gates**: Stop only at genuine password login, 2FA, QR scan, payment, or interactive CAPTCHA/Turnstile/slider prompts and hand off cleanly (closing the temp window first in unattended runs).
- **No repo pollution**: Never commit `~/.agent-hands/config.json`, Chrome cookies, or local executable paths into project repositories.

## Migration & New-Project Setup

Load [migration-and-setup.md](references/migration-and-setup.md) when migrating to a new machine (Windows/macOS/Linux), mounting `cua-driver` across hosts, adding `agent-hands` to a new repo, or updating global agent rules.
