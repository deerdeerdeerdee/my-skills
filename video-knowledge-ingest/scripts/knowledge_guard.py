#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Deterministic guardrails for video & primary-text knowledge engineering.

Designed as an Agent-first, layout-agnostic, self-describing CLI run via `uv run`.
Exit codes:
  0 = All checks passed
  1 = One or more guardrail checks failed (or hard semantic check missing/failed)
  2 = Usage, runtime version, or input file error
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if sys.version_info < (3, 12):
    sys.stderr.write(
        f"[ERROR] Python >= 3.12 required (running {sys.version.split()[0]}). "
        f'Run with: uv run "{__file__}" ...\n'
    )
    sys.exit(2)

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


# Constructed dynamically so this file does not trip its own hygiene scanner.
_SECRET_HOME_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\(?!<|\{)[A-Za-z0-9._-]+|"
    r"/(?:Users|home)/(?!<|\{)[A-Za-z0-9._-]+|"
    + "BILI_" + "SESSDATA|"
    + "sk-" + r"[A-Za-z0-9]{20,})"
)
_REDIRECT_URL_RE = re.compile(
    r"https?://(?:(?:www\.)?google\.[a-z.]+/url\?|(?:www\.)?bing\.com/ck/|"
    r"t\.co/|bit\.ly/|tinyurl\.com/)",
    re.IGNORECASE,
)
_TEXT_TAG_RE = re.compile(r"\[TEXT\b[^\]]*\]")
_TEXT_VALID_RE = re.compile(r"\[TEXT\s+[A-Za-z0-9_.-]+\s+§\s+.+?@\s+\d{4}-\d{2}-\d{2}\]")
_VIDEO_ANCHOR_RE = re.compile(r"\[[^\]]+@\s*\d{1,2}:\d{2}(?::\d{2})?\]")
_STALE_RE = re.compile(r"\bstale\b", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_KE_HEADING_RE = re.compile(r"^##\s+(KE-[A-Z]+-\d+)\b", re.MULTILINE)
_KE_ID_RE = re.compile(r"\bKE-[A-Z]+-\d+\b")
_KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _read_utf8(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _emit(payload: dict[str, Any], lines: list[str], as_json: bool, exit_code: int) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in lines:
            print(line)
    return exit_code


def _run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except Exception as exc:  # pragma: no cover - defensive
        return 1, "", str(exc)


def _find_hygiene_issues(text: str, rel_label: str) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for match in _SECRET_HOME_RE.finditer(text):
        issues.append({
            "code": "PRIVACY_OR_PATH_LEAK",
            "location": rel_label,
            "detail": f"Found machine-specific path or sensitive pattern: {match.group(0)}",
        })
    for match in _REDIRECT_URL_RE.finditer(text):
        issues.append({
            "code": "REDIRECT_URL",
            "location": rel_label,
            "detail": f"Use canonical destination URL instead of redirect link: {match.group(0)}",
        })
    for match in _TEXT_TAG_RE.finditer(text):
        tag = match.group(0)
        if "<源ID>" in tag or "<ID>" in tag or "..." in tag or "<条款" in tag:
            continue
        if not _TEXT_VALID_RE.fullmatch(tag):
            issues.append({
                "code": "MALFORMED_TEXT_ANCHOR",
                "location": rel_label,
                "detail": f"Primary text anchor must follow `[TEXT <ID> § <section> @ YYYY-MM-DD]`: {tag}",
            })
    return issues


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", text, re.DOTALL)
    if not m:
        return {}
    data: dict[str, str] = {}
    current_key: str | None = None
    for raw_line in m.group(1).splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        kv = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", raw_line)
        if kv:
            key, val = kv.group(1), kv.group(2).strip()
            if val in (">", "|", ">-", "|-"):
                data[key] = ""
                current_key = key
            else:
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                data[key] = val
                current_key = key
        elif current_key and raw_line.startswith((" ", "\t")):
            sep = " " if data[current_key] else ""
            data[current_key] = f"{data[current_key]}{sep}{raw_line.strip()}"
    return data


def cmd_guide(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {
        "ok": True,
        "tool": "knowledge-guard",
        "runtime": "uv run (PEP 723, Python >=3.12)",
        "design": "Thin Skill shells delegate routing & judgment to the Agent; this CLI enforces deterministic guardrails.",
        "exit_codes": {
            "0": "All deterministic (and requested semantic) checks passed",
            "1": "Guardrail violation or missing/failed required check",
            "2": "Invalid CLI arguments, missing files, or Python <3.12",
        },
        "subcommands": [
            {
                "name": "guide",
                "when": "Inspect subcommands, flags, and exit-code contract",
                "example": "uv run <skill>/scripts/knowledge_guard.py guide --json",
            },
            {
                "name": "doctor",
                "when": "Before video/knowledge tasks or on a new machine/OS",
                "example": "uv run <skill>/scripts/knowledge_guard.py doctor --json",
            },
            {
                "name": "verify-gates",
                "when": "Before delivering work governed by an explicit gates.json (L1 regex + L2 semantic rubric/report)",
                "example": "uv run <skill>/scripts/knowledge_guard.py verify-gates --gates path/to/gates.json --input draft.md --emit-rubric rubric.md",
            },
            {
                "name": "check-feedback",
                "when": "Log real-world execution feedback while enforcing >=14-day window, sample_size > 0, and >=2 weak_counter rule",
                "example": "uv run <skill>/scripts/knowledge_guard.py check-feedback --assertion KE-01 --market DE --stage outreach --batch b1 --groups \"A vs B\" --sample-size 20 --window-days 14 --result \"A 0/12\" --verdict weak_counter --log-file feedback.md",
            },
            {
                "name": "check-skill",
                "when": "After creating or editing any SKILL.md directory",
                "example": "uv run <skill>/scripts/knowledge_guard.py check-skill --path path/to/skill-dir",
            },
            {
                "name": "check-anchors",
                "when": "Scan any Markdown knowledge file/folder for redirect URLs, broken text anchors, or privacy leaks (opt-in --check-index for indexed folders)",
                "example": "uv run <skill>/scripts/knowledge_guard.py check-anchors --path path/to/knowledge",
            },
        ],
        "graduation_path": (
            "Currently packaged as a PEP 723 single-file script alongside video-knowledge-ingest. "
            "When subcommands grow, add pyproject.toml [project.scripts] without changing the CLI contract "
            "so Agents can run it unchanged via `uvx` or `uv tool install`."
        ),
        "remedies": [],
    }
    lines = [
        "[knowledge-guard] Agent-first PEP 723 guardrails (Python >= 3.12 via uv run)",
        "Exit codes: 0=pass | 1=guardrail failed | 2=usage/input error",
        "Subcommands: guide | doctor | verify-gates | check-feedback | check-skill | check-anchors",
        "Run `<subcommand> --help` for exact flags, or pass `--json` for machine output.",
    ]
    return _emit(payload, lines, args.json, 0)


def cmd_doctor(args: argparse.Namespace) -> int:
    os_name = platform.system()
    py_ver = platform.python_version()
    uv_bin = shutil.which("uv")
    uv_ver = None
    if uv_bin:
        rc, out, _ = _run_cmd([uv_bin, "--version"])
        uv_ver = out if rc == 0 else None

    v2a_bin = shutil.which("video2agent") or shutil.which("v2a")
    v2a_report: dict[str, Any] | None = None
    v2a_err: str | None = None
    if v2a_bin:
        rc, out, err = _run_cmd([v2a_bin, "doctor", "--json"])
        try:
            v2a_report = json.loads(out) if out else None
        except json.JSONDecodeError:
            v2a_err = err or out or f"exit={rc}"
    else:
        v2a_err = "video2agent CLI not found on PATH"

    ffmpeg_cmd = (
        "winget install Gyan.FFmpeg"
        if os_name == "Windows"
        else ("brew install ffmpeg" if os_name == "Darwin" else "sudo apt install -y ffmpeg")
    )
    remedies: list[str] = []
    if not uv_bin:
        remedies.append("Install uv: https://docs.astral.sh/uv/getting-started/installation/")
    if not v2a_bin:
        remedies.append('uv tool install "video2agent[ocr,browser]"')
        remedies.append(ffmpeg_cmd)
    elif v2a_report:
        checks = {c.get("name"): c for c in (v2a_report.get("checks") or []) if isinstance(c, dict)}
        if not (checks.get("ffmpeg") or {}).get("ok", True):
            remedies.append(ffmpeg_cmd)
        if not (checks.get("rapidocr") or {}).get("ok", True) or not (checks.get("browser") or {}).get("ok", True):
            remedies.append('uv tool install "video2agent[ocr,browser]" --force')
        if not (checks.get("asr_model_cached") or {}).get("ok", True):
            remedies.append("video2agent models download --model small")
        if not (checks.get("bilibili_login") or {}).get("ok", True):
            remedies.append("video2agent biliauth")
        douyin_auth_path = Path.home() / ".video2agent" / "cookies" / "douyin.txt"
        if not douyin_auth_path.is_file():
            remedies.append("video2agent douyin login  # optional for Douyin profile discovery")

    v2a_ok = bool(v2a_bin and v2a_report and v2a_report.get("required_ok", False))
    ok = bool(uv_bin and v2a_ok)
    payload: dict[str, Any] = {
        "ok": ok,
        "os": os_name,
        "python": py_ver,
        "uv": {"path": uv_bin, "version": uv_ver},
        "video2agent_cli": v2a_bin,
        "video2agent_doctor": v2a_report,
        "video2agent_error": v2a_err,
        "remedies": remedies,
    }
    comp_str = "unavailable"
    if v2a_report and isinstance(v2a_report.get("checks"), list):
        comp_str = " | ".join(
            f"{c.get('name')}={'OK' if c.get('ok') else 'MISS'}"
            for c in v2a_report["checks"]
            if isinstance(c, dict)
        )
    lines = [
        f"[doctor] OS={os_name} | Python={py_ver} (>=3.12 OK) | uv={uv_ver or 'MISSING'}",
        f"  video2agent={v2a_bin or 'MISSING'} | required_ok={v2a_ok}",
        f"  components: {comp_str}",
    ]
    if remedies:
        lines.append(f"  remedies: {'; '.join(remedies)}")
    return _emit(payload, lines, args.json, 0 if ok else 1)


def _write_rubric(rubric_path: Path, gates: dict[str, Any], input_path: Path) -> None:
    checks = gates.get("semantic_checks") or []
    domain = gates.get("domain") or gates.get("topic") or rubric_path.stem
    rows = [
        f"# L2 Semantic Review Rubric — {domain}",
        "",
        f"- **Target draft**: `{input_path}`",
        "- **Reviewer protocol**: Read the draft and the cited assertions independently. Do not rubber-stamp keyword hits.",
        '- **Required JSON output schema**: `{"verdicts": [{"id": "...", "status": "pass|fail", "evidence": "...", "reason": "..."}]}`',
        "",
        "## Rules to Audit",
        "",
    ]
    for item in checks:
        rows.extend([
            f"### {item.get('id', '?')} ({item.get('severity', 'hard')})",
            f"- **Rule**: {item.get('rule', '')}",
            f"- **Must verify**: {item.get('must_verify', '')}",
            f"- **Typical false-positive trap**: {item.get('failure_example', '')}",
            "",
        ])
    rubric_path.parent.mkdir(parents=True, exist_ok=True)
    rubric_path.write_text("\n".join(rows), encoding="utf-8")


def cmd_verify_gates(args: argparse.Namespace) -> int:
    gates_path = Path(args.gates)
    input_path = Path(args.input)
    if not gates_path.is_file() or not input_path.is_file():
        return _emit(
            {"ok": False, "error": "Missing --gates or --input file", "remedies": ["Provide existing --gates and --input paths"]},
            [f"[ERROR] File not found: gates={gates_path} input={input_path}"],
            args.json,
            2,
        )
    try:
        gates = json.loads(_read_utf8(gates_path))
    except json.JSONDecodeError as exc:
        return _emit(
            {"ok": False, "error": f"Invalid gates JSON: {exc}", "remedies": [f"Fix JSON syntax in {gates_path}"]},
            [f"[ERROR] Invalid JSON in {gates_path}: {exc}"],
            args.json,
            2,
        )

    draft = _read_utf8(input_path)
    results: list[dict[str, Any]] = []
    l1_fail = 0
    l1_warn = 0
    remedies: list[str] = []

    for rule in gates.get("required_patterns") or []:
        matched = bool(re.search(rule["pattern"], draft, re.MULTILINE))
        results.append({"layer": "L1", "kind": "required", "id": rule["id"], "passed": matched, "description": rule.get("description", "")})
        if not matched:
            l1_fail += 1
            remedies.append(f"{rule['id']}: {rule.get('fix', rule.get('description', ''))}")

    for rule in gates.get("forbidden_patterns") or []:
        hit = bool(re.search(rule["pattern"], draft, re.MULTILINE))
        results.append({"layer": "L1", "kind": "forbidden", "id": rule["id"], "passed": not hit, "description": rule.get("description", "")})
        if hit:
            l1_fail += 1
            remedies.append(f"{rule['id']}: {rule.get('fix', rule.get('description', ''))}")

    for rule in gates.get("conditional_gates") or []:
        triggered = bool(re.search(rule["when_pattern"], draft, re.MULTILINE))
        passed = (not triggered) or bool(re.search(rule["must_match_pattern"], draft, re.MULTILINE))
        results.append({
            "layer": "L1",
            "kind": "conditional",
            "id": rule["id"],
            "triggered": triggered,
            "passed": passed,
            "description": rule.get("description", ""),
        })
        if triggered and not passed:
            l1_fail += 1
            remedies.append(f"{rule['id']}: {rule.get('fix', rule.get('description', ''))}")

    for rule in gates.get("soft_warnings") or []:
        triggered = bool(re.search(rule["when_pattern"], draft, re.MULTILINE))
        passed = (not triggered) or bool(re.search(rule["suggest_pattern"], draft, re.MULTILINE))
        results.append({"layer": "L1", "kind": "soft_warn", "id": rule["id"], "passed": passed, "description": rule.get("description", "")})
        if triggered and not passed:
            l1_warn += 1
            remedies.append(f"{rule['id']} (warn): {rule.get('fix', rule.get('description', ''))}")

    semantic_checks = gates.get("semantic_checks") or []
    if args.emit_rubric:
        _write_rubric(Path(args.emit_rubric), gates, input_path)

    l2_fail = 0
    l2_warn = 0
    semantic_state = "none" if not semantic_checks else "pending"
    verdict_map: dict[str, dict[str, Any]] = {}
    if args.semantic_report:
        rep_path = Path(args.semantic_report)
        if not rep_path.is_file():
            return _emit(
                {"ok": False, "error": f"Semantic report not found: {rep_path}", "remedies": ["Generate verdicts JSON first"]},
                [f"[ERROR] Semantic report not found: {rep_path}"],
                args.json,
                2,
            )
        try:
            rep = json.loads(_read_utf8(rep_path))
        except json.JSONDecodeError as exc:
            return _emit(
                {"ok": False, "error": f"Invalid semantic report JSON: {exc}", "remedies": [f"Fix JSON syntax in {rep_path}"]},
                [f"[ERROR] Invalid semantic report JSON: {exc}"],
                args.json,
                2,
            )
        for v in rep.get("verdicts") or []:
            if isinstance(v, dict) and v.get("id"):
                verdict_map[str(v["id"])] = v

    if semantic_checks:
        if verdict_map:
            for sc in semantic_checks:
                sc_id = str(sc.get("id", ""))
                sev = sc.get("severity", "hard")
                v = verdict_map.get(sc_id)
                if not v:
                    if args.require_semantic and sev == "hard":
                        l2_fail += 1
                        remedies.append(f"{sc_id}: missing verdict in semantic report")
                    else:
                        l2_warn += 1
                    results.append({"layer": "L2", "kind": sev, "id": sc_id, "passed": False, "status": "missing", "rule": sc.get("rule", "")})
                    continue
                status = str(v.get("status", "")).lower()
                passed = status == "pass"
                results.append({
                    "layer": "L2",
                    "kind": sev,
                    "id": sc_id,
                    "passed": passed,
                    "status": status,
                    "rule": sc.get("rule", ""),
                    "reason": v.get("reason", ""),
                })
                if not passed:
                    if sev == "hard":
                        l2_fail += 1
                        remedies.append(f"{sc_id}: {v.get('reason', sc.get('rule', ''))}")
                    else:
                        l2_warn += 1
            semantic_state = "failed" if l2_fail > 0 else "passed"
        elif args.require_semantic:
            l2_fail += len(semantic_checks)
            remedies.append("Run independent L2 reviewer against --emit-rubric output and supply --semantic-report")

    ok = l1_fail == 0 and l2_fail == 0
    payload = {
        "ok": ok,
        "gates_file": str(gates_path),
        "input_file": str(input_path),
        "l1_failures": l1_fail,
        "l1_warnings": l1_warn,
        "semantic_state": semantic_state,
        "l2_failures": l2_fail,
        "l2_warnings": l2_warn,
        "checks": results,
        "remedies": remedies,
    }
    status_label = "PASS" if ok else "FAIL"
    lines = [
        f"[verify-gates] {status_label} | L1_fail={l1_fail} L1_warn={l1_warn} | L2={semantic_state} (L2_fail={l2_fail}) | file={input_path}"
    ]
    for r in results:
        if r["layer"] == "L1":
            tag = "PASS" if r["passed"] else ("WARN" if r["kind"] == "soft_warn" else "FAIL")
            lines.append(f"  [L1:{tag}] {r['id']} ({r['kind']}): {r['description']}")
        else:
            tag = "PASS" if r["passed"] else ("FAIL" if r["kind"] == "hard" else "WARN")
            lines.append(f"  [L2:{tag}] {r['id']} ({r['kind']}): {r.get('reason') or r.get('rule')}")
    if semantic_state == "pending" and semantic_checks:
        lines.append(f"  [L2:PEND] {len(semantic_checks)} semantic check(s) await --semantic-report.")
    return _emit(payload, lines, args.json, 0 if ok else 1)


def cmd_check_feedback(args: argparse.Namespace) -> int:
    remedies: list[str] = []
    if args.sample_size <= 0:
        remedies.append("Provide sample-size > 0 so outcomes include an explicit denominator.")
    if args.window_days < args.min_window_days:
        remedies.append(f"Observe at least {args.min_window_days} days before logging counter-evidence (got {args.window_days}).")
    if remedies:
        return _emit(
            {"ok": False, "error": "Execution feedback rejected", "remedies": remedies},
            [f"[ERROR] Feedback rejected: {'; '.join(remedies)}"],
            args.json,
            1,
        )

    log_path = Path(args.log_file) if args.log_file else None
    prior_counters = 0
    existing = ""
    if log_path and log_path.is_file():
        existing = _read_utf8(log_path)
        blocks = re.split(r"(?=^###\s+EXEC-)", existing, flags=re.MULTILINE)
        for blk in blocks:
            if args.assertion in blk and ("weak_counter" in blk or "弱反例" in blk):
                prior_counters += 1

    total_counters = prior_counters + (1 if args.verdict == "weak_counter" else 0)
    revision_eligible = args.verdict == "weak_counter" and total_counters >= 2
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    seq = len(re.findall(rf"^###\s+EXEC-{re.escape(today_str)}-{re.escape(args.market)}-", existing, re.MULTILINE)) + 1
    exec_id = f"EXEC-{today_str}-{args.market}-{seq:02d}"

    confounders_clean = args.confounders.strip() in ("", "无", "none", "None")
    if not confounders_clean and args.verdict == "weak_counter":
        remedies.append("Confounders present; consider verdict='inconclusive' instead of penalizing confidence.")

    if args.verdict == "support":
        action = "Corroborates assertion; keep status active."
    elif args.verdict == "inconclusive":
        action = "Inconclusive due to sample size or confounders; record only without changing confidence."
    elif revision_eligible:
        action = "Consistent weak_counter across >=2 batches: assertion revision/boundary split is now eligible."
    else:
        action = "Single weak_counter batch: DO NOT rewrite assertion; downgrade confidence 1 step, note counter-example, schedule 90d re-test."

    if log_path and not args.dry_run:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        header = "" if existing else "# Execution Feedback Log\n\n"
        entry = (
            f"### {exec_id}\n\n"
            f"- **assertion**: `{args.assertion}` | **market**: `{args.market}` | **stage**: {args.stage}\n"
            f"- **batch**: {args.batch} | **groups**: {args.groups}\n"
            f"- **sample_size**: {args.sample_size} | **window_days**: {args.window_days} | **verdict**: `{args.verdict}`\n"
            f"- **result**: {args.result}\n"
            f"- **confounders**: {args.confounders}\n"
            f"- **evidence_path**: {args.evidence_path or 'N/A'}\n"
            f"- **revision_eligible**: `{revision_eligible}` | **disposition**: {action}\n\n"
        )
        log_path.write_text(f"{header}{existing}{entry}", encoding="utf-8")

    payload = {
        "ok": True,
        "exec_id": exec_id,
        "assertion": args.assertion,
        "verdict": args.verdict,
        "prior_counters": prior_counters,
        "total_counters": total_counters,
        "revision_eligible": revision_eligible,
        "confounders_present": not confounders_clean,
        "dry_run": args.dry_run,
        "log_file": str(log_path) if log_path else None,
        "disposition": action,
        "remedies": remedies,
    }
    lines = [
        f"[check-feedback] {exec_id} -> {args.assertion} | verdict={args.verdict} | prior_counters={prior_counters} | revision_eligible={revision_eligible}",
        f"  disposition: {action}",
    ]
    return _emit(payload, lines, args.json, 0)


def _audit_single_skill(skill_dir: Path) -> dict[str, Any]:
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        errors.append({"code": "MISSING_SKILL_MD", "detail": f"Missing SKILL.md in {skill_dir}"})
        return {"name": skill_dir.name, "path": str(skill_dir), "lines": 0, "has_openai_yaml": False, "errors": errors, "warnings": warnings}

    content = _read_utf8(skill_md)
    line_count = len(content.splitlines())
    fm = _parse_frontmatter(content)
    fm_name = fm.get("name", "")
    fm_desc = fm.get("description", "")

    if not fm_name:
        errors.append({"code": "MISSING_NAME", "detail": "YAML frontmatter missing `name`."})
    else:
        if fm_name != skill_dir.name:
            errors.append({"code": "SKILL_NAME_MISMATCH", "detail": f"Frontmatter name `{fm_name}` != directory `{skill_dir.name}`."})
        if not _KEBAB_RE.match(fm_name) or len(fm_name) > 64:
            errors.append({"code": "INVALID_SKILL_NAME", "detail": f"`{fm_name}` must be lowercase ASCII kebab-case (<=64 chars)."})

    if len(fm_desc) < 20:
        errors.append({"code": "SKILL_DESC_TOO_SHORT", "detail": "Frontmatter `description` must be >= 20 chars explaining when to trigger."})

    if line_count > 300:
        errors.append({"code": "SKILL_TOO_LONG", "detail": f"SKILL.md is {line_count} lines (hard limit 300; move details to references/)."})
    elif line_count > 200:
        warnings.append({"code": "SKILL_LONG_WARN", "detail": f"SKILL.md is {line_count} lines (recommended <= 200)."})

    for m in _MD_LINK_RE.finditer(content):
        raw_target = m.group(1)
        if raw_target.startswith(("http://", "https://", "mailto:", "file://", "#")):
            continue
        rel_path = raw_target.split("#", 1)[0]
        if rel_path and not (skill_dir / rel_path).exists():
            errors.append({"code": "BROKEN_REL_LINK", "detail": f"Relative link target missing: `{raw_target}`"})

    for f in skill_dir.rglob("*"):
        if not f.is_file() or f.suffix.lower() not in {".md", ".yaml", ".yml", ".json", ".py", ".sh", ".ps1"}:
            continue
        if f.name.startswith("test_"):
            continue
        rel = str(f.relative_to(skill_dir)).replace("\\", "/")
        for issue in _find_hygiene_issues(_read_utf8(f), f"{skill_dir.name}/{rel}"):
            if issue["code"] in {"PRIVACY_OR_PATH_LEAK", "REDIRECT_URL"}:
                errors.append({"code": issue["code"], "detail": f"{issue['location']}: {issue['detail']}"})

    has_openai = (skill_dir / "agents" / "openai.yaml").is_file()
    return {
        "name": fm_name or skill_dir.name,
        "path": str(skill_dir),
        "lines": line_count,
        "has_openai_yaml": has_openai,
        "errors": errors,
        "warnings": warnings,
    }


def cmd_check_skill(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if not target.exists():
        return _emit(
            {"ok": False, "error": f"Path not found: {target}", "remedies": ["Pass an existing skill directory"]},
            [f"[ERROR] Path not found: {target}"],
            args.json,
            2,
        )
    if (target / "SKILL.md").is_file():
        skill_dirs = [target]
    else:
        children = [d for d in sorted(target.iterdir()) if d.is_dir() and (d / "SKILL.md").is_file()]
        skill_dirs = children if children else [target]

    reports = [_audit_single_skill(sd) for sd in skill_dirs]
    err_count = sum(len(r["errors"]) for r in reports)
    warn_count = sum(len(r["warnings"]) for r in reports)
    ok = err_count == 0
    remedies = [e["detail"] for r in reports for e in r["errors"]]

    lines = [f"[check-skill] skills={len(reports)} | ERROR={err_count} | WARN={warn_count}"]
    for r in reports:
        status = "OK" if not r["errors"] else "FAIL"
        openai_tag = " +openai.yaml" if r["has_openai_yaml"] else ""
        lines.append(f"  - {r['name']} ({r['lines']} lines{openai_tag}) -> {status}")
        for e in r["errors"]:
            lines.append(f"    [ERROR] ({e['code']}) {e['detail']}")
        for w in r["warnings"]:
            lines.append(f"    [WARN ] ({w['code']}) {w['detail']}")

    return _emit(
        {"ok": ok, "skills": reports, "error_count": err_count, "warning_count": warn_count, "remedies": remedies},
        lines,
        args.json,
        0 if ok else 1,
    )


def _check_index_coverage(index_path: Path, knowledge_dir: Path) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, int]]:
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    index_text = _read_utf8(index_path)
    idx_lines = len(index_text.splitlines())
    if idx_lines > 100:
        errors.append({"code": "INDEX_TOO_LONG", "location": index_path.name, "detail": f"Index has {idx_lines} lines (>100 hard limit)."})
    elif idx_lines > 80:
        warnings.append({"code": "INDEX_LONG_WARN", "location": index_path.name, "detail": f"Index has {idx_lines} lines (>80 warn threshold)."})

    table_ids: set[str] = set()
    for line in index_text.splitlines():
        if line.lstrip().startswith("|"):
            table_ids.update(_KE_ID_RE.findall(line))

    doc_ids: set[str] = set()
    archived_ids: set[str] = set()
    for md_file in sorted(knowledge_dir.glob("*-知识-*.md")):
        txt = _read_utf8(md_file)
        sections = re.split(r"(?=^##\s+KE-[A-Z]+-\d+\b)", txt, flags=re.MULTILINE)
        for sec in sections:
            m = _KE_HEADING_RE.match(sec)
            if not m:
                continue
            ke_id = m.group(1)
            if re.search(r"\*\*状态\*\*：\s*(?:archived|superseded_by)", sec):
                archived_ids.add(ke_id)
            else:
                doc_ids.add(ke_id)

    missing_in_index = sorted(doc_ids - table_ids)
    dangling_in_index = sorted(table_ids - doc_ids - archived_ids)
    for ke_id in missing_in_index:
        errors.append({"code": "UNINDEXED_ASSERTION", "location": index_path.name, "detail": f"Assertion {ke_id} missing from index table."})
    for ke_id in dangling_in_index:
        errors.append({"code": "DANGLING_INDEX_ID", "location": index_path.name, "detail": f"Index references nonexistent {ke_id}."})

    stats = {"index_lines": idx_lines, "active_assertions": len(doc_ids), "archived_assertions": len(archived_ids)}
    return errors, warnings, stats


def cmd_check_anchors(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if not target.exists():
        return _emit(
            {"ok": False, "error": f"Path not found: {target}", "remedies": ["Pass an existing file or directory"]},
            [f"[ERROR] Path not found: {target}"],
            args.json,
            2,
        )
    if target.is_file():
        md_files = [target]
    else:
        md_files = [
            f for f in sorted(target.rglob("*.md"))
            if not any(part.startswith(".") for part in f.relative_to(target).parts)
        ]

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    video_anchors = 0
    text_anchors = 0
    stale_hits = 0

    for md in md_files:
        rel = md.name if target.is_file() else str(md.relative_to(target)).replace("\\", "/")
        txt = _read_utf8(md)
        video_anchors += len(_VIDEO_ANCHOR_RE.findall(txt))
        text_anchors += len(_TEXT_VALID_RE.findall(txt))
        stale_hits += len(_STALE_RE.findall(txt))
        errors.extend(_find_hygiene_issues(txt, rel))

    index_stats: dict[str, int] | None = None
    if args.check_index:
        idx_path = Path(args.check_index)
        if not idx_path.is_file():
            return _emit(
                {"ok": False, "error": f"Index file not found: {idx_path}", "remedies": ["Pass a valid --check-index path"]},
                [f"[ERROR] Index file not found: {idx_path}"],
                args.json,
                2,
            )
        i_err, i_warn, index_stats = _check_index_coverage(idx_path, idx_path.parent)
        errors.extend(i_err)
        warnings.extend(i_warn)

    ok = len(errors) == 0
    remedies = [f"{e['location']}: {e['detail']}" for e in errors]
    lines = [
        f"[check-anchors] files={len(md_files)} | video_anchors={video_anchors} | text_anchors={text_anchors} | stale_mentions={stale_hits} | ERROR={len(errors)} | WARN={len(warnings)}"
    ]
    if index_stats:
        lines.append(
            f"  index: {index_stats['index_lines']}/100 lines | active_assertions={index_stats['active_assertions']} | archived={index_stats['archived_assertions']}"
        )
    for e in errors:
        lines.append(f"  [ERROR] ({e['code']}) {e['location']}: {e['detail']}")
    for w in warnings:
        lines.append(f"  [WARN ] ({w['code']}) {w['location']}: {w['detail']}")

    return _emit(
        {
            "ok": ok,
            "files_scanned": len(md_files),
            "video_anchors": video_anchors,
            "text_anchors": text_anchors,
            "stale_mentions": stale_hits,
            "index_stats": index_stats,
            "errors": errors,
            "warnings": warnings,
            "remedies": remedies,
        },
        lines,
        args.json,
        0 if ok else 1,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knowledge_guard.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Lightweight, layout-agnostic deterministic guardrails for Video & Text Knowledge Engineering.\n"
            "Run cleanly with `uv run <script>` on Python >= 3.12 (zero repo directory assumptions).\n"
            "Exit codes: 0=pass, 1=guardrail check failed, 2=usage/input error."
        ),
        epilog=(
            "Examples:\n"
            "  uv run knowledge_guard.py guide --json\n"
            "  uv run knowledge_guard.py doctor\n"
            "  uv run knowledge_guard.py verify-gates --gates gates.json --input draft.md --emit-rubric rubric.md\n"
            "  uv run knowledge_guard.py check-skill --path path/to/my-skill\n"
            "  uv run knowledge_guard.py check-anchors --path path/to/notes"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_guide = sub.add_parser("guide", help="Print structured Agent usage & exit-code contract")
    p_guide.add_argument("--json", action="store_true", help="Emit JSON output")
    p_guide.set_defaults(func=cmd_guide)

    p_doc = sub.add_parser("doctor", help="Check uv, Python >=3.12, and video2agent readiness")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output")
    p_doc.set_defaults(func=cmd_doctor)

    p_ver = sub.add_parser("verify-gates", help="Run L1 regex + L2 semantic audit checks against an explicit gates.json")
    p_ver.add_argument("--gates", required=True, help="Path to gates.json")
    p_ver.add_argument("--input", required=True, help="Path to draft deliverable Markdown")
    p_ver.add_argument("--emit-rubric", help="Write L2 semantic review rubric Markdown here")
    p_ver.add_argument("--semantic-report", help="JSON verdicts from independent semantic reviewer")
    p_ver.add_argument("--require-semantic", action="store_true", help="Fail unless all hard semantic_checks passed")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ver.set_defaults(func=cmd_verify_gates)

    p_fb = sub.add_parser("check-feedback", help="Validate execution feedback (n>0, window>=14d, >=2 batches before revision)")
    p_fb.add_argument("--assertion", required=True, help="Assertion or rule identifier")
    p_fb.add_argument("--market", required=True, help="Target market code (e.g., DE, US, GLOBAL)")
    p_fb.add_argument("--stage", required=True, help="Workflow stage")
    p_fb.add_argument("--batch", required=True, help="Batch date/label")
    p_fb.add_argument("--groups", required=True, help="Comparison groups description")
    p_fb.add_argument("--sample-size", type=int, required=True, help="Positive sample denominator (n > 0)")
    p_fb.add_argument("--window-days", type=int, required=True, help="Observation window in days (>= min-window-days)")
    p_fb.add_argument("--result", required=True, help="Observed metrics with denominator")
    p_fb.add_argument("--verdict", required=True, choices=["support", "weak_counter", "inconclusive"], help="Batch verdict")
    p_fb.add_argument("--confounders", default="none", help="Confounding factors present")
    p_fb.add_argument("--evidence-path", default="", help="Reference to raw outcome log/CSV")
    p_fb.add_argument("--min-window-days", type=int, default=14, help="Minimum observation window days (default: 14)")
    p_fb.add_argument("--log-file", help="Optional Markdown file to read prior counters and append log")
    p_fb.add_argument("--dry-run", action="store_true", help="Validate without modifying --log-file")
    p_fb.add_argument("--json", action="store_true", help="Emit JSON output")
    p_fb.set_defaults(func=cmd_check_feedback)

    p_sk = sub.add_parser("check-skill", help="Audit SKILL.md compliance (naming, links, size, hygiene)")
    p_sk.add_argument("--path", required=True, help="Skill directory (or folder of skills)")
    p_sk.add_argument("--json", action="store_true", help="Emit JSON output")
    p_sk.set_defaults(func=cmd_check_skill)

    p_an = sub.add_parser("check-anchors", help="Scan Markdown files for redirect URLs, bad anchors, or privacy leaks")
    p_an.add_argument("--path", required=True, help="Markdown file or directory to inspect")
    p_an.add_argument("--check-index", help="Optional opt-in index.md path for bidirectional KE-* coverage")
    p_an.add_argument("--json", action="store_true", help="Emit JSON output")
    p_an.set_defaults(func=cmd_check_anchors)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
