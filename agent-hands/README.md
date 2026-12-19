# `agent-hands`

Zero-dependency cross-agent browser and desktop capability router (`agent-hands` / `ahands`).

Keeps business repositories decoupled from specific browser vendors (`ego-lite`, Chrome, `agent-browser`, `cua-driver`) by routing 5 standard `cap:*` capability slots through machine-local `~/.agent-hands/config.json` with soft probing and graceful degradation.

## Install (Isolated `uv tool` Venv)

```bash
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-hands"
```

Local editable/reinstall:

```bash
uv tool install --reinstall --no-cache ./agent-hands
```

## Quick Commands

```bash
agent-hands init --allow-profile Default --json
agent-hands doctor --json
agent-hands probe --json
agent-hands profiles --json
agent-hands route --cap cap:web-trusted-warm --mode interactive --json
agent-hands open-warm --profile Default --urls "https://example.com" --dry-run --json
```

See [SKILL.md](./SKILL.md) and [references/migration-and-setup.md](./references/migration-and-setup.md) for the full capability matrix, new-machine migration, and new-project templates.
