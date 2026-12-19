# Agent Hands — Migration, New-Machine Setup & New-Project Reuse

This reference covers two paths: bootstrapping a **new machine** from scratch and reusing `agent-hands` in a **new repository**, plus a ready-to-paste global agent rule snippet.

---

## Path A: Migrating to a New Machine (Windows / macOS / Linux)

Do **not** copy `~/.agent-hands/config.json` from an old machine. Browser paths and Chrome profile directories differ per host—always install and run `agent-hands init` on the target machine.

### L0 — Required Baseline

1. Install Python `>=3.12` via `uv`, then install `agent-hands` in its own isolated `uv tool` environment:
   ```bash
   uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-hands"
   ```
2. Install system Google Chrome (avoid relying solely on Chrome-for-Testing for Turnstile/hCaptcha sites):
   - **Windows**: `winget install --id Google.Chrome -e`
   - **macOS**: `brew install --cask google-chrome`
   - **Linux**: install `google-chrome-stable` or `chromium` via your package manager
3. Install the companion skill across agent hosts:
   ```bash
   npx --yes skills add deerdeerdeerdee/my-skills --skill agent-hands -g -a antigravity claude-code --copy -y
   ```
   Copy the installed `agent-hands` folder to `~/.agents/skills/agent-hands` if your host reads `~/.agents/skills/`.
4. Initialize machine-local config (only explicitly allowlisted Chrome profiles may be opened by `open-warm`):
   ```bash
   agent-hands init --allow-profile Default --json
   ```
   Pass `--account-im-provider chrome-profile --im-chrome-profile <profile-dir>` if you do not install Ego Lite on the new machine.

### L1 — Recommended Drivers

1. Stateless headless CLI (`cap:web-public-batch`):
   ```bash
   npm install -g agent-browser
   ```
   Always invoke public batch tasks with `--executable-path <system-chrome>` so real browser binaries are used.
2. Desktop & exact-window Chrome automation (`cap:web-trusted-warm`, `cap:desktop-active-assist`):
   - Mount `cua-driver` stdio MCP in each agent host (`["cua-driver", "mcp", "--grant", "existing-profile"]`).
   - Run `agent-hands doctor --json` to verify which hosts (`antigravity`, `codex`, `claude`, `dsh`) already have `cua-driver` mounted.

### L2 — Optional Persistent Account/IM Container

- **Option 1 (`ego-lite`)**: Install Ego Lite and set `--account-im-provider ego-lite` during `init`. Keep it strictly for persistent logged-in accounts and IM.
- **Option 2 (`chrome-profile`)**: Create a dedicated Chrome profile for work accounts and set `--account-im-provider chrome-profile --im-chrome-profile "<dir>"`.

### Verification Checklist (New Machine)

```bash
agent-hands doctor --json
agent-hands profiles --json
agent-hands route --cap cap:web-trusted-warm --mode interactive --json
agent-hands route --cap cap:desktop-active-assist --mode headless --json   # must report allowed: false
agent-hands open-warm --profile Default --urls "https://example.com" --dry-run --json
```

### What Never Enters Git

- `~/.agent-hands/config.json` and `~/.agent-hands/tmp/`
- Chrome `User Data/`, cookies, login tokens, and exported browser states
- Hardcoded machine paths inside project scripts or skills

---

## Path B: Reusing in a New Project (15-Line `AGENTS.md` Template)

Paste and adapt this block inside any new repository's `AGENTS.md` so the repo depends only on `cap:*` slots rather than specific browser vendors:

```markdown
## Browser & Desktop Routing (`agent-hands`)

- Never hardcode browser brands, workspace IDs, or local executable paths in repo scripts or prompts.
- Resolve runtime adapters via `agent-hands route --cap <slot> --mode <interactive|headless> --json`:
  - `cap:web-public-batch`: unauthenticated public pages, directories, and simple forms (stateless system browser).
  - `cap:web-trusted-warm`: anti-bot/Turnstile pages in interactive sessions (allowlisted warm Chrome profile).
  - `cap:web-account-im`: persistent logged-in accounts & IM (serialized under `resource:account-im`; no public forms).
  - `cap:desktop-active-assist`: user-requested active window or native app control (strictly forbidden in headless jobs).
  - `cap:human-gate-ondemand`: login, 2FA, QR, or real CAPTCHA (`queue-only` in headless; detached warm window on demand).
- Run `agent-hands doctor --json` when onboarding a new machine; stop cleanly at genuine human security gates.
```

---

## Ready-to-Paste Global Rule Snippet (`user_global`)

Replace hardcoded "default to Ego Lite Space 1" wording in your global agent rules with:

```markdown
## Browser & Desktop Tools (`agent-hands`)

- Resolve browser and desktop execution through the 5 `agent-hands` capability slots and machine-local `~/.agent-hands/config.json` (`agent-hands probe --json` / `agent-hands route --cap <slot> --mode <interactive|headless> --json`), never by hardcoding one browser brand in business repos.
- `cap:web-public-batch`: prefer stateless `agent-browser --executable-path <system Chrome>` (avoid Chrome-for-Testing on Turnstile/hCaptcha).
- `cap:web-trusted-warm` & `cap:human-gate-ondemand`: in interactive sessions, launch a detached window in an allowlisted warm Chrome profile via `agent-hands open-warm --profile <allowed> --urls ...` (never touch `forbidden` profiles; never use idle-auto-closing isolated windows for human waits). In headless/scheduled runs, never pop foreground windows or leave overnight zombie verification tabs—reroute CAPTCHA-gated forms to verified direct email or write a clean on-demand queue item.
- `cap:web-account-im`: use the configured account/IM container (`ego-lite` or dedicated `chrome-profile`) strictly serialized under `resource:account-im`; never mix public forms or sweep CAPTCHAs into it.
- `cap:desktop-active-assist`: only when the user explicitly requests operating an active window or desktop app; bind strictly by unique `(pid, window_id)` via `cua-driver` (`denied` in headless runs).
- Stop at genuine password, 2FA, QR scan, payment, or interactive CAPTCHA prompts without bypassing them.
```
