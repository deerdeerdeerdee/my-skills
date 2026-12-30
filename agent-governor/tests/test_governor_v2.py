"""Offline unit tests for agent-governor v2 capabilities (multiline/file guards, DIY gate, trajectory routing, 4-state telemetry)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PKG_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PKG_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_governor import (  # noqa: E402
    build_telemetry_report,
    check_tool_bypass,
    compile_index,
    expand_concept_aliases,
    find_capabilities,
    handle_hook,
    load_config,
    record_usage,
    route_path_trigger,
    route_task_prefetch,
    route_turn_intent,
)
from agent_governor.audit import run_routing_eval  # noqa: E402
from agent_governor.cli import main as cli_main  # noqa: E402
from agent_governor.config import validate_manifest_dict  # noqa: E402


def _make_v2_repo(root: Path, *, diy_mode: str = "deny", enforce_eph_subdir: bool = False) -> Path:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "internal_pkg").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "tests").mkdir(parents=True, exist_ok=True)

    # Scripts for telemetry & AST reachability tests
    (root / "scripts" / "mailer.py").write_text("import ast_from_direct\n", encoding="utf-8")
    (root / "scripts" / "ast_from_direct.py").write_text("X = 1\n", encoding="utf-8")
    (root / "scripts" / "cron_runner.py").write_text(
        "import subprocess\nfrom internal_pkg import bridge\nsubprocess.run(['uv', 'run', 'scripts/subproc_worker.py'])\n",
        encoding="utf-8",
    )
    (root / "scripts" / "internal_pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "scripts" / "internal_pkg" / "bridge.py").write_text("import ast_from_cron\n", encoding="utf-8")
    (root / "scripts" / "ast_from_cron.py").write_text("Y = 2\n", encoding="utf-8")
    (root / "scripts" / "subproc_worker.py").write_text("Z = 3\n", encoding="utf-8")
    (root / "scripts" / "order_release.py").write_text("OK = True\n", encoding="utf-8")
    (root / "scripts" / "quote_calc.py").write_text("OK = True\n", encoding="utf-8")
    (root / "scripts" / "disabled_cron_tool.py").write_text("OK = True\n", encoding="utf-8")
    (root / "scripts" / "test_only_dead.py").write_text("OK = True\n", encoding="utf-8")
    (root / "scripts" / "truly_dead.py").write_text("OK = True\n", encoding="utf-8")
    (root / "scripts" / "tests" / "test_dead.py").write_text("import test_only_dead\n", encoding="utf-8")

    (root / "scripts" / "script-registry.json").write_text(
        json.dumps(
            {
                "version": 1,
                "scripts": [
                    {
                        "path": "scripts/mailer.py", "domain": "messaging", "kind": "cli_module",
                        "summary": "Safe email sender", "enforcement": "A_MANDATORY",
                        "intent_tags": ["发邮件", "send email", "smtp"],
                        "canonical_cmd": "uv run scripts/mailer.py send --json",
                    },
                    {
                        "path": "scripts/ast_from_direct.py", "domain": "messaging", "kind": "cli_module",
                        "summary": "Imported by mailer", "enforcement": "C_ON_DEMAND",
                        "intent_tags": ["mail helper"], "canonical_cmd": "uv run scripts/ast_from_direct.py",
                    },
                    {
                        "path": "scripts/cron_runner.py", "domain": "ops", "kind": "cli_module",
                        "summary": "Scheduled batch runner", "enforcement": "B_CONTEXT_PUSH",
                        "intent_tags": ["cron runner"], "canonical_cmd": "uv run scripts/cron_runner.py",
                    },
                    {
                        "path": "scripts/ast_from_cron.py", "domain": "ops", "kind": "cli_module",
                        "summary": "Transitively imported by cron_runner", "enforcement": "C_ON_DEMAND",
                        "intent_tags": ["cron dep"], "canonical_cmd": "uv run scripts/ast_from_cron.py",
                    },
                    {
                        "path": "scripts/subproc_worker.py", "domain": "ops", "kind": "cli_module",
                        "summary": "Invoked via subprocess by cron_runner", "enforcement": "C_ON_DEMAND",
                        "intent_tags": ["subproc worker"], "canonical_cmd": "uv run scripts/subproc_worker.py",
                    },
                    {
                        "path": "scripts/order_release.py", "domain": "orders", "kind": "cli_module",
                        "summary": "Verify bank payment and authorize cargo release", "enforcement": "A_MANDATORY",
                        "intent_tags": ["放货", "订单", "release cargo"],
                        "canonical_cmd": "uv run scripts/order_release.py check-release --json",
                    },
                    {
                        "path": "scripts/quote_calc.py", "domain": "quotes", "kind": "cli_module",
                        "summary": "Multi-incoterm quote calculator", "enforcement": "A_MANDATORY",
                        "intent_tags": ["核价", "报价", "quote"],
                        "canonical_cmd": "uv run scripts/quote_calc.py calc --json",
                    },
                    {
                        "path": "scripts/disabled_cron_tool.py", "domain": "ops", "kind": "cli_module",
                        "summary": "Only in disabled cron task", "enforcement": "C_ON_DEMAND",
                        "intent_tags": ["disabled task"], "canonical_cmd": "uv run scripts/disabled_cron_tool.py",
                    },
                    {
                        "path": "scripts/test_only_dead.py", "domain": "ops", "kind": "cli_module",
                        "summary": "Only imported in unit tests", "enforcement": "C_ON_DEMAND",
                        "intent_tags": ["test only"], "canonical_cmd": "uv run scripts/test_only_dead.py",
                    },
                    {
                        "path": "scripts/truly_dead.py", "domain": "ops", "kind": "cli_module",
                        "summary": "Unused legacy helper", "enforcement": "C_ON_DEMAND",
                        "intent_tags": ["unused legacy"], "canonical_cmd": "uv run scripts/truly_dead.py",
                    },
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # Skills
    for sname in ("cron-ops-skill", "site-ops-skill", "unused-skill"):
        sdir = root / ".agents" / "skills" / sname
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"---\nname: {sname}\ndescription: Demo skill {sname}.\n---\n# {sname}\n", encoding="utf-8")

    # Playbooks (1 active, 1 dormant)
    (root / "policy.json").write_text(json.dumps({"current_stage": "stage_alpha"}), encoding="utf-8")
    cdir = root / "playbooks" / "cards" / "orders"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "ord-release.md").write_text(
        "---\ncard_id: ord-release\ntitle: 放货前核银行实收\nbusiness_stage: stage_alpha\ntriggers: [放货]\nstatus: active\n---\n- 禁凭水单放货。\n",
        encoding="utf-8",
    )
    (cdir / "ord-future.md").write_text(
        "---\ncard_id: ord-future\ntitle: 远期阶段卡\nbusiness_stage: stage_omega\ntriggers: [放货]\nstatus: active\n---\n- 休眠阶段。\n",
        encoding="utf-8",
    )

    # Scheduler config
    (root / ".agent-scheduler").mkdir(parents=True, exist_ok=True)
    (root / ".agent-scheduler" / "scheduler.yaml").write_text(
        """schema_version: 1
tasks:
  - id: active-cron
    enabled: true
    preload_skills: [cron-ops-skill]
    required_mcps: [search-gw]
    steps:
      - id: run
        kind: shell
        cmd: uv run scripts/cron_runner.py
  - id: disabled-cron
    enabled: false
    steps:
      - id: run
        kind: shell
        cmd: uv run scripts/disabled_cron_tool.py
""",
        encoding="utf-8",
    )

    # governor.yaml v2 features (schema_version: 1 backward compatible)
    (root / ".agent-governor").mkdir(parents=True, exist_ok=True)
    (root / ".agent-governor" / "governor.yaml").write_text(
        f"""schema_version: 1
project:
  id: demo-v2
  name: Demo V2
  state_dir: .soho-state
  receipt_db: .soho-state/governor.db
  cache_dir: .soho-state/governor
sources:
  script_registry:
    path: scripts/script-registry.json
    expose_kinds: [cli_module]
    require_governance_fields_for_exposed: true
  skills:
    project_dirs: [.agents/skills]
    include_global: false
  playbooks:
    cards_dir: playbooks/cards
    active_stage_from:
      policy_file: policy.json
      key: current_stage
      default: stage_alpha
  external_tools:
    - id: search-gw
      kind: external_cli
      binary: search-gw
      enforcement: B_CONTEXT_PUSH
      domain_stage: [ops]
      intent_tags: ["search"]
      canonical_cmd: "search-gw doctor --json"
routing:
  max_session_start_bytes: 1200
  max_turn_inject_bytes: 800
  max_path_trigger_bytes: 400
  turn_intent_min_score: 2.5
  dedup_window_turns: 6
  concept_aliases:
    放货: ["水单", "款到了", "电放", "安排货代"]
    报个盘: "核价"
  domain_routes:
    - id: route_orders
      domain: orders
      keywords: ["放货", "订单"]
      boost_ids: ["script:order_release", "playbook:ord-release"]
      hint: "放货前必须核验银行实收并走 `order_release.py`。"
    - id: route_quotes
      domain: quotes
      keywords: ["核价", "报价"]
      boost_ids: ["script:quote_calc"]
      hint: "核价与报价统一走 `quote_calc.py`。"
    - id: route_site
      domain: site
      keywords: ["官网", "前端"]
      boost_ids: ["skill:site-ops-skill"]
      hint: "改官网先看 `site-ops-skill` 并跑构建检查。"
  path_triggers:
    - id: pt_site
      domain: site
      route_id: route_site
      patterns: ["web-site/**"]
    - id: pt_quotes
      domain: quotes
      route_id: route_quotes
      patterns: [".soho-state/quotes/**", 'regex:^quotes_archive/.*\\.json$']
    - id: pt_scripts_write
      domain: scripts_dev
      patterns: ["scripts/**/*.py"]
      operations: ["write"]
      hint: "编辑脚本后请更新总账并跑离线单测。"
      boost_ids: ["script:mailer"]
bypass_guards:
  - id: NO_RAW_DB_WRITE
    mode: deny
    scope: [command, file_content]
    tools: [run_command, Bash]
    pattern: "(?i)sqlite3.*outreach\\\\.db.*\\\\b(UPDATE|DELETE|INSERT|DROP|ALTER)\\\\b"
    allow_paths: ["scripts/db_dao.py", "tests/**"]
    allow_cmd_contains: ["test_"]
    message: "禁止裸写 SQL 修改 outreach.db，请走标准 DAO CLI。"
  - id: NO_RAW_SMTP
    mode: deny
    scope: [command, file_content]
    tools: [run_command, Bash]
    pattern: "(?i)smtplib\\\\.SMTP|Send-MailMessage"
    allow_paths: ["scripts/mailer.py"]
    allow_cmd_contains: ["test_"]
    message: "禁止手写裸 SMTP，请改用 scripts/mailer.py。"
diy_guard:
  enabled: true
  mode: {diy_mode}
  target_globs: [".soho-state/tmp/**"]
  extensions: [".py", ".mjs", ".js", ".ps1"]
  allow_ephemeral_globs: [".soho-state/tmp/ephemeral/**"]
  require_agov_find_in_turn: true
  enforce_ephemeral_subdir: {"true" if enforce_eph_subdir else "false"}
  top_k: 3
telemetry:
  usage_log: .soho-state/governor/capability-usage.jsonl
  misses_log: .soho-state/governor/capability-misses.jsonl
  scheduler_config: .agent-scheduler/scheduler.yaml
  ephemeral_dir: .soho-state/tmp/ephemeral
""",
        encoding="utf-8",
    )
    return root


class TestAgentGovernorV2(unittest.TestCase):
    def test_v2_config_schema_validation(self) -> None:
        base = {"schema_version": 1, "project": {"id": "p1"}}
        self.assertEqual(validate_manifest_dict(base), [])

        valid_v2 = {
            **base,
            "routing": {
                "concept_aliases": [{"canonical": "放货", "aliases": ["水单", "电放"]}],
                "path_triggers": [{"id": "pt1", "domain": "site", "patterns": ["web/**", "regex:^foo/.*\\.py$"], "operations": ["read", "write"]}],
            },
            "diy_guard": {"enabled": True, "mode": "deny", "target_globs": [".tmp/**"], "extensions": [".py"], "top_k": 3},
            "bypass_guards": [{"id": "G1", "mode": "deny", "scope": ["command", "file_content"], "pattern": "smtplib"}],
        }
        self.assertEqual(validate_manifest_dict(valid_v2), [])

        invalid_v2 = {
            **base,
            "routing": {
                "concept_aliases": {"bad": 123},
                "path_triggers": [{"id": "pt_bad", "patterns": ["regex:[unclosed"], "operations": ["delete"]}],
            },
            "diy_guard": {"enabled": True, "mode": "explode", "top_k": 0},
            "bypass_guards": [{"id": "G_BAD", "mode": "deny", "scope": ["network"], "pattern": "x"}],
        }
        errs = validate_manifest_dict(invalid_v2)
        self.assertTrue(any("concept_aliases" in e for e in errs))
        self.assertTrue(any("path_triggers" in e and "regex" in e for e in errs))
        self.assertTrue(any("operations" in e for e in errs))
        self.assertTrue(any("diy_guard.mode" in e for e in errs))
        self.assertTrue(any("diy_guard.top_k" in e for e in errs))
        self.assertTrue(any("scope invalid" in e for e in errs))

    def test_multiline_command_and_file_write_bypass_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_v2_repo(Path(td))
            cfg = load_config(root)

            # 1) Multiline PowerShell here-string raw SQLite write -> 100% denied
            ps_here_sql = (
                "@'\n"
                "import sqlite3\n"
                "conn = sqlite3.connect(\"outreach.db\")\n"
                "conn.execute(\"UPDATE leads SET state='done'\")\n"
                "'@ | python -"
            )
            r1 = check_tool_bypass(cfg, "run_command", {"CommandLine": ps_here_sql})
            self.assertTrue(r1["matched"])
            self.assertEqual(r1["decision"], "deny")
            self.assertEqual(r1["guard_id"], "NO_RAW_DB_WRITE")

            # Comment spoofing + chained piggyback MUST NOT bypass!
            spoof_sql = "# scripts/db_dao.py\n" + ps_here_sql
            self.assertEqual(check_tool_bypass(cfg, "Bash", {"command": spoof_sql})["decision"], "deny")
            piggyback_sql = "uv run scripts/db_dao.py query;\n" + ps_here_sql
            self.assertEqual(check_tool_bypass(cfg, "exec_command", {"cmd": piggyback_sql})["decision"], "deny")

            # 2) Multiline python -c raw smtplib -> 100% denied
            py_smtp = "python -c \"\nimport smtplib\ns = smtplib.SMTP('mail.example.com', 587)\n\""
            r2 = check_tool_bypass(cfg, "run_command", {"CommandLine": py_smtp})
            self.assertEqual(r2["decision"], "deny")
            self.assertEqual(r2["guard_id"], "NO_RAW_SMTP")

            # 3) File writes (write_file, edit_file, Write, Edit, apply_patch) across .py/.mjs/.js/.ps1 -> 100% denied
            for tname, targs in [
                ("write_file", {"Path": str(root / ".soho-state" / "tmp" / "bad.py"), "Content": "import smtplib\nsmtplib.SMTP('x')\n"}),
                ("edit_file", {"Path": ".soho-state/tmp/bad.ps1", "Replacement": "Send-MailMessage -To a@b.com"}),
                ("Write", {"file_path": ".soho-state/tmp/bad.mjs", "content": "/* */\nconst x = 'sqlite3 outreach.db';\nconst q = 'UPDATE leads SET a=1';"}),
                ("Edit", {"file_path": ".soho-state/tmp/bad.js", "new_string": "smtplib.SMTP('localhost')"}),
                ("apply_patch", {"input": "*** Begin Patch\n*** Add File: .soho-state/tmp/patch_bad.py\n+import sqlite3\n+c = sqlite3.connect('outreach.db')\n+c.execute('DELETE FROM leads')\n*** End Patch\n"}),
            ]:
                res = check_tool_bypass(cfg, tname, targs)
                self.assertEqual(res["decision"], "deny", f"Expected deny for {tname}: {res}")
                self.assertEqual(res["scope"], "file_content")

            # 4) Whitelisted allow_paths (exact + glob) -> 100% allowed
            self.assertFalse(check_tool_bypass(cfg, "write_file", {"Path": str(root / "scripts" / "mailer.py"), "Content": "import smtplib\nsmtplib.SMTP('x')\n"})["matched"])
            self.assertFalse(check_tool_bypass(cfg, "edit_file", {"Path": "tests/test_db.py", "Replacement": "sqlite3.connect('outreach.db').execute('UPDATE leads SET x=1')"})["matched"])
            self.assertFalse(check_tool_bypass(cfg, "apply_patch", {"input": "*** Begin Patch\n*** Update File: scripts/db_dao.py\n+sqlite3.connect('outreach.db').execute('INSERT INTO leads VALUES (1)')\n*** End Patch\n"})["matched"])

            # 5) Pure markdown documentation & comment-only code lines -> 0 false positives
            self.assertFalse(check_tool_bypass(cfg, "write_file", {"Path": "docs/notes.md", "Content": "Never run smtplib.SMTP or sqlite3 outreach.db UPDATE directly."})["matched"])
            self.assertFalse(check_tool_bypass(cfg, "write_file", {"Path": ".soho-state/tmp/clean.py", "Content": "# Do not use smtplib.SMTP here\nprint('hello')\n"})["matched"])

    def test_diy_guard_deny_then_allow_after_agov_find(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_v2_repo(Path(td), diy_mode="deny", enforce_eph_subdir=True)
            cfg = load_config(root)
            art = root / "art"
            art.mkdir()

            # Start turn
            handle_hook(cfg, host="agy", event="PreInvocation", payload={"conversationId": "s1", "invocationNum": 0, "lastUserInput": "检查一下", "artifactDirectoryPath": str(art)}, include_global_skills=False)

            # 1) Write .soho-state/tmp/send_mail.py BEFORE agov find -> DENIED with Top-3 tools
            deny_res = handle_hook(
                cfg, host="agy", event="PreToolUse",
                payload={
                    "conversationId": "s1", "artifactDirectoryPath": str(art),
                    "toolCall": {"name": "write_file", "args": {"Path": str(root / ".soho-state" / "tmp" / "send_mail.py"), "Content": "# send email helper\nprint('hi')\n"}},
                },
                include_global_skills=False,
            )
            self.assertEqual(deny_res.get("decision"), "deny")
            self.assertIn("script:mailer", deny_res.get("reason", ""))
            self.assertIn("agov find", deny_res.get("reason", ""))
            self.assertTrue(cfg.misses_log.is_file())

            # 2) Run `agov find` via PostToolUse -> marks agov_find_called=True for this turn
            handle_hook(
                cfg, host="agy", event="PostToolUse",
                payload={
                    "conversationId": "s1", "artifactDirectoryPath": str(art),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": 'agov find "send email" --repo . --json'}},
                },
                include_global_skills=False,
            )

            # 3) Write to .soho-state/tmp/ephemeral/foo.py AFTER agov find -> 100% ALLOWED!
            allow_eph = handle_hook(
                cfg, host="agy", event="PreToolUse",
                payload={
                    "conversationId": "s1", "artifactDirectoryPath": str(art),
                    "toolCall": {"name": "write_file", "args": {"Path": str(root / ".soho-state" / "tmp" / "ephemeral" / "foo.py"), "Content": "print('ok')\n"}},
                },
                include_global_skills=False,
            )
            self.assertEqual(allow_eph, {})

            # 4) Because enforce_ephemeral_subdir=True, writing to tmp root still guides to ephemeral/
            deny_root = handle_hook(
                cfg, host="agy", event="PreToolUse",
                payload={
                    "conversationId": "s1", "artifactDirectoryPath": str(art),
                    "toolCall": {"name": "write_file", "args": {"Path": ".soho-state/tmp/root_script.py", "Content": "print('ok')\n"}},
                },
                include_global_skills=False,
            )
            self.assertEqual(deny_root.get("decision"), "deny")
            self.assertIn("ephemeral", deny_root.get("reason", ""))

            # 5) Even after agov find, bypass_guards STILL blocks dangerous smtplib in ephemeral/!
            bypass_in_eph = handle_hook(
                cfg, host="agy", event="PreToolUse",
                payload={
                    "conversationId": "s1", "artifactDirectoryPath": str(art),
                    "toolCall": {"name": "write_file", "args": {"Path": ".soho-state/tmp/ephemeral/hack.py", "Content": "import smtplib\nsmtplib.SMTP('evil')\n"}},
                },
                include_global_skills=False,
            )
            self.assertEqual(bypass_in_eph.get("decision"), "deny")

            # 6) CLI `agov find` also satisfies DIY guard in a fresh session without PostToolUse
            self.assertEqual(cli_main(["find", "quote", "--repo", str(root), "--no-global-skills", "--json"]), 0)
            allow_via_cli = handle_hook(
                cfg, host="claude", event="PreToolUse",
                payload={
                    "session_id": "s2",
                    "tool_name": "Write",
                    "tool_input": {"file_path": str(root / ".soho-state" / "tmp" / "ephemeral" / "from_cli.py"), "content": "print(1)\n"},
                },
                include_global_skills=False,
            )
            self.assertEqual(allow_via_cli, {})

            # 7) warn_only mode records miss and allows
            root_warn = _make_v2_repo(Path(td) / "warn-repo", diy_mode="warn_only")
            cfg_warn = load_config(root_warn)
            warn_out = handle_hook(
                cfg_warn, host="agy", event="PreToolUse",
                payload={"conversationId": "w1", "toolCall": {"name": "write_file", "args": {"Path": ".soho-state/tmp/ad_hoc.py", "Content": "# mail\nprint(1)\n"}}},
                include_global_skills=False,
            )
            self.assertEqual(warn_out, {})
            self.assertTrue(cfg_warn.misses_log.is_file())

    def test_concept_aliases_and_path_triggers_with_session_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_v2_repo(Path(td))
            cfg = load_config(root)
            idx = compile_index(cfg, include_global_skills=False)
            art = root / "art"
            art.mkdir()

            # 1) Concept aliases: dict list (`放货: [水单, ...]`) and str shorthand (`报个盘: 核价`)
            exp1, terms1 = expand_concept_aliases(cfg, "老张水单发来了，安排货代")
            self.assertIn("放货", terms1)
            self.assertIn("放货", exp1)
            r_ord = route_turn_intent(cfg, idx, "老张水单发来了，安排货代")
            self.assertTrue(r_ord["matched"])
            self.assertIn("route_orders", r_ord["route_ids"])
            self.assertIn("script:order_release", r_ord["item_ids"])

            f_quote = find_capabilities(idx, "客户催着报个盘", cfg=cfg)
            self.assertIn("核价", f_quote["expanded_terms"])
            self.assertTrue(any(m["id"] == "script:quote_calc" for m in f_quote["matches"]))

            # Negative case: 0 expansion, 0 false positive
            _, terms_neg = expand_concept_aliases(cfg, "你好，今天天气真不错，谢谢")
            self.assertEqual(terms_neg, [])
            self.assertFalse(route_turn_intent(cfg, idx, "你好，今天天气真不错，谢谢")["matched"])

            # 2) Path trigger: first read in web-site/ pushes <=400B capsule; second read in same session dedups!
            pt_first = handle_hook(
                cfg, host="agy", event="PostToolUse",
                payload={"conversationId": "p1", "artifactDirectoryPath": str(art), "toolCall": {"name": "read_file", "args": {"Path": str(root / "web-site" / "src" / "index.html")}}},
                include_global_skills=False,
            )
            self.assertIn("injectSteps", pt_first)
            msg = pt_first["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertLessEqual(len(msg.encode("utf-8")), 400)
            self.assertIn("site-ops-skill", msg)

            pt_second = handle_hook(
                cfg, host="agy", event="PostToolUse",
                payload={"conversationId": "p1", "artifactDirectoryPath": str(art), "toolCall": {"name": "read_file", "args": {"Path": str(root / "web-site" / "src" / "about.html")}}},
                include_global_skills=False,
            )
            self.assertEqual(pt_second, {})

            # 3) Regex pattern + Claude additionalContext format
            pt_cl = handle_hook(
                cfg, host="claude", event="PostToolUse",
                payload={"session_id": "p2", "tool_name": "Read", "tool_input": {"file_path": "quotes_archive/q-2026.json"}},
                include_global_skills=False,
            )
            self.assertIn("hookSpecificOutput", pt_cl)
            self.assertIn("quote_calc.py", pt_cl["hookSpecificOutput"]["additionalContext"])

            # 4) Operations filter (`scripts/**/*.py` only on write, silent on read)
            self.assertFalse(route_path_trigger(cfg, idx, "scripts/mailer.py", operation="read")["matched"])
            pt_wr = route_path_trigger(cfg, idx, "scripts/mailer.py", operation="write")
            self.assertTrue(pt_wr["matched"])
            self.assertLessEqual(pt_wr["bytes"], 400)

            # 5) Cross-hook dedup: PreInvocation pushes `orders` domain -> path_trigger for same domain does not spam
            handle_hook(
                cfg, host="agy", event="PreInvocation",
                payload={"conversationId": "p3", "invocationNum": 0, "lastUserInput": "官网前端改版", "artifactDirectoryPath": str(art)},
                include_global_skills=False,
            )
            pt_after_turn = handle_hook(
                cfg, host="agy", event="PostToolUse",
                payload={"conversationId": "p3", "artifactDirectoryPath": str(art), "toolCall": {"name": "read_file", "args": {"Path": "web-site/src/app.astro"}}},
                include_global_skills=False,
            )
            self.assertEqual(pt_after_turn, {})

    def test_dual_sensor_four_state_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_v2_repo(Path(td))
            cfg = load_config(root)
            idx = compile_index(cfg, include_global_skills=False)
            record_usage(cfg, capability_id="script:mailer", host="agy")

            rep = build_telemetry_report(cfg, idx, days=30)
            cls = rep["classification"]

            # ACTIVE_DIRECT: runtime hit
            self.assertEqual(cls["script:mailer"], "ACTIVE_DIRECT")

            # ACTIVE_EMBEDDED: scheduler.yaml direct + transitive AST import + subprocess + direct-active import + skill + mcp
            self.assertEqual(cls["script:cron_runner"], "ACTIVE_EMBEDDED")
            self.assertEqual(cls["script:ast_from_cron"], "ACTIVE_EMBEDDED")
            self.assertEqual(cls["script:subproc_worker"], "ACTIVE_EMBEDDED")
            self.assertEqual(cls["script:ast_from_direct"], "ACTIVE_EMBEDDED")
            self.assertEqual(cls["skill:cron-ops-skill"], "ACTIVE_EMBEDDED")
            self.assertEqual(cls["ext:search-gw"], "ACTIVE_EMBEDDED")

            emb_by_id = {x["id"]: x for x in rep["active_embedded"]}
            self.assertIn("scheduler:active-cron", emb_by_id["script:cron_runner"]["embedded_by"])
            self.assertTrue(emb_by_id["script:ast_from_cron"]["suggest_hide_from_agent_menu"])
            self.assertIn("script:ast_from_cron", rep["suggest_hide_from_agent_menu"])

            # DORMANT_STAGE: stage-gated playbook
            self.assertEqual(cls["playbook:ord-future"], "DORMANT_STAGE")
            self.assertEqual(rep["state_counts"]["DORMANT_STAGE"], 1)

            # TRUE_ZERO_HIT: disabled cron script, test-only script, truly dead script, unused skill
            self.assertEqual(cls["script:disabled_cron_tool"], "TRUE_ZERO_HIT")
            self.assertEqual(cls["script:test_only_dead"], "TRUE_ZERO_HIT")
            self.assertEqual(cls["script:truly_dead"], "TRUE_ZERO_HIT")
            self.assertEqual(cls["skill:unused-skill"], "TRUE_ZERO_HIT")

            # Backward-compatible zero_hit_count aligns with true_zero_hit
            self.assertEqual(rep["zero_hit_count"], len(rep["true_zero_hit"]))
            self.assertEqual(rep["zero_hit_count"], rep["state_counts"]["TRUE_ZERO_HIT"])

    def test_inline_playbook_push_hit_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_v2_repo(Path(td) / "main-repo")
            gov_p = root / ".agent-governor" / "governor.yaml"
            gov_p.write_text(
                gov_p.read_text(encoding="utf-8") + "  playbook_hits_path: playbook-hits.json\n",
                encoding="utf-8",
            )
            cdir = root / "playbooks" / "cards" / "compliance"
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "comp-orphan.md").write_text(
                "---\ncard_id: comp-orphan\ntitle: 冷门未触发卡\nbusiness_stage: stage_alpha\ntriggers: [极罕见词]\nstatus: active\n---\n- 暂无触发。\n",
                encoding="utf-8",
            )

            cfg = load_config(root)
            idx = compile_index(cfg, include_global_skills=False)

            # 1) Pure routing / eval (`run_routing_eval` + `route_task_prefetch`) must NOT pollute usage_log or playbook-hits.json
            eval_p = root / "routing_eval.jsonl"
            eval_p.write_text('{"id":"c1","query":"客户水单发来了准备放货","expect_match":true,"expect_any":["playbook:ord-release"]}\n', encoding="utf-8")
            self.assertTrue(run_routing_eval(cfg, idx, eval_p)["ok"])
            self.assertIn("ord-release", route_task_prefetch(cfg, idx, domain="orders", triggers=["放货"])["cards"])
            hits_file = cfg.state_dir / "playbook-hits.json"
            self.assertFalse(hits_file.is_file())
            self.assertFalse(cfg.usage_log.is_file())

            rep0 = build_telemetry_report(cfg, idx, days=30)
            self.assertEqual(rep0["classification"]["playbook:ord-release"], "TRUE_ZERO_HIT")
            self.assertEqual(rep0["classification"]["playbook:comp-orphan"], "TRUE_ZERO_HIT")

            # 2) Interactive PreInvocation inline push records hit into BOTH usage_log and playbook-hits.json -> upgrades to ACTIVE_DIRECT
            art = root / "art_pb"
            art.mkdir()
            out1 = handle_hook(
                cfg,
                host="agy",
                event="PreInvocation",
                payload={"conversationId": "pb1", "invocationNum": 0, "lastUserInput": "客户水单发来了准备放货", "artifactDirectoryPath": str(art)},
                include_global_skills=False,
            )
            self.assertIn("injectSteps", out1)
            self.assertTrue(hits_file.is_file())
            hits_data = json.loads(hits_file.read_text(encoding="utf-8"))
            self.assertEqual(hits_data["cards"]["ord-release"]["hit_count"], 1)

            # Deduped second turn in same conversation does NOT double-count
            out2 = handle_hook(
                cfg,
                host="agy",
                event="PreInvocation",
                payload={"conversationId": "pb1", "invocationNum": 0, "lastUserInput": "客户水单发来了准备放货", "artifactDirectoryPath": str(art)},
                include_global_skills=False,
            )
            self.assertEqual(out2, {})
            hits_data2 = json.loads(hits_file.read_text(encoding="utf-8"))
            self.assertEqual(hits_data2["cards"]["ord-release"]["hit_count"], 1)

            rep1 = build_telemetry_report(cfg, idx, days=30)
            self.assertEqual(rep1["classification"]["playbook:ord-release"], "ACTIVE_DIRECT")
            self.assertEqual(rep1["classification"]["playbook:comp-orphan"], "TRUE_ZERO_HIT")
            # Linked `.worktrees/<branch>/` paths match repo `allow_paths` identically, and out-of-repo files are untouched
            allow_wt = check_tool_bypass(
                cfg,
                "write_file",
                {"Path": str(root / ".worktrees" / "feat-1" / "scripts" / "mailer.py"), "Content": "import smtplib\nsmtplib.SMTP('ok')\n"},
            )
            self.assertFalse(allow_wt["matched"])
            allow_external = check_tool_bypass(
                cfg,
                "write_file",
                {"Path": str(Path(td) / "sibling-project" / "app.py"), "Content": "import smtplib\nsmtplib.SMTP('ok')\n"},
            )
            self.assertFalse(allow_external["matched"])


if __name__ == "__main__":
    unittest.main()
