"""Comprehensive offline unit tests and architecture guards for agent-governor."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest

PKG_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PKG_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_governor import (  # noqa: E402
    audit_repo,
    build_telemetry_report,
    check_tool_bypass,
    compile_index,
    compute_content_hash,
    find_capabilities,
    gc_receipts,
    handle_hook,
    hash_directory_tree,
    issue_receipt,
    list_receipts,
    load_config,
    load_or_compile_index,
    record_usage,
    route_task_prefetch,
    route_turn_intent,
    sync_host_hooks,
    verify_receipt,
)
from agent_governor.cli import main as cli_main  # noqa: E402


def _make_sample_repo(root: Path) -> Path:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "mailer.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\ns = p.add_subparsers()\nc = s.add_parser('send')\nc.add_argument('--json', action='store_true')\ns.add_parser('check')\n",
        encoding="utf-8",
    )
    (root / "scripts" / "qa_gate.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\ns = p.add_subparsers()\nc = s.add_parser('check')\nc.add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    (root / "scripts" / "pdf_check.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    (root / "scripts" / "internal_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "scripts" / "script-registry.json").write_text(
        json.dumps(
            {
                "version": 1,
                "scripts": [
                    {
                        "path": "scripts/mailer.py",
                        "domain": "messaging",
                        "kind": "cli_module",
                        "lifecycle": "active",
                        "summary": "Safe transactional email sender",
                        "enforcement": "A_MANDATORY",
                        "intent_tags": ["发邮件", "send email", "smtp"],
                        "replaces_diy": ["smtplib"],
                        "preconditions": ["qa_pass"],
                        "canonical_cmd": "uv run scripts/mailer.py send --json",
                    },
                    {
                        "path": "scripts/qa_gate.py",
                        "domain": "messaging",
                        "kind": "cli_module",
                        "lifecycle": "active",
                        "summary": "Deterministic email quality check",
                        "enforcement": "A_MANDATORY",
                        "intent_tags": ["质检", "qa check", "审稿"],
                        "canonical_cmd": "uv run scripts/qa_gate.py check --json",
                    },
                    {
                        "path": "scripts/internal_helper.py",
                        "domain": "core",
                        "kind": "subpackage_module",
                        "lifecycle": "active",
                        "summary": "Internal helper module (hidden from agent discovery)",
                    },
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (root / "policy.json").write_text(json.dumps({"current_stage": "stage_alpha"}), encoding="utf-8")

    # Project skill
    sk_dir = root / ".agents" / "skills" / "demo-mail-ops"
    sk_dir.mkdir(parents=True, exist_ok=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: demo-mail-ops\ndescription: Mail drafting and compliance workflow for demo repo.\n---\n# Mail Ops\n",
        encoding="utf-8",
    )

    # Playbook cards (1 active stage, 1 dormant stage)
    card_dir = root / "playbooks" / "cards" / "messaging"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "msg-tone.md").write_text(
        "---\ncard_id: msg-tone\ntitle: 简短直白邮件语气\nbusiness_stage: stage_alpha\n"
        "workflow_stage: [drafting]\ntriggers: [发邮件, 回复客户, tone]\npriority: 90\nstatus: active\n---\n"
        "- 每封不超过 120 词，先给结论。\n",
        encoding="utf-8",
    )
    (card_dir / "msg-dormant.md").write_text(
        "---\ncard_id: msg-dormant\ntitle: 未来大规模阶段卡片\nbusiness_stage: stage_omega\n"
        "workflow_stage: [drafting]\ntriggers: [发邮件]\npriority: 90\nstatus: active\n---\n"
        "- 休眠卡片不应注入。\n",
        encoding="utf-8",
    )

    # Routing eval file
    (root / "evals").mkdir(parents=True, exist_ok=True)
    (root / "evals" / "routing.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"id": "pos1", "query": "帮我发邮件给这个客户", "expect_match": True, "expect_any": ["script:mailer", "playbook:msg-tone"]}, ensure_ascii=False),
                json.dumps({"id": "neg1", "query": "你好，今天天气不错", "expect_match": False}, ensure_ascii=False),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # governor.yaml
    (root / ".agent-governor").mkdir(parents=True, exist_ok=True)
    (root / ".agent-governor" / "governor.yaml").write_text(
        """schema_version: 1
project:
  id: demo-repo
  name: Demo Repo
  state_dir: .state
  receipt_db: .state/governor.db
  cache_dir: .state/cache
sources:
  script_registry:
    path: scripts/script-registry.json
    expose_kinds: [cli_module, cli_facade]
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
    - id: img-forge
      kind: external_cli
      binary: img-forge
      enforcement: A_MANDATORY
      domain_stage: [media]
      intent_tags: ["生图", "去水印", "image gen"]
      canonical_cmd: "img-forge run shots.yaml --json"
gates:
  default_mode: warn_only
  rules:
    - id: G1_MAIL_SEND
      mode: enforce
      required_receipts:
        - kind: qa_pass
          ttl_hours: 24
          bind_content_hash: true
          fix_hint_template: "uv run scripts/qa_gate.py check --id {subject_id}"
        - kind: pdf_ok
          ttl_hours: 48
          when: has_pdf
          fix_hint_template: "uv run scripts/pdf_check.py --file {pdf_path}"
    - id: G2_SHADOW_ONLY
      mode: warn_only
      required_receipts:
        - kind: preview_ok
          ttl_hours: 12
routing:
  max_session_start_bytes: 1200
  max_turn_inject_bytes: 800
  turn_intent_min_score: 2.5
  dedup_window_turns: 4
  domain_routes:
    - id: route_mail
      domain: messaging
      keywords: ["发邮件", "回复客户", "send email"]
      boost_ids: ["script:mailer", "script:qa_gate", "playbook:msg-tone", "skill:demo-mail-ops"]
      hint: "发信前必须先过 qa_gate 质检。"
bypass_guards:
  - id: NO_RAW_SMTP
    mode: deny
    tools: [run_command]
    pattern: "smtplib\\\\.SMTP"
    allow_paths: ["scripts/mailer.py"]
    message: "Use scripts/mailer.py instead of raw smtplib."
  - id: SHADOW_RAW_SQL
    mode: warn_only
    tools: [run_command]
    pattern: "sqlite3.*UPDATE"
    message: "Avoid raw sqlite UPDATE."
  - id: NO_RAW_IMG_MCP
    mode: deny
    tools: [mcp_magpie_generate_image, mcp__magpie-image__generate_image]
    message: "Use img-forge instead of raw magpie-image MCP."
stop_checks:
  enabled: true
  max_continuations_per_turn: 1
  rules:
    - id: SCRIPTS_TEST
      changed_path_glob: "scripts/**/*.py"
      expect_any_cmd_regex: "(pytest|unittest|audit)"
      reminder: "Please run script audit/tests before finishing."
evals:
  routing_cases: evals/routing.jsonl
  min_hit_rate: 0.9
  max_fp_rate: 0.05
telemetry:
  ephemeral_dir: .state/ephemeral
  ephemeral_promote_threshold: 3
""",
        encoding="utf-8",
    )
    return root


class TestAgentGovernor(unittest.TestCase):
    def test_architecture_purity_and_loc_budget(self) -> None:
        banned = re.compile(r"\b(?:foreign[-_]trade|pengbridge|spacemail|1688|outreach_state)\b", re.IGNORECASE)
        user_path = re.compile(r"(?:C:\\Users\\|/Users/|/home/)", re.IGNORECASE)
        total_loc = 0
        for py in sorted(SRC_DIR.rglob("*.py")):
            text = py.read_text(encoding="utf-8")
            loc = len(text.splitlines())
            total_loc += loc
            self.assertLessEqual(loc, 500, f"{py.name} exceeded 500 LOC ({loc})")
            self.assertIsNone(banned.search(text), f"{py.name} leaked domain-specific identifier")
            if py.name != "audit.py":
                self.assertIsNone(user_path.search(text), f"{py.name} leaked user path literal")
        self.assertLessEqual(total_loc, 4200, f"Total core LOC exceeded 4200 ({total_loc})")

    def test_compiler_zero_copy_stage_isolation_and_fingerprint_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_sample_repo(Path(td))
            cfg = load_config(root)
            idx1 = load_or_compile_index(cfg, include_global_skills=False)
            self.assertEqual(idx1["counts"]["script"], 2)
            self.assertEqual(idx1["counts"]["hidden_internal_scripts"], 1)
            self.assertEqual(idx1["counts"]["skill"], 1)
            self.assertEqual(idx1["counts"]["playbook"], 1)
            self.assertEqual(idx1["counts"]["dormant_playbooks"], 1)
            self.assertEqual(idx1["counts"]["external_tool"], 1)
            ids = {it["id"] for it in idx1["items"]}
            self.assertNotIn("script:internal_helper", ids)
            self.assertNotIn("playbook:msg-dormant", ids)

            # Cached load reuses exact fingerprint
            idx2 = load_or_compile_index(cfg, include_global_skills=False)
            self.assertEqual(idx1["fingerprint"], idx2["fingerprint"])

            # Mutating a card triggers automatic silent recompile
            time.sleep(0.02)
            new_card = root / "playbooks" / "cards" / "messaging" / "msg-new.md"
            new_card.write_text(
                "---\ncard_id: msg-new\ntitle: 新规则卡\nbusiness_stage: stage_alpha\ntriggers: [新规则]\nstatus: active\n---\n- 规则正文。\n",
                encoding="utf-8",
            )
            idx3 = load_or_compile_index(cfg, include_global_skills=False)
            self.assertNotEqual(idx1["fingerprint"], idx3["fingerprint"])
            self.assertEqual(idx3["counts"]["playbook"], 2)

    def test_router_find_turn_intent_casual_silence_and_task_prefetch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_sample_repo(Path(td))
            cfg = load_config(root)
            idx = compile_index(cfg, include_global_skills=False)

            fres = find_capabilities(idx, "帮我生图 去水印", cfg=cfg)
            self.assertTrue(any(m["id"] == "ext:img-forge" for m in fres["matches"]))

            # Positive turn intent
            r_pos = route_turn_intent(cfg, idx, "帮我回复客户发邮件")
            self.assertTrue(r_pos["matched"])
            self.assertLessEqual(len(r_pos["inject_text"].encode("utf-8")), 800)
            self.assertIn("msg-tone", r_pos["inject_text"])
            self.assertIn("[标准入口]", r_pos["inject_text"])

            # Casual chat stays completely silent (0 bytes)
            r_neg = route_turn_intent(cfg, idx, "你好，今天天气真不错啊，谢谢")
            self.assertFalse(r_neg["matched"])
            self.assertEqual(r_neg["inject_text"], "")

            # Blank-domain isolated run stays silent (no random skill/tool pollution in blind review!)
            pref_blank = route_task_prefetch(cfg, idx, task_id="blind-redteam", domain="", workspace_mode="isolated")
            self.assertEqual(pref_blank["manifest_md"], "")
            self.assertEqual(pref_blank["bytes"], 0)

            # Isolated workspace task prefetch with explicit domain
            pref = route_task_prefetch(cfg, idx, task_id="bg-mail", domain="messaging", workspace_mode="isolated")
            self.assertIn("Isolated workdir active", pref["manifest_md"])
            self.assertIn("msg-tone", pref["cards"])
            self.assertLessEqual(pref["bytes"], 1500)

    def test_receipt_gate_enforce_hash_tamper_warn_only_override_and_gc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_sample_repo(Path(td))
            cfg = load_config(root)
            now = dt.datetime(2026, 12, 30, 0, 0, tzinfo=dt.timezone.utc)

            # 1) Warn-only mode never blocks, but logs a miss
            wres = verify_receipt(cfg, rule_id="G2_SHADOW_ONLY", subject_key="item:1", now_utc=now)
            self.assertTrue(wres["ok"])
            self.assertTrue(wres["warned"])

            # 2) Enforce blocks missing receipt with self-healing next_command
            h1 = compute_content_hash({"to": "a@b.com", "body": "Hello"})
            b1 = verify_receipt(cfg, rule_id="G1_MAIL_SEND", subject_key="lead:L-9", content_hash=h1, now_utc=now)
            self.assertFalse(b1["ok"])
            self.assertEqual(b1["gate_blocked"], "G1_MAIL_SEND")
            self.assertIn("qa_gate.py check --id L-9", b1["next_command"])

            # 3) Issue receipt -> passes
            issue_receipt(cfg.receipt_db, gate_kind="qa_pass", subject_key="lead:L-9", content_hash=h1, issuer="qa_gate.py", ttl_hours=24, now_utc=now)
            ok1 = verify_receipt(cfg, rule_id="G1_MAIL_SEND", subject_key="lead:L-9", content_hash=h1, now_utc=now)
            self.assertTrue(ok1["ok"])

            # 4) Tamper content -> hash mismatch blocks!
            h2 = compute_content_hash({"to": "a@b.com", "body": "Hello TAMPERED"})
            b2 = verify_receipt(cfg, rule_id="G1_MAIL_SEND", subject_key="lead:L-9", content_hash=h2, now_utc=now)
            self.assertFalse(b2["ok"])
            self.assertEqual(b2["missing"][0]["reason"], "content_hash_mismatch")

            # 5) Conditional `when: has_pdf`
            b3 = verify_receipt(
                cfg,
                rule_id="G1_MAIL_SEND",
                subject_key="lead:L-9",
                content_hash=h1,
                context={"has_pdf": True, "pdf_path": "a.pdf"},
                now_utc=now,
            )
            self.assertFalse(b3["ok"])
            self.assertEqual(b3["missing"][0]["kind"], "pdf_ok")

            # 6) CLI self-override is blocked by default; out-of-band env override logs receipt
            ov_blocked = verify_receipt(
                cfg,
                rule_id="G1_MAIL_SEND",
                subject_key="lead:L-9",
                content_hash=h2,
                emergency_override=True,
                override_reason="Agent trying to self-override",
                now_utc=now,
            )
            self.assertFalse(ov_blocked["ok"])
            import os as _os

            _os.environ["AGOV_EMERGENCY_OVERRIDE"] = "boss-approved"
            try:
                ov = verify_receipt(
                    cfg,
                    rule_id="G1_MAIL_SEND",
                    subject_key="lead:L-9",
                    content_hash=h2,
                    override_reason="Boss approved urgent resend",
                    now_utc=now,
                )
            finally:
                _os.environ.pop("AGOV_EMERGENCY_OVERRIDE", None)
            self.assertTrue(ov["ok"])
            self.assertTrue(ov["override"])

            # 7) Directory tree hashing detects tracked edits while ignoring local .dev.vars / media-local
            sdir = root / "site_src"
            sdir.mkdir()
            (sdir / "index.html").write_text("<h1>v1</h1>", encoding="utf-8")
            dh1 = hash_directory_tree(sdir)
            (sdir / ".dev.vars").write_text("SECRET=1", encoding="utf-8")
            (sdir / "media-local").mkdir()
            (sdir / "media-local" / "raw.webp").write_bytes(b"123")
            self.assertEqual(dh1, hash_directory_tree(sdir))
            (sdir / "index.html").write_text("<h1>v2</h1>", encoding="utf-8")
            dh2 = hash_directory_tree(sdir)
            self.assertNotEqual(dh1, dh2)

            # 8) GC deletes old expired receipts
            old = now - dt.timedelta(days=45)
            issue_receipt(cfg.receipt_db, gate_kind="qa_pass", subject_key="lead:OLD", ttl_hours=1, now_utc=old)
            gc_res = gc_receipts(cfg.receipt_db, keep_expired_days=30, now_utc=now)
            self.assertEqual(gc_res["deleted"], 1)
            self.assertGreaterEqual(len(list_receipts(cfg.receipt_db, now_utc=now)), 1)

    def test_hooks_agy_and_claude_contracts_dedup_stop_and_latency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_sample_repo(Path(td))
            cfg = load_config(root)
            art_dir = root / "artifacts"
            art_dir.mkdir()

            # 1) PreInvocation skips invocationNum > 0
            out_skip = handle_hook(
                cfg,
                host="agy",
                event="PreInvocation",
                payload={"conversationId": "c1", "invocationNum": 2, "lastUserInput": "帮我发邮件", "artifactDirectoryPath": str(art_dir)},
                include_global_skills=False,
            )
            self.assertEqual(out_skip, {})

            # 2) PreInvocation fires on invocationNum == 0 in < 100ms, then dedups next turn
            t0 = time.perf_counter()
            out_first = handle_hook(
                cfg,
                host="agy",
                event="PreInvocation",
                payload={"conversationId": "c1", "invocationNum": 0, "lastUserInput": "帮我发邮件", "artifactDirectoryPath": str(art_dir)},
                include_global_skills=False,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertIn("injectSteps", out_first)
            self.assertLess(elapsed_ms, 200.0)

            out_dedup = handle_hook(
                cfg,
                host="agy",
                event="PreInvocation",
                payload={"conversationId": "c1", "invocationNum": 0, "lastUserInput": "帮我发邮件", "artifactDirectoryPath": str(art_dir)},
                include_global_skills=False,
            )
            self.assertEqual(out_dedup, {})

            # 3) PreToolUse deny vs allow_paths vs warn_only
            deny_out = handle_hook(
                cfg,
                host="agy",
                event="PreToolUse",
                payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "python -c 'import smtplib; smtplib.SMTP()'"}}},
            )
            self.assertEqual(deny_out.get("decision"), "deny")

            exempt_out = handle_hook(
                cfg,
                host="agy",
                event="PreToolUse",
                payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "uv run scripts/mailer.py send --json"}}},
            )
            self.assertEqual(exempt_out, {})

            # Comment injection & chained command piggyback MUST NOT bypass deny guard!
            comment_inject = handle_hook(
                cfg,
                host="agy",
                event="PreToolUse",
                payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "python -c 'smtplib.SMTP()' # scripts/mailer.py"}}},
            )
            self.assertEqual(comment_inject.get("decision"), "deny")

            chain_piggyback = handle_hook(
                cfg,
                host="agy",
                event="PreToolUse",
                payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "uv run scripts/mailer.py send; python -c 'smtplib.SMTP()'"}}},
            )
            self.assertEqual(chain_piggyback.get("decision"), "deny")

            # Lazy MCP `call_mcp_tool` to magpie-image MUST be denied!
            lazy_mcp_deny = handle_hook(
                cfg,
                host="agy",
                event="PreToolUse",
                payload={"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "magpie-image", "ToolName": "generate_image", "Arguments": {}}}},
            )
            self.assertEqual(lazy_mcp_deny.get("decision"), "deny")

            # PostToolUse on read_file records skill:* and playbook:* usage telemetry!
            handle_hook(
                cfg,
                host="agy",
                event="PostToolUse",
                payload={"conversationId": "c1", "artifactDirectoryPath": str(art_dir), "toolCall": {"name": "read_file", "args": {"Path": str(root / ".agents" / "skills" / "demo-mail-ops" / "SKILL.md")}}},
            )
            handle_hook(
                cfg,
                host="agy",
                event="PostToolUse",
                payload={"conversationId": "c1", "artifactDirectoryPath": str(art_dir), "toolCall": {"name": "read_file", "args": {"Path": str(root / "playbooks" / "cards" / "messaging" / "msg-tone.md")}}},
            )
            t_after_reads = build_telemetry_report(cfg, compile_index(cfg, include_global_skills=False), days=7)
            used_ids = {x["id"] for x in t_after_reads["top_used"]}
            self.assertIn("skill:demo-mail-ops", used_ids)
            self.assertIn("playbook:msg-tone", used_ids)

            warn_out = handle_hook(
                cfg,
                host="agy",
                event="PreToolUse",
                payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "sqlite3 db UPDATE leads SET x=1"}}},
            )
            self.assertEqual(warn_out, {})

            # 4) PostToolUse tracks edit -> Stop fires once -> continuationActive prevents loop
            handle_hook(
                cfg,
                host="agy",
                event="PostToolUse",
                payload={
                    "conversationId": "c1",
                    "artifactDirectoryPath": str(art_dir),
                    "toolCall": {"name": "edit_file", "args": {"Path": str(root / "scripts" / "mailer.py")}},
                },
            )
            stop1 = handle_hook(
                cfg,
                host="agy",
                event="Stop",
                payload={"conversationId": "c1", "artifactDirectoryPath": str(art_dir), "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
            )
            self.assertEqual(stop1.get("decision"), "continue")

            stop2 = handle_hook(
                cfg,
                host="agy",
                event="Stop",
                payload={"conversationId": "c1", "artifactDirectoryPath": str(art_dir), "terminationReason": "NO_TOOL_CALL", "continuationActive": True},
            )
            self.assertEqual(stop2, {})

            # 5) Multi-host hook sync (agy + claude + codex) & PreToolUse deny format
            sync_res = sync_host_hooks(cfg, write_agy=True, write_claude=True)
            self.assertEqual(len(sync_res["written"]), 3)
            cl_deny = handle_hook(
                cfg,
                host="claude",
                event="PreToolUse",
                payload={"tool_name": "run_command", "tool_input": {"command": "python -c 'smtplib.SMTP()'"}},
            )
            self.assertEqual(cl_deny["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_audit_telemetry_and_five_minute_init_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _make_sample_repo(Path(td))
            cfg = load_config(root)
            sync_host_hooks(cfg, write_agy=True, write_claude=True)
            rep = audit_repo(cfg, include_global_skills=False)
            self.assertTrue(rep["ok"], rep["errors"])
            self.assertEqual(rep["routing_eval"]["positive_hit_rate"], 1.0)
            self.assertEqual(rep["routing_eval"]["negative_fp_rate"], 0.0)

            # Telemetry: usage, misses, zero-hit, ephemeral cluster
            record_usage(cfg, capability_id="script:mailer", host="agy")
            eph = root / ".state" / "ephemeral"
            eph.mkdir(parents=True, exist_ok=True)
            for d in ("2026-12-01", "2026-12-02", "2026-12-03"):
                (eph / f"{d}-scrape-shop.py").write_text("print(1)\n", encoding="utf-8")
            idx = compile_index(cfg, include_global_skills=False)
            t_rep = build_telemetry_report(cfg, idx, days=30)
            self.assertEqual(t_rep["usage_count"], 1)
            self.assertEqual(len(t_rep["ephemeral_clusters"]), 1)
            self.assertEqual(t_rep["ephemeral_clusters"][0]["cluster"], "scrape-shop")

            # Clean new-repo 5-minute onboarding via CLI
            fresh = Path(td) / "brand-new-project"
            fresh.mkdir()
            (fresh / ".git").mkdir()
            rc = cli_main(["init", "--repo", str(fresh), "--id", "fresh-app", "--no-global-skills", "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue((fresh / ".agent-governor" / "governor.yaml").is_file())
            self.assertTrue((fresh / ".agents" / "hooks.json").is_file())
            self.assertTrue((fresh / ".claude" / "settings.json").is_file())
            self.assertTrue((fresh / ".codex" / "hooks.json").is_file())

    def test_worktree_shares_main_repo_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            main_root = _make_sample_repo(Path(td) / "main-repo")
            wt_git = main_root / ".git" / "worktrees" / "wt1"
            wt_git.mkdir(parents=True, exist_ok=True)
            wt_root = Path(td) / "wt1"
            wt_root.mkdir()
            (wt_root / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
            (wt_root / ".agent-governor").mkdir(parents=True, exist_ok=True)
            (wt_root / ".agent-governor" / "governor.yaml").write_text(
                (main_root / ".agent-governor" / "governor.yaml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            cfg_main = load_config(main_root)
            cfg_wt = load_config(wt_root)
            self.assertEqual(cfg_main.receipt_db, cfg_wt.receipt_db)


if __name__ == "__main__":
    unittest.main()
