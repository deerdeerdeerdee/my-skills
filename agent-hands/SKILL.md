---
name: agent-hands
description: >-
  Route browser, desktop GUI, and human-gate actions across 5 vendor-agnostic
  capability slots (`cap:web-public-batch`, `cap:web-trusted-warm`,
  `cap:web-account-im`, `cap:desktop-active-assist`, `cap:human-gate-ondemand`)
  using machine-local `~/.agent-hands/config.json`, Chrome profile allowlists,
  zero-dependency soft probing, and detached warm-window launch. Use when
  choosing a browser/profile/driver, launching an on-demand verification window,
  diagnosing missing browser/MCP setup on a new machine, or adapting a repo to
  capability-based routing. Do NOT use for static web search/scraping (use
  `agent-web-gateway`), B2B email enrichment (use `agent-contact-gateway`),
  video transcription (use `video2agent-cli`), or cron scheduling (use
  `multi-agent-scheduler`).
---

# Agent Hands — Browser & Desktop Capability Router

`agent-hands` (alias: `ahands`) is a zero-dependency Python stdlib router that keeps business repositories free of hardcoded browser names, workspace IDs, or machine paths. Every host (`agy`, `dsh`, `codex`, `claude`) reads the same machine-local `~/.agent-hands/config.json` and degrades gracefully when optional drivers are absent.

## 5 Capability Slots (Interactive vs. Headless)

| Capability | Purpose | Interactive Mode | Headless / Scheduled Mode | Guardrail |
| --- | --- | --- | --- | --- |
| `cap:web-public-batch` | Public JS directories, Maps sweeps, simple web forms, site QA | `agent-browser` + real system Chrome (`--executable-path`) | Same (stateless, no profile) | Avoid Chrome-for-Testing on Turnstile/hCaptcha; never claim account locks |
| `cap:web-trusted-warm` | Turnstile/hCaptcha-heavy sites, strict anti-bot portals | `agent-hands open-warm` (allowlisted Chrome profile) + `cua-driver` by exact `(pid, window_id)` | Default: `cap:web-public-batch` -> queue on-demand. Opt-in (`set-warm-policy --allow-headless-readonly`): Tier-3 read-only fallback after `agent-browser` + `gw_fetch` both fail, under `resource:warm-chrome` lease, closing ONLY the newly created `window_id` | Never touch forbidden profiles; never run logged-in writes in `Default`; auto-close temp window on completion or real CAPTCHA |
| `cap:web-account-im` | Persistent logged-in accounts & IM (1688, WA, LinkedIn/IG/FB, mail) | Configured provider (`ego-lite` or dedicated `chrome-profile`) | Same (serialized) | Hold `resource:account-im`; never mix public forms or sweep CAPTCHAs here; when provider is `ego-lite` and live JS/Node API syntax is needed, run `ego-browser skill` directly |
| `cap:desktop-active-assist` | User explicitly asks to operate their active window or native desktop app | `cua-driver` bound strictly to unique `(pid, window_id)` | **Denied (`allowed: false`)** | Never guess profiles/windows; headless jobs may never grab focus |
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

## Safety & Degradation Rules

- **Zero hard dependencies**: Missing `ego-browser`, `cua-driver`, or `agent-browser` never crashes routing; run `agent-hands doctor --json` for OS-specific install commands.
- **Strict profile allowlist**: `open-warm` permits only profiles listed in `warm_profiles.allowed` and rejects any profile in `warm_profiles.forbidden`.
- **Zero Chrome remote-debugging popups (`uia_no_cdp` vs. `isolated_named`)**:
  - When reading an allowlisted everyday `Default` warm Chrome window opened by `open-warm`, use Windows UIA (`page(get_text/query_dom)` + `get_window_state` + `click(element_token)` for cookie banners/tabs) and **do NOT call `browser_prepare(existing_profile)` CDP attach** — this avoids Chrome 136+'s native "Allow remote debugging?" dialog and 30-min idle expiry completely.
  - When complex CDP-level `browser_click`/`browser_type` automation with persistent cookies is truly required, launch a reusable driver-owned profile via `browser_prepare(allow_launch=True, profile={"mode":"isolated_named","name":"agent-hands-warm"})` (separate `--user-data-dir`, zero Chrome remote-debugging popup, never touches everyday `Default` profile).
- **Auto-dismiss routine banners (NEVER escalate as human gates)**: Cookie/GDPR consent banners (`Accept all`, `Allow all`, `Agree`, `Alle akzeptieren`, `Tout accepter`, `すべて同意`, Google `consent.google.com`), region/currency popups, and newsletter overlays are NOT anti-bot challenges — click accept/close automatically and continue.
- **Never bypass genuine security gates**: Stop only at genuine password login, 2FA, QR scan, payment, or interactive CAPTCHA/Turnstile/slider prompts and hand off cleanly (closing the temp window first in unattended runs).
- **No repo pollution**: Never commit `~/.agent-hands/config.json`, Chrome cookies, or local executable paths into project repositories.

## Migration & New-Project Setup

Load [migration-and-setup.md](references/migration-and-setup.md) when migrating to a new machine (Windows/macOS/Linux), mounting `cua-driver` across hosts, adding `agent-hands` to a new repo, or updating global agent rules.
