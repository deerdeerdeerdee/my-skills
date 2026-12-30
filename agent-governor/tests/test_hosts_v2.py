"""Offline unit tests for Phase 2 four-host native isomorphism (agy, claude, codex, dsh)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PKG_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PKG_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_governor import (  # noqa: E402
    audit_repo,
    doctor_repo,
    handle_hook,
    inspect_dsh_profiles,
    load_config,
    render_codex_hooks_json,
    resolve_dsh_plugin_dir,
    sync_dsh_plugin,
    sync_host_hooks,
)
from agent_governor.cli import main as cli_main  # noqa: E402
from tests.test_governor_v2 import _make_v2_repo  # noqa: E402


def _setup_mock_dsh_home(home: Path, *, profiles: tuple[str, ...] = ("headless", "web", "desktop"), installed: bool = True) -> None:
    for prof in profiles:
        pdir = home / ".dsh" / "profiles" / prof
        pdir.mkdir(parents=True, exist_ok=True)
        deps = {"dsh-agov-guard": "file:mock"} if installed else {}
        bundles = ["@deepseek-ai/dsh-base", "dsh-agov-guard"] if installed else ["@deepseek-ai/dsh-base"]
        (pdir / "package.json").write_text(
            json.dumps(
                {
                    "name": f"dsh-profile-{prof}",
                    "private": True,
                    "dependencies": deps,
                    "dsh": {"profile": {"bundles": bundles}},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        if installed:
            mod_dir = pdir / "node_modules" / "dsh-agov-guard"
            mod_dir.mkdir(parents=True, exist_ok=True)
            (mod_dir / "package.json").write_text(json.dumps({"name": "dsh-agov-guard", "version": "1.0.0"}), encoding="utf-8")


class TestFourHostIsomorphism(unittest.TestCase):
    def test_four_host_pretooluse_blocks_smtp_and_db_write_and_records_misses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_v2_repo(Path(td), diy_mode="deny")
            cfg = load_config(repo)

            cases = [
                (
                    "agy",
                    {
                        "conversationId": "c-agy",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "python -c \"import smtplib; smtplib.SMTP('x')\""}},
                    },
                    {
                        "conversationId": "c-agy",
                        "toolCall": {"name": "write_file", "args": {"Path": ".soho-state/tmp/hack.py", "Content": "import sqlite3\nsqlite3.connect('outreach.db').execute('UPDATE leads SET x=1')\n"}},
                    },
                ),
                (
                    "claude",
                    {
                        "session_id": "c-claude",
                        "tool_name": "Bash",
                        "tool_input": {"command": "python -c \"import smtplib; smtplib.SMTP('x')\""},
                    },
                    {
                        "session_id": "c-claude",
                        "tool_name": "Write",
                        "tool_input": {"file_path": ".soho-state/tmp/hack.py", "content": "import sqlite3\nsqlite3.connect('outreach.db').execute('DELETE FROM leads')\n"},
                    },
                ),
                (
                    "codex",
                    {
                        "session_id": "c-codex",
                        "cwd": str(repo),
                        "tool_name": "exec_command",
                        "tool_input": {"cmd": "python -c \"import smtplib; smtplib.SMTP('x')\""},
                    },
                    {
                        "session_id": "c-codex",
                        "cwd": str(repo),
                        "tool_name": "apply_patch",
                        "tool_input": "*** Begin Patch\n*** Add File: .soho-state/tmp/hack.py\n+import sqlite3\n+sqlite3.connect('outreach.db').execute('UPDATE leads SET x=1')\n*** End Patch\n",
                    },
                ),
                (
                    "dsh",
                    {
                        "session_id": "c-dsh",
                        "cwd": str(repo),
                        "tool_name": "pwsh",
                        "tool_input": {"command": "python -c \"import smtplib; smtplib.SMTP('x')\""},
                    },
                    {
                        "session_id": "c-dsh",
                        "cwd": str(repo),
                        "tool_name": "str_replace_editor",
                        "tool_input": {
                            "command": "create",
                            "path": ".soho-state/tmp/hack.py",
                            "file_text": "import sqlite3\nsqlite3.connect('outreach.db').execute('INSERT INTO leads VALUES (1)')\n",
                        },
                    },
                ),
            ]

            for host, smtp_payload, db_payload in cases:
                r_smtp = handle_hook(cfg, host=host, event="PreToolUse", payload=smtp_payload, include_global_skills=False)
                r_db = handle_hook(cfg, host=host, event="PreToolUse", payload=db_payload, include_global_skills=False)
                for res in (r_smtp, r_db):
                    if host == "agy":
                        self.assertEqual(res.get("decision"), "deny", f"{host} failed: {res}")
                        self.assertTrue(res.get("reason"))
                    elif host in {"claude", "codex"}:
                        hs = res.get("hookSpecificOutput") or {}
                        self.assertEqual(hs.get("hookEventName"), "PreToolUse", f"{host} failed: {res}")
                        self.assertEqual(hs.get("permissionDecision"), "deny", f"{host} failed: {res}")
                        self.assertTrue(hs.get("permissionDecisionReason"))
                    elif host == "dsh":
                        self.assertEqual(res.get("kind"), "deny", f"{host} failed: {res}")
                        self.assertTrue(res.get("reason"))

            self.assertTrue(cfg.misses_log.is_file())
            rows = [json.loads(ln) for ln in cfg.misses_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            hosts_recorded = {r["host"] for r in rows}
            rules_recorded = {r["rule_id"] for r in rows}
            self.assertEqual(hosts_recorded, {"agy", "claude", "codex", "dsh"})
            self.assertIn("NO_RAW_SMTP", rules_recorded)
            self.assertIn("NO_RAW_DB_WRITE", rules_recorded)
            self.assertEqual(len(rows), 8)

    def test_codex_lifecycle_events_and_hooks_json_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_v2_repo(Path(td), diy_mode="deny")
            (repo / ".agent-governor" / "governor.yaml").write_text(
                (repo / ".agent-governor" / "governor.yaml").read_text(encoding="utf-8")
                + "\nstop_checks:\n  enabled: true\n  max_continuations_per_turn: 1\n  rules:\n"
                + "    - id: SCRIPTS_CHECK\n      changed_path_glob: 'scripts/**/*.py'\n      expect_any_cmd_regex: 'pytest|unittest'\n      reminder: 'Run tests before stopping.'\n",
                encoding="utf-8",
            )
            cfg = load_config(repo)

            # Seed unrelated repo codex hook to verify idempotent merge
            codex_path = repo / ".codex" / "hooks.json"
            codex_path.parent.mkdir(parents=True, exist_ok=True)
            codex_path.write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo custom-stop"}]}]}}),
                encoding="utf-8",
            )

            sync_res = sync_host_hooks(cfg, write_agy=True, write_claude=True, write_codex=True)
            self.assertTrue(sync_res["ok"])
            self.assertTrue(codex_path.is_file())
            raw_bytes = codex_path.read_bytes()
            self.assertNotIn(b"\r", raw_bytes, ".codex/hooks.json must use LF line endings")
            raw_text = raw_bytes.decode("utf-8")
            self.assertIsNone(re.search(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)", raw_text))

            parsed = json.loads(raw_text)
            for ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
                self.assertIn(ev, parsed["hooks"])
                agov_handlers = [
                    h
                    for g in parsed["hooks"][ev]
                    for h in (g.get("hooks") or [])
                    if "agov hook codex" in str(h.get("command") or "")
                ]
                self.assertEqual(len(agov_handlers), 1, f"Expected exactly 1 agov handler for {ev}")
                self.assertEqual(agov_handlers[0]["command"], f"agov hook codex {ev}")
                self.assertEqual(agov_handlers[0]["commandWindows"], f"agov hook codex {ev}")
            # Preserved custom hook and idempotent on second sync
            self.assertEqual(len(parsed["hooks"]["Stop"]), 2)
            sync_host_hooks(cfg, write_agy=True, write_claude=True, write_codex=True)
            parsed2 = json.loads(codex_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed, parsed2)

            # Codex SessionStart / UserPromptSubmit / PostToolUse / Stop
            ss = handle_hook(cfg, host="codex", event="SessionStart", payload={"session_id": "cx1", "cwd": str(repo)}, include_global_skills=False)
            self.assertEqual(ss["hookSpecificOutput"]["hookEventName"], "SessionStart")
            self.assertIn("agov find", ss["hookSpecificOutput"]["additionalContext"])

            ups = handle_hook(
                cfg,
                host="codex",
                event="UserPromptSubmit",
                payload={"session_id": "cx1", "cwd": str(repo), "prompt": "老张水单发来了，安排货代放货"},
                include_global_skills=False,
            )
            self.assertEqual(ups["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn("order_release", ups["hookSpecificOutput"]["additionalContext"])

            # Codex PostToolUse edits a script -> Stop should block with reminder
            handle_hook(
                cfg,
                host="codex",
                event="PostToolUse",
                payload={"session_id": "cx1", "cwd": str(repo), "tool_name": "Write", "tool_input": {"file_path": "scripts/mailer.py", "content": "X = 1\n"}},
                include_global_skills=False,
            )
            st = handle_hook(cfg, host="codex", event="Stop", payload={"session_id": "cx1", "cwd": str(repo), "stop_hook_active": False}, include_global_skills=False)
            self.assertEqual(st.get("decision"), "block")
            self.assertIn("Run tests", st.get("reason", ""))

            # Audit reports zero .codex/hooks.json errors on portable file, and catches user paths if injected
            ar = audit_repo(cfg, check_routing_eval=False, include_global_skills=False)
            self.assertFalse(any(".codex/hooks.json" in e for e in ar["errors"]), ar["errors"])
            codex_path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "C:\\Users\\alice\\bin\\x"}]}]}}), encoding="utf-8")
            ar_bad = audit_repo(cfg, check_routing_eval=False, include_global_skills=False)
            self.assertTrue(any(".codex/hooks.json" in e for e in ar_bad["errors"]), ar_bad["errors"])

    def test_agov_init_adds_codex_to_gitignore_and_renders_three_hook_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".git").mkdir()
            rc = cli_main(["init", "--repo", str(repo), "--id", "fresh-proj", "--no-global-skills", "--json"])
            self.assertEqual(rc, 0)
            gi = (repo / ".gitignore").read_text(encoding="utf-8")
            self.assertIn(".agent-governor/state/", gi)
            self.assertIn(".codex/", gi)
            self.assertTrue((repo / ".agents" / "hooks.json").is_file())
            self.assertTrue((repo / ".claude" / "settings.json").is_file())
            self.assertTrue((repo / ".codex" / "hooks.json").is_file())

    def test_doctor_checks_all_four_hosts_with_isolated_home_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = _make_v2_repo(base / "repo")
            fake_home = base / "home"
            _setup_mock_dsh_home(fake_home, installed=True)

            # Mirror project skills into .claude/skills so parity is clean
            shutil.copytree(repo / ".agents" / "skills", repo / ".claude" / "skills")
            cfg = load_config(repo)
            sync_host_hooks(cfg, write_agy=True, write_claude=True, write_codex=True)

            with mock.patch("agent_governor.audit._resolve_binary", return_value="/mock/bin/tool"):
                rep = doctor_repo(cfg, home_dir=fake_home)
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(rep["hooks"], {"agy": True, "claude": True, "codex": True, "dsh": True})
            self.assertEqual(rep["issues"], [])

            # Remove one DSH profile registration -> dsh becomes False
            (fake_home / ".dsh" / "profiles" / "desktop" / "package.json").write_text(
                json.dumps({"name": "dsh-profile-desktop", "dependencies": {}, "dsh": {"profile": {"bundles": []}}}),
                encoding="utf-8",
            )
            with mock.patch("agent_governor.audit._resolve_binary", return_value="/mock/bin/tool"):
                rep2 = doctor_repo(cfg, home_dir=fake_home)
            self.assertFalse(rep2["ok"])
            self.assertFalse(rep2["hooks"]["dsh"])
            self.assertTrue(any("desktop" in issue for issue in rep2["issues"]))

    def test_dsh_plugin_purity_and_sync_dsh_dry_run(self) -> None:
        pdir = resolve_dsh_plugin_dir()
        pkg = json.loads((pdir / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["name"], "dsh-agov-guard")
        self.assertFalse(pkg.get("dependencies"), "DSH plugin must have zero third-party dependencies")
        self.assertEqual(pkg["dsh"]["bundle"]["patch"], "./cordis.patch.yml")

        banned = re.compile(r"\b(?:foreign[-_]trade|pengbridge|spacemail|1688|outreach_state)\b", re.IGNORECASE)
        user_path = re.compile(r"(?:C:\\Users\\|/Users/|/home/)", re.IGNORECASE)
        for fp in pdir.rglob("*"):
            if fp.is_file():
                txt = fp.read_text(encoding="utf-8")
                self.assertIsNone(banned.search(txt), f"Banned project word in {fp}")
                self.assertIsNone(user_path.search(txt), f"Hardcoded user path in {fp}")

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            res = sync_dsh_plugin(home_dir=fake_home, dsh_bin="/mock/dsh", dry_run=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(res["results"]), 3)
            for item in res["results"]:
                self.assertEqual(item["cmd"][1:5], ["plugin", "--profile", item["profile"], "add"])

    def test_dsh_cordis_plugin_runtime_isolation_and_enforcement_via_node(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available")

        plugin_entry = (resolve_dsh_plugin_dir() / "host" / "dist" / "index.js").resolve().as_uri()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ungov = base / "normal-software-app"
            (ungov / ".git").mkdir(parents=True)
            (ungov / "src").mkdir(parents=True)
            gov = _make_v2_repo(base / "governed-repo", diy_mode="deny")

            driver = base / "run_dsh_test.mjs"
            driver.write_text(
                f"""
import {{ performance }} from 'node:perf_hooks';
import assert from 'node:assert/strict';
import {{ apply, name, inject, clearRepoCache }} from {json.dumps(plugin_entry)};

assert.equal(name, 'dsh-agov-guard');
assert.deepEqual(inject, ['tools', 'systemPrompt']);

function makeMockCtx(cwdMap) {{
  const listeners = new Map();
  const sections = [];
  const logs = [];
  const ctx = {{
    tools: {{}},
    systemPrompt: {{
      section(def) {{ sections.push(def); return () => {{}}; }},
    }},
    logger: {{
      info(m) {{ logs.push(['info', m]); }},
      warn(m) {{ logs.push(['warn', m]); }},
    }},
    get(svc) {{
      if (svc === 'workingDirectory') {{
        return {{ get(session) {{ return cwdMap.get(session); }} }};
      }}
      return undefined;
    }},
    on(ev, fn) {{
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
      return () => {{}};
    }},
    effect(fn) {{ fn(); }},
  }};
  return {{ ctx, listeners, sections, logs }};
}}

// 1) UNGOVERNED REPO: 0 blocks, 0 injections, 0 subprocesses, < 5ms
let ungovSubprocessCalls = 0;
const ungovSession = {{ id: 's-ungov' }};
const ungovAgent = {{ id: 'a-ungov', session: ungovSession }};
const cwdMap = new Map([[ungovSession, {json.dumps(str(ungov / 'src'))}]]);
const mock1 = makeMockCtx(cwdMap);
await apply(mock1.ctx, {{
  invoker: () => {{ ungovSubprocessCalls += 1; return {{ kind: 'deny', reason: 'should never run' }}; }},
  syncInvoker: () => {{ ungovSubprocessCalls += 1; return {{ additionalContext: 'should never run' }}; }},
}});

clearRepoCache();
const preExec1 = mock1.listeners.get('tools/pre-execute')[0];
const postExec1 = mock1.listeners.get('tools/post-execute')[0];
const preStep1 = mock1.listeners.get('agent/pre-step')[0];
const briefSec1 = mock1.sections[0];

// Warm cache once, then measure 50 iterations
const t0 = performance.now();
for (let i = 0; i < 50; i += 1) {{
  const d = await preExec1(
    {{ name: 'pwsh', arguments: {{ command: "python -c 'import smtplib; smtplib.SMTP(1)'" }}, agent: ungovAgent }},
    async () => ({{ kind: 'allow' }})
  );
  assert.equal(d.kind, 'allow');
  const ps = await preStep1(
    {{ agent: ungovAgent, turn: i + 1, signal: {{ aborted: false }} }},
    async () => ({{ kind: 'enter', messages: [{{ id: 'u' + i, role: 'user', content: 'hello', source: {{ kind: 'user' }} }}] }})
  );
  assert.equal(ps.messages.length, 1);
  assert.equal(briefSec1.text({{ agent: ungovAgent }}), '');
  const pe = await postExec1(
    {{ name: 'pwsh', arguments: {{ command: 'echo hi' }}, agent: ungovAgent }},
    {{ isError: false }},
    async () => ({{ kind: 'accept' }})
  );
  assert.equal(pe.additionalContexts, undefined);
}}
const avgMs = (performance.now() - t0) / 50;
assert.equal(ungovSubprocessCalls, 0, 'Ungoverned repo must spawn 0 subprocesses');
assert.ok(avgMs < 5.0, `Expected < 5ms per full hook cycle in ungoverned repo, got ${{avgMs}}ms`);

// 2) GOVERNED REPO: real Python `agent_governor.cli` bridge
const govSession = {{ id: 's-gov' }};
const govAgent = {{ id: 'a-gov', session: govSession }};
cwdMap.set(govSession, {json.dumps(str(gov))});
const mock2 = makeMockCtx(cwdMap);
const agovCmd = [{json.dumps(sys.executable)}, '-m', 'agent_governor.cli'];
const childEnv = {{ ...process.env, PYTHONPATH: {json.dumps(str(SRC_DIR))} }};
await apply(mock2.ctx, {{ agovBin: agovCmd, env: childEnv, timeoutMs: 8000 }});

const preExec2 = mock2.listeners.get('tools/pre-execute')[0];
const postExec2 = mock2.listeners.get('tools/post-execute')[0];
const preStep2 = mock2.listeners.get('agent/pre-step')[0];
const briefSec2 = mock2.sections[0];

// 2a) System prompt brief
const briefText = briefSec2.text({{ agent: govAgent }});
assert.ok(briefText.includes('agov find'), 'Expected SessionStart brief inside governed repo');

// 2b) agent/pre-step intent routing with colloquial alias
const stepDec = await preStep2(
  {{ agent: govAgent, turn: 1, signal: {{ aborted: false }} }},
  async () => ({{ kind: 'enter', messages: [{{ id: 'msg-1', role: 'user', content: '客户水单发来了，安排货代放货', source: {{ kind: 'user' }} }}] }})
);
assert.equal(stepDec.messages.length, 2, 'Expected routed system-reminder message');
assert.ok(stepDec.messages[1].content[0].text.includes('order_release'));

// 2c) tools/pre-execute blocks raw SMTP
const denySmtp = await preExec2(
  {{ name: 'pwsh', arguments: {{ command: "python -c 'import smtplib; smtplib.SMTP(1)'" }}, agent: govAgent }},
  async () => ({{ kind: 'allow' }})
);
assert.equal(denySmtp.kind, 'deny');
assert.ok(denySmtp.reason.includes('mailer.py'));

// 2d) tools/pre-execute DIY guard blocks writing temp script before agov find
const denyDiy = await preExec2(
  {{ name: 'str_replace_editor', arguments: {{ command: 'create', path: '.soho-state/tmp/send_mail_helper.py', file_text: '# send email helper\\nprint(1)\\n' }}, agent: govAgent }},
  async () => ({{ kind: 'allow' }})
);
assert.equal(denyDiy.kind, 'deny');
assert.ok(denyDiy.reason.includes('DIY_REQUIRES_AGOV_FIND'));

// 2e) tools/post-execute observes `agov find` + `scripts/mailer.py` -> records usage & unlocks DIY
await postExec2(
  {{ name: 'pwsh', arguments: {{ command: 'agov find "发邮件" --repo . --json' }}, agent: govAgent }},
  {{ isError: false }},
  async () => ({{ kind: 'accept' }})
);
await postExec2(
  {{ name: 'pwsh', arguments: {{ command: 'uv run scripts/mailer.py send --json' }}, agent: govAgent }},
  {{ isError: false }},
  async () => ({{ kind: 'accept' }})
);

// After agov find, writing to ephemeral subdir is allowed
const allowEph = await preExec2(
  {{ name: 'str_replace_editor', arguments: {{ command: 'create', path: '.soho-state/tmp/ephemeral/ok_script.py', file_text: 'print(42)\\n' }}, agent: govAgent }},
  async () => ({{ kind: 'allow' }})
);
assert.equal(allowEph.kind, 'allow');

console.log(JSON.stringify({{ ok: true, ungovAvgMs: Number(avgMs.toFixed(4)) }}));
""",
                encoding="utf-8",
            )

            proc = subprocess.run(
                [node_bin, str(driver)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                timeout=30,
                env=dict(os.environ),
            )
            self.assertEqual(proc.returncode, 0, f"Node DSH test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            res = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(res["ok"])
            self.assertLess(res["ungovAvgMs"], 5.0)

            # Verify governed repo telemetry files recorded DSH host events
            cfg = load_config(gov)
            misses = [json.loads(ln) for ln in cfg.misses_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            usage = [json.loads(ln) for ln in cfg.usage_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(any(m["host"] == "dsh" and m["rule_id"] == "NO_RAW_SMTP" for m in misses))
            self.assertTrue(any(m["host"] == "dsh" and m["rule_id"] == "DIY_REQUIRES_AGOV_FIND" for m in misses))
            self.assertTrue(any(u["host"] == "dsh" and u["capability_id"] == "script:mailer" for u in usage))
            # Ungoverned repo must have zero governor artifacts created
            self.assertFalse((ungov / ".agent-governor").exists())


if __name__ == "__main__":
    unittest.main()
