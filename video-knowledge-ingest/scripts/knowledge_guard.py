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
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote

if sys.version_info < (3, 12):
    sys.stderr.write(
        f"[ERROR] Python >= 3.12 required (running {sys.version.split()[0]}). "
        f'Run with: uv run "{__file__}" ...\n'
    )
    sys.exit(2)

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

__version__ = "0.4.0"

_CARD_VALID_DOMAINS = frozenset({
    "prospecting",
    "outreach",
    "negotiation",
    "sourcing",
    "fulfillment",
    "compliance",
})
_CARD_VALID_BUSINESS_STAGES = frozenset({"stage_0_1", "stage_1_10", "stage_10_100"})
_CARD_VALID_STATUSES = frozenset({"active", "superseded", "deprecated"})
_CARD_MAX_BODY_CHARS = 500
_CARD_INDEX_MAX_BYTES = 2560
_CARD_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_VALID_LEDGER_STATUSES = (
    "ingested",
    "reviewed_no_delta",
    "deferred",
    "skipped",
    "rejected_rule",
    "retired",
)
_SKILL_WARN_BYTES = 14_000
_SKILL_HARD_BYTES = 24_000
_SKILL_MAX_LINE_CHARS = 700
_SKILL_HARD_LINE_CHARS = 1_200
_NEG_BOUNDARY_RE = re.compile(
    r"(?:do\s+not|don't|not\s+for|never\s+use|avoid\b|instead\s+of|不要|不适用|不用于|切勿|严禁|仅用于|而非|排除)",
    re.IGNORECASE,
)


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
_TEXT_VALID_RE = re.compile(r"\[TEXT\s+[A-Za-z0-9_.-]+\s+§\s+.+?@\s+(\d{4}-\d{2}-\d{2})\]")
_VIDEO_ANCHOR_RE = re.compile(r"\[[^\]]+@\s*\d{1,2}:\d{2}(?::\d{2})?\]")
_ANY_VIDEO_AT_TS_RE = re.compile(r"@\s*\d{1,2}:\d{2}(?::\d{2})?")
_BACKTICK_VIDEO_ANCHOR_RE = re.compile(r"`[^`\n]*@\s*\d{1,2}:\d{2}(?::\d{2})?`")
_NATIVE_CHECK_RE = re.compile(r"\b(?:node|python|uv run|npm|pnpm|pytest)\s+[^\n\r`'\";|]+")
_SOURCE_TOKEN_RE = re.compile(r"(?:BV[0-9A-Za-z]{6,}|(?<!\d)\d{15,22}(?!\d))")
_STALE_RE = re.compile(r"\bstale\b", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_IMAGE_SINGLE_WARN_BYTES = 512_000
_IMAGE_DOC_WARN_BYTES = 2_097_152
_KE_HEADING_RE = re.compile(r"^##\s+(KE-[A-Z]+-\d+)\b", re.MULTILINE)
_KE_ID_RE = re.compile(r"\bKE-[A-Z]+-\d+\b")
_KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SELF_REVIEWERS = {"", "self", "drafter", "author", "same-agent", "same_agent", "writer", "auto", "none"}
_IGNORED_SCAN_DIRS = frozenset({"node_modules", "dist", "build", "releases", "__pycache__", "venv", "target", "vendor", "coverage"})


def _read_utf8(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _emit(payload: dict[str, Any], lines: list[str], as_json: bool, exit_code: int) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in lines:
            print(line)
    return exit_code


def _run_cmd(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kwargs,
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
        if "<源ID>" in tag or "源ID §" in tag or "<ID>" in tag or "..." in tag or "<条款" in tag:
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
        "cli": "knowledge-guard",
        "version": __version__,
        "runtime": "uv tool / uv run (PEP 723, Python >=3.12)",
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
                "example": "knowledge-guard guide --json",
            },
            {
                "name": "doctor",
                "when": "Before video/knowledge tasks or on a new machine/OS",
                "example": "knowledge-guard doctor --json",
            },
            {
                "name": "setup-repo",
                "when": "Idempotently wire AGENTS.md (matching repo language), CLAUDE.md, .gitignore allowlist, and .agents/skills mirror without creating blank folders",
                "example": "knowledge-guard setup-repo --root .",
            },
            {
                "name": "triage-ledger",
                "when": "Record/filter/list/prune ingested, reviewed_no_delta, deferred, skipped, rejected_rule, or retired videos in .agents/.video-triage-ledger.json",
                "example": "knowledge-guard triage-ledger --action filter --ids 7711320421387518955 BV1STumzxEfN",
            },
            {
                "name": "inspect-dsh-memory",
                "when": "Read only .dsh-project-memory/insights.json (never shards/) with strict hit/confidence/length caps to promote durable rules across Agents",
                "example": "knowledge-guard inspect-dsh-memory --root .",
            },
            {
                "name": "verify-gates",
                "when": "Before delivering work governed by an explicit gates.json (L1 regex + L2 semantic rubric/report)",
                "example": "knowledge-guard verify-gates --gates path/to/gates.json --input draft.md --emit-rubric rubric.md",
            },
            {
                "name": "check-feedback",
                "when": "Log real-world execution feedback while enforcing >=14-day window, sample_size > 0, and >=2 weak_counter rule",
                "example": "knowledge-guard check-feedback --assertion KE-01 --market DE --stage outreach --batch b1 --groups \"A vs B\" --sample-size 20 --window-days 14 --result \"A 0/12\" --verdict weak_counter --log-file feedback.md",
            },
            {
                "name": "check-skill",
                "when": "After creating or editing any SKILL.md directory (checks naming, size/wall-of-text bloat, orphan references, and with --repo-root verifies .gitignore tracking & live execution wiring)",
                "example": "knowledge-guard check-skill --path .agents/skills --repo-root . --strict-tracking --strict-wiring --strict-quality",
            },
            {
                "name": "check-anchors",
                "when": "Scan Markdown files for redirect URLs, broken/aged anchors, privacy leaks, and optional --ledger 1:1 source-doc coverage",
                "example": "knowledge-guard check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage",
            },
            {
                "name": "check-cards",
                "when": "Validate Stage-Gated atomic playbook cards (playbooks/cards/<domain>/<card_id>.md), supersedes hygiene, <=500-char body cap, and <=2.5KB playbooks/INDEX.md dormant isolation",
                "example": "knowledge-guard check-cards --path playbooks/cards --active-stage stage_0_1",
            },
            {
                "name": "check-handoff",
                "when": "Verify post-learning wrap-up grounds on live repo status, audits active execution stack (prompts/skills/scripts), and includes Gap Fixes & Low-Cost Experiments",
                "example": "knowledge-guard check-handoff --report 项目管理/阶段复盘与下一步计划.md --section 本轮复盘 --repo-root . --strict",
            },
            {
                "name": "hook-stop",
                "when": "Dual-host Stop lifecycle hook (Antigravity + Claude Code) guarding uncommitted learning edits until check-handoff passes",
                "example": "knowledge-guard hook-stop",
            },
        ],
        "packaging": (
            "Packaged via root pyproject.toml (`knowledge-guard` / `kguard`): install globally with "
            "`uv tool install \"git+https://github.com/deerdeerdeerdee/my-skills.git\"` and upgrade with "
            "`uv tool upgrade knowledge-guard`. The PEP 723 script invocation "
            "(`uv run <skill>/scripts/knowledge_guard.py`) remains supported as a fallback."
        ),
        "remedies": [],
    }
    lines = [
        "[knowledge-guard] Agent-first PEP 723 guardrails (Python >= 3.12 via uv run)",
        "Exit codes: 0=pass | 1=guardrail failed | 2=usage/input error",
        "Subcommands: guide | doctor | setup-repo | triage-ledger | inspect-dsh-memory | verify-gates | check-feedback | check-skill | check-anchors | check-cards | check-handoff | hook-stop",
        "Run `<subcommand> --help` for exact flags, or pass `--json` for machine output.",
    ]
    return _emit(payload, lines, args.json, 0)


def _check_v2a_local_asr_compat(v2a_report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Detect PyAV >=17 vs faster-whisper metadata_errors incompatibility in video2agent venv."""
    if not v2a_report:
        return None
    checks = {c.get("name"): c for c in (v2a_report.get("checks") or []) if isinstance(c, dict)}
    if not (checks.get("faster_whisper") or {}).get("ok"):
        return None
    v2a_py = ((v2a_report.get("python") or {}).get("executable") or "").strip()
    if not v2a_py:
        return None
    probe = (
        "import inspect, io, json, av, faster_whisper, faster_whisper.audio\n"
        "needs_kw = 'metadata_errors' in inspect.getsource(faster_whisper.audio.decode_audio)\n"
        "supports_kw = True\n"
        "if needs_kw:\n"
        "    try:\n"
        "        with av.open(io.BytesIO(b''), mode='r', metadata_errors='ignore'):\n"
        "            pass\n"
        "    except TypeError as exc:\n"
        "        if 'metadata_errors' in str(exc):\n"
        "            supports_kw = False\n"
        "    except Exception:\n"
        "        pass\n"
        "print(json.dumps({'ok': (not needs_kw) or supports_kw, "
        "'av_version': getattr(av, '__version__', '?'), "
        "'faster_whisper_version': getattr(faster_whisper, '__version__', '?'), "
        "'supports_metadata_errors': supports_kw}))\n"
    )
    rc, out, err = _run_cmd([v2a_py, "-c", probe])
    if rc == 0 and out:
        try:
            data = json.loads(out.splitlines()[-1])
            data["python"] = v2a_py
            return data
        except json.JSONDecodeError:
            pass
    return {"ok": True, "skipped": True, "detail": err or f"probe_rc={rc}", "python": v2a_py}


def _collect_doctor_status() -> tuple[bool, dict[str, Any], list[str]]:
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
        remedies.append('uv tool install --with "av<17" "video2agent[asr,fast-asr,ocr,browser]"')
        remedies.append(ffmpeg_cmd)
    elif v2a_report:
        checks = {c.get("name"): c for c in (v2a_report.get("checks") or []) if isinstance(c, dict)}
        if not (checks.get("ffmpeg") or {}).get("ok", True):
            remedies.append(ffmpeg_cmd)
        asr_runtime_checks = [checks[k] for k in ("sensevoice", "fast_asr", "faster_whisper") if k in checks]
        asr_runtime_ok = True if not asr_runtime_checks else any(c.get("ok", False) for c in asr_runtime_checks)
        if (
            not asr_runtime_ok
            or not (checks.get("rapidocr") or {}).get("ok", True)
            or not (checks.get("browser") or {}).get("ok", True)
        ):
            remedies.append('uv tool install --with "av<17" "video2agent[asr,fast-asr,ocr,browser]" --force')
        asr_model_ok = (checks.get("asr_model_cached") or {}).get("ok", True) or (
            checks.get("asr_model_fallback") or {}
        ).get("ok", False)
        if not asr_model_ok:
            remedies.append("video2agent models setup")
        if not (checks.get("bilibili_login") or {}).get("ok", True):
            remedies.append("video2agent biliauth")
        douyin_auth_path = Path.home() / ".video2agent" / "cookies" / "douyin.txt"
        douyin_profile_dir = Path.home() / ".video2agent" / "browser-profiles" / "douyin"
        if not douyin_auth_path.is_file() and not douyin_profile_dir.is_dir():
            remedies.append("video2agent douyin login  # optional for Douyin profile discovery")

    local_asr_compat = _check_v2a_local_asr_compat(v2a_report)
    if local_asr_compat and not local_asr_compat.get("ok", True):
        remedies.append(f'uv pip install --python "{local_asr_compat.get("python", "")}" "av<17"')

    kg_bin = shutil.which("knowledge-guard") or shutil.which("kguard")
    v2a_ok = bool(v2a_bin and v2a_report and v2a_report.get("required_ok", False))
    compat_ok = True if local_asr_compat is None else bool(local_asr_compat.get("ok", True))
    ok = bool(uv_bin and v2a_ok and compat_ok)
    payload: dict[str, Any] = {
        "ok": ok,
        "os": os_name,
        "python": py_ver,
        "uv": {"path": uv_bin, "version": uv_ver},
        "knowledge_guard_cli": kg_bin,
        "video2agent_cli": v2a_bin,
        "video2agent_doctor": v2a_report,
        "video2agent_error": v2a_err,
        "local_asr_compat": local_asr_compat,
        "remedies": remedies,
    }
    comp_str = "unavailable"
    if v2a_report and isinstance(v2a_report.get("checks"), list):
        comp_str = " | ".join(
            f"{c.get('name')}={'OK' if c.get('ok') else 'MISS'}"
            for c in v2a_report["checks"]
            if isinstance(c, dict)
        )
    if local_asr_compat and not local_asr_compat.get("skipped"):
        comp_str += f" | pyav_compat={'OK' if compat_ok else 'MISMATCH'}(av={local_asr_compat.get('av_version', '?')})"
    lines = [
        f"[doctor] OS={os_name} | Python={py_ver} (>=3.12 OK) | uv={uv_ver or 'MISSING'}",
        f"  video2agent={v2a_bin or 'MISSING'} | required_ok={v2a_ok} | local_asr_compat={compat_ok}",
        f"  components: {comp_str}",
    ]
    if remedies:
        lines.append(f"  remedies: {'; '.join(remedies)}")
    return ok, payload, lines


def cmd_doctor(args: argparse.Namespace) -> int:
    ok, payload, lines = _collect_doctor_status()
    return _emit(payload, lines, args.json, 0 if ok else 1)


_PIPELINE_RULES_EN = """## Video & Primary-Text Knowledge Pipeline

- Distilling videos/primary texts: load `video-knowledge-ingest` first; inspect repo docs and execution skills before writing.
- Separate L1/L2/L3 cleanly: keep L1 execution docs/skills minimal and plain-language (no framework jargon), store L2 human-reading illustrated docs under repo-root `视频学习/` (excluded from default daily context, used by humans and as an Agent cross-machine detail cache via Git/GitHub), and treat `~/.video2agent/` raw media as a short-term rolling cache (14–30 days / 10–15 GB cap, clear media keep text index) with cloud backup (Drive/OneDrive) strictly optional. Present rule conflicts via a 5-part decision card.
- After distilling into the repository, inspect live project status/queues and the active execution stack (`prompts/`, skills, scripts), output a 4-bucket handoff (**Already Applied** / **Gap Fixes & Low-Cost Experiments** / **Staged for Trigger** / **Owner Sign-Off Needed** — forbidding archive-only closure), and pass `knowledge-guard check-handoff`.
- Treat retained knowledge as a supplement, never replacing base world knowledge; cite `[TEXT <ID> § ... @ YYYY-MM-DD]` for policy/legal rules.
- Verify with `knowledge-guard` (install globally via `uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git"`, or fallback `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py`: `check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage`, `check-skill --path .agents/skills --repo-root .`) plus native repo checks. On a fresh clone, restore generic skills with `npx --yes skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator --copy -y`.
- Classify and verify created/updated skills explicitly: allowlist repo-bound skills under `.agents/skills/<name>/` in `.gitignore` (so `git clone` migrates them), promote reusable domain-agnostic skills to `my-skills`, and follow `skill-authoring.md` tiers to invoke `skill-creator` (`auto` mode by default) on new skills or major rewrites.
- If a subagent returns `L2_PENDING_ROOT_REVIEW`, the Root Agent must dispatch an independent read-only L2 reviewer and pass `verify-gates --require-semantic` before release.
- Treat `.dsh-project-memory/` as a local cache only; promote durable cross-Agent insights via `inspect-dsh-memory` into tracked repo files.
"""

_PIPELINE_RULES_ZH = """## 视频与文档学习规则

- 学视频或外部文章前先加载 `video-knowledge-ingest`，看懂本仓目录再动笔。
- 分清三层定位：日常干活只读 L1 执行文档与技能，给人复习的 L2 图文源文档统一放根目录 `视频学习/`（默认不进日常上下文，靠 Git 随仓保存即可，跨端回查细节时再按需打开），本机 `~/.video2agent/` 原片只作 14–30 天短期缓存（清媒体留文字索引），云盘冷备纯属可选，没连 Drive 或 OneDrive 直接跳过。
- 每次视频或外部资料学习落仓后，必须先对照项目现状与在途队列、同步核查实际执行栈（`prompts/`、项目技能与脚本），按「已顺手落地 / 当下查漏补缺与探索小实验 / 已备好待触发 / 需人拍板」四栏交账并通过 `knowledge-guard check-handoff`（严禁只把写完文档当收尾）。
- 跟着本仓原有大白话写，不套工程黑话，与现行铁律冲突时列清依据发决策卡请人拍板。
- 收尾用 `knowledge-guard`（全局装 `uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git"`，或回退 `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py`）复核（含 `check-anchors --ledger` 覆盖检查与 `check-skill --repo-root .` 防丢检查），并跑通本仓既有校验。新克隆缺目录时先跑 `npx --yes skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator --copy -y` 装回本地。
- 技能分流与验收：绑定本仓业务的项目专属技能放在 `.agents/skills/<技能名>/` 并加入 `.gitignore` 白名单随仓迁移，剔除私域后可跨项目复用的通用技能上收进 `my-skills`。新建或大改核心逻辑的技能时，按 `skill-authoring.md` 分级按需调用 `skill-creator`（默认 `auto` 模式）跑 A/B 验收，小补丁只跑 `check-skill`。
- 子代理若回传 `L2_PENDING_ROOT_REVIEW`，必须由主会话派只读子代理审完并跑过 `verify-gates --require-semantic` 才算放行。
- `.dsh-project-memory/` 只作本地缓存。跨端通用经验用 `inspect-dsh-memory` 挑出后写进正文。
"""

_GITIGNORE_ALLOWLIST_BLOCK = (
    "# Local agent/tooling state (keep project-owned workspace skills tracked)\n"
    ".agents/*\n"
    "!.agents/skills/\n"
    ".agents/skills/*\n"
    "# Add project-owned skills below, e.g.: !.agents/skills/<your-skill>/\n"
    "skills-lock.json\n"
    "*-workspace/"
)


def _prefers_chinese(root: Path) -> bool:
    for candidate in (root / "AGENTS.md", root / "README.md"):
        if candidate.is_file() and re.search(r"[\u4e00-\u9fff]", _read_utf8(candidate)):
            return True
    return False


def _detect_native_checks(root: Path) -> list[str]:
    detected: list[str] = []
    seen: set[str] = set()
    for candidate in (root / "AGENTS.md", root / "README.md"):
        if not candidate.is_file():
            continue
        for match in _NATIVE_CHECK_RE.finditer(_read_utf8(candidate)):
            cmd = match.group(0).strip().rstrip(".,;:")
            if (
                "knowledge_guard.py" in cmd
                or "knowledge-guard" in cmd
                or "skills add" in cmd
                or "uv tool" in cmd
            ):
                continue
            if cmd not in seen:
                seen.add(cmd)
                detected.append(cmd)
    return detected


def _wire_instruction_file(path: Path, rules_block: str, dry_run: bool, upgrade: bool = False) -> str:
    if path.is_file():
        text = _read_utf8(path)
        sec_re = re.compile(
            r"^(## (?:(\d+)\.\s+)?(?:Video & Primary-Text Knowledge Pipeline|视频与文档学习规则)\b.*?)(?=^## |\Z)",
            re.MULTILINE | re.DOTALL,
        )
        m = sec_re.search(text)
        if m or "knowledge_guard.py" in text or "knowledge-guard" in text:
            if not upgrade or not m:
                return "already_wired"
            existing_num = m.group(2)
            upgraded_block = (
                re.sub(r"^## ", f"## {existing_num}. ", rules_block.strip(), count=1)
                if existing_num
                else rules_block.strip()
            )
            tail_ws = "\n\n" if m.end() < len(text) else "\n"
            candidate = text[: m.start()] + upgraded_block + tail_ws + text[m.end() :]
            if candidate.rstrip() == text.rstrip():
                return "already_wired"
            if not dry_run:
                path.write_text(candidate.rstrip() + "\n", encoding="utf-8")
            return "upgraded"
        nums = [int(match.group(1)) for match in re.finditer(r"^## (\d+)\.\s+", text, re.MULTILINE)]
        effective_block = (
            re.sub(r"^## ", f"## {max(nums) + 1}. ", rules_block, count=1) if nums else rules_block
        )
        sep = "\n\n" if text.strip() else ""
        new_text = f"{text.rstrip()}{sep}{effective_block}" if text.strip() else f"# Agent Notes\n\n{effective_block}"
        if not dry_run:
            path.write_text(new_text, encoding="utf-8")
        return "updated"
    if not dry_run:
        path.write_text(f"# Agent Notes\n\n{rules_block}", encoding="utf-8")
    return "created"


def _wire_gitignore(path: Path, dry_run: bool) -> str:
    if path.is_file():
        text = _read_utf8(path)
        if "!.agents/skills/" in text:
            if "skills-lock.json" not in text:
                new_text = f"{text.rstrip()}\nskills-lock.json\n"
                if not dry_run:
                    path.write_text(new_text, encoding="utf-8")
                return "added_skills_lock"
            return "already_configured"
        plain_agent_re = re.compile(r"^[ \t]*\.agents/?[ \t]*$", re.MULTILINE)
        if plain_agent_re.search(text):
            new_text = plain_agent_re.sub(_GITIGNORE_ALLOWLIST_BLOCK, text, count=1)
            status = "upgraded"
        else:
            sep = "\n\n" if text.strip() else ""
            new_text = f"{text.rstrip()}{sep}{_GITIGNORE_ALLOWLIST_BLOCK}\n"
            status = "appended"
        if "skills-lock.json" not in new_text:
            new_text = f"{new_text.rstrip()}\nskills-lock.json\n"
        if not dry_run:
            path.write_text(new_text, encoding="utf-8")
        return status
    if not dry_run:
        path.write_text(f"{_GITIGNORE_ALLOWLIST_BLOCK}\n", encoding="utf-8")
    return "created"


def _heal_claude_skills(root: Path, dry_run: bool, upgrade: bool = False) -> tuple[list[str], list[str]]:
    healed_to_agents: list[str] = []
    refreshed_claude: list[str] = []
    for name in ("video2agent-cli", "video-knowledge-ingest", "knowledge-kit-bootstrap", "skill-creator"):
        src = root / ".claude" / "skills" / name
        dst = root / ".agents" / "skills" / name
        if (src / "SKILL.md").is_file() and not (dst / "SKILL.md").is_file():
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            healed_to_agents.append(name)
        elif upgrade and (dst / "SKILL.md").is_file() and (src / "SKILL.md").is_file():
            skill_diff = _read_utf8(dst / "SKILL.md") != _read_utf8(src / "SKILL.md")
            script_diff = False
            for rel_script in ("scripts/knowledge_guard.py", "scripts/aggregate_benchmark.py"):
                s_dst = dst / rel_script
                s_src = src / rel_script
                if s_dst.is_file() and (not s_src.is_file() or _read_utf8(s_dst) != _read_utf8(s_src)):
                    script_diff = True
                    break
            if skill_diff or script_diff:
                if not dry_run:
                    shutil.rmtree(src)
                    shutil.copytree(dst, src, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                refreshed_claude.append(name)
    return healed_to_agents, refreshed_claude


def _default_commands_src() -> Path:
    here = Path(__file__).resolve()
    candidates = [here.parent / "knowledge_guard_data" / "commands"]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "knowledge-kit-bootstrap" / "commands")
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[-1]


def cmd_setup_repo(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if not root.is_dir():
        return _emit(
            {"ok": False, "error": f"Root directory not found: {root}", "remedies": ["Pass an existing repository root"]},
            [f"[ERROR] Root directory not found: {root}"],
            args.json,
            2,
        )

    lang = "zh" if _prefers_chinese(root) else "en"
    rules_block = _PIPELINE_RULES_ZH if lang == "zh" else _PIPELINE_RULES_EN
    changes: dict[str, Any] = {}
    changes["language"] = lang
    agents_md = root / "AGENTS.md"
    orig_agents = _read_utf8(agents_md) if agents_md.is_file() else None
    changes["AGENTS.md"] = _wire_instruction_file(agents_md, rules_block, args.dry_run, upgrade=args.upgrade)
    claude_md = root / "CLAUDE.md"
    if claude_md.is_file():
        claude_txt = _read_utf8(claude_md)
        if (
            orig_agents is not None
            and claude_txt != orig_agents
            and "AGENTS.md" in claude_txt
            and "knowledge_guard.py" not in claude_txt
            and "knowledge-guard" not in claude_txt
        ):
            changes["CLAUDE.md"] = "delegates_to_AGENTS.md"
        else:
            changes["CLAUDE.md"] = _wire_instruction_file(claude_md, rules_block, args.dry_run, upgrade=args.upgrade)
    changes[".gitignore"] = _wire_gitignore(root / ".gitignore", args.dry_run)
    healed, refreshed_claude = _heal_claude_skills(root, args.dry_run, upgrade=args.upgrade)
    if healed:
        changes["synced_from_claude"] = healed
    if refreshed_claude:
        changes["synced_to_claude"] = refreshed_claude
    native_checks = _detect_native_checks(root)
    changes["native_checks_detected"] = native_checks

    remedies: list[str] = []
    if args.with_commands:
        cmd_src = (
            Path(args.commands_src).resolve()
            if args.commands_src
            else _default_commands_src()
        )
        if not cmd_src.is_dir():
            remedies.append(
                "Bundled commands not found; install knowledge-kit-bootstrap or pass --commands-src."
            )
            changes["commands"] = {"status": "missing_source", "source": str(cmd_src)}
        else:
            cmd_dst = root / ".claude" / "commands"
            copied: list[str] = []
            current: list[str] = []
            upgraded_cmds: list[str] = []
            skipped: list[str] = []
            if not args.dry_run:
                cmd_dst.mkdir(parents=True, exist_ok=True)
            for md in sorted(cmd_src.glob("*.md")):
                target_file = cmd_dst / md.name
                src_txt = _read_utf8(md)
                if target_file.is_file():
                    if _read_utf8(target_file) == src_txt:
                        current.append(md.name)
                    elif args.upgrade:
                        if not args.dry_run:
                            target_file.write_text(src_txt, encoding="utf-8")
                        upgraded_cmds.append(md.name)
                    else:
                        skipped.append(md.name)
                else:
                    if not args.dry_run:
                        target_file.write_text(src_txt, encoding="utf-8")
                    copied.append(md.name)
            changes["commands"] = {
                "target": ".claude/commands",
                "copied": copied,
                "upgraded": upgraded_cmds,
                "already_current": current,
                "skipped_customized": skipped,
            }

    if args.with_hooks:
        changes["hooks"] = _wire_hooks_json(root / ".agents" / "hooks.json", args.dry_run, upgrade=args.upgrade)

    doctor_payload: dict[str, Any] | None = None
    doc_ok = True
    if not args.skip_doctor:
        doc_ok, doctor_payload, _ = _collect_doctor_status()
        remedies.extend(doctor_payload.get("remedies") or [])

    ok = doc_ok and changes.get("commands", {}).get("status") != "missing_source"
    payload = {
        "ok": ok,
        "root": str(root),
        "dry_run": args.dry_run,
        "changes": changes,
        "doctor": doctor_payload,
        "remedies": remedies,
    }
    mode = "DRY-RUN" if args.dry_run else ("OK" if ok else "WARN")
    lines = [
        f"[setup-repo] {mode} | lang={lang} | root={root} | AGENTS.md={changes['AGENTS.md']} | .gitignore={changes['.gitignore']}"
        + (f" | CLAUDE.md={changes['CLAUDE.md']}" if "CLAUDE.md" in changes else "")
    ]
    if healed:
        lines.append(f"  synced_from_claude (.claude -> .agents/skills): {', '.join(healed)}")
    if refreshed_claude:
        lines.append(f"  synced_to_claude (.agents/skills -> .claude/skills): {', '.join(refreshed_claude)}")
    if native_checks:
        lines.append(f"  native_checks_detected: {', '.join(native_checks)}")
    if "commands" in changes:
        cmd_info = changes["commands"]
        if cmd_info.get("status") == "missing_source":
            lines.append(f"  commands: MISSING source ({cmd_info.get('source')})")
        else:
            lines.append(
                f"  commands (.claude/commands): copied={cmd_info['copied']} | upgraded={cmd_info['upgraded']} | current={cmd_info['already_current']} | skipped={cmd_info['skipped_customized']}"
            )
    if doctor_payload is not None:
        lines.append(f"  doctor: python={doctor_payload['python']} | video2agent_ok={doctor_payload['ok']}")
    return _emit(payload, lines, args.json, 0 if ok else 1)


def _extract_source_tokens(raw_value: str) -> set[str]:
    val = raw_value.strip()
    tokens = {val} if val else set()
    for m in _SOURCE_TOKEN_RE.finditer(val):
        tokens.add(m.group(0))
    return tokens


@contextmanager
def _ledger_file_lock(root: Path, *, wait_sec: float = 15.0) -> Iterator[Path]:
    lock_path = root / ".agents" / ".video-triage-ledger.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(1.0, float(wait_sec))
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"pid={os.getpid()} ts={time.time():.3f}\n".encode("utf-8"))
            break
        except FileExistsError:
            try:
                if (time.time() - lock_path.stat().st_mtime) > 120.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
            time.sleep(0.03)
    try:
        yield lock_path
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_write_json_fsync(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _resolve_repo_state_dir(repo_root: Path, explicit: str = "") -> Path:
    if explicit and explicit.strip():
        return Path(explicit).expanduser().resolve()
    env_s = (os.environ.get("SOHO_STATE_DIR") or "").strip()
    if env_s:
        return Path(env_s).expanduser().resolve()
    gov_yaml = repo_root / ".agent-governor" / "governor.yaml"
    share_wt = True
    state_rel = ".soho-state"
    if gov_yaml.is_file():
        try:
            in_proj = False
            for raw in gov_yaml.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                s = raw.strip()
                if not s or s.startswith("#"):
                    continue
                if not raw.startswith((" ", "\t")):
                    in_proj = s.startswith("project:")
                    continue
                if not in_proj:
                    continue
                if s.startswith("share_state_across_worktrees:"):
                    v = s.split(":", 1)[1].strip().strip("'\"").lower()
                    if v in {"false", "0", "no", "off"}:
                        share_wt = False
                elif s.startswith("state_dir:"):
                    v = s.split(":", 1)[1].strip().strip("'\"")
                    if v:
                        state_rel = v
        except OSError:
            pass
    p_rel = Path(state_rel)
    if not share_wt:
        return (p_rel if p_rel.is_absolute() else (repo_root / p_rel)).resolve()
    git_marker = repo_root / ".git"
    if git_marker.is_file():
        try:
            first_line = git_marker.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
            if first_line.lower().startswith("gitdir:"):
                raw_gd = first_line.split(":", 1)[1].strip()
                gd_path = Path(raw_gd)
                if not gd_path.is_absolute():
                    gd_path = (repo_root / gd_path).resolve()
                if gd_path.parent.name == "worktrees" and gd_path.parent.parent.name == ".git":
                    main_state = gd_path.parent.parent.parent / p_rel
                    if main_state.is_dir():
                        return main_state.resolve()
        except OSError:
            pass
    return (p_rel if p_rel.is_absolute() else (repo_root / p_rel)).resolve()


def _load_repo_a9_gate(repo_root: Path) -> Any | None:
    gate_path = repo_root / "scripts" / "alignment" / "a9_evidence_gate.py"
    if not gate_path.is_file():
        return None
    scripts_dir = str((repo_root / "scripts").resolve())
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    mod_name = f"_pb_a9_gate_{hashlib.sha1(str(gate_path.resolve()).encode('utf-8')).hexdigest()[:10]}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, gate_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _discover_bundle_id_for_handoff(
    repo_root: Path,
    report_path: Path | None,
    explicit_bundle_id: str = "",
) -> str:
    if explicit_bundle_id and explicit_bundle_id.strip():
        return explicit_bundle_id.strip()
    if report_path is not None:
        for cand_dir in (report_path.resolve().parent, report_path.resolve().parent.parent):
            mfile = cand_dir / "manifest.json"
            if mfile.is_file():
                try:
                    mobj = json.loads(_read_utf8(mfile))
                    if isinstance(mobj, dict) and str(mobj.get("bundle_id") or "").strip():
                        return str(mobj["bundle_id"]).strip()
                except (OSError, json.JSONDecodeError):
                    pass
        return report_path.resolve().parent.name or "default"
    return "default"


def cmd_triage_ledger(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    ledger_path = root / ".agents" / ".video-triage-ledger.json"
    entries: dict[str, dict[str, Any]] = {}
    if ledger_path.is_file():
        try:
            loaded = json.loads(_read_utf8(ledger_path))
            raw_entries = loaded.get("entries") if isinstance(loaded, dict) else {}
            if isinstance(raw_entries, dict):
                entries = raw_entries
        except json.JSONDecodeError as exc:
            return _emit(
                {"ok": False, "error": f"Corrupt triage ledger JSON: {exc}", "remedies": [f"Inspect or reset {ledger_path}"]},
                [f"[ERROR] Invalid JSON in {ledger_path}: {exc}"],
                args.json,
                2,
            )

    today_val = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()

    if args.action == "record":
        if not args.source_id or not args.status:
            return _emit(
                {
                    "ok": False,
                    "error": "--source-id and --status are required for record",
                    "remedies": [f"Pass --source-id <id> --status {'|'.join(_VALID_LEDGER_STATUSES)}"],
                },
                ["[ERROR] record requires --source-id and --status"],
                args.json,
                2,
            )
        key = args.source_id.strip()
        entry_obj: dict[str, Any] = {
            "status": args.status,
            "title": (args.title or "").strip(),
            "reason": (args.reason or "").strip(),
            "updated_at": today_val.isoformat(),
        }
        topic_val = (getattr(args, "topic", "") or "").strip()
        if topic_val:
            entry_obj["topic"] = topic_val
        bundle_val = (getattr(args, "bundle_id", "") or "").strip()
        entries[key] = entry_obj
        a9_synced = False
        if not args.dry_run:
            a9_gate = _load_repo_a9_gate(root)
            if a9_gate is not None:
                sdir = _resolve_repo_state_dir(root, getattr(args, "state_dir", "") or "")
                a9_gate.record_a9_triage_entry(
                    root,
                    sdir,
                    source_id=key,
                    status=args.status,
                    title=entry_obj["title"],
                    topic=topic_val,
                    reason=entry_obj["reason"],
                    bundle_id=bundle_val,
                    updated_at=today_val.isoformat(),
                )
                a9_synced = True
            else:
                with _ledger_file_lock(root):
                    cur_entries: dict[str, Any] = {}
                    if ledger_path.is_file():
                        try:
                            cur_loaded = json.loads(_read_utf8(ledger_path))
                            if isinstance(cur_loaded, dict) and isinstance(cur_loaded.get("entries"), dict):
                                cur_entries = cur_loaded["entries"]
                        except (OSError, json.JSONDecodeError):
                            cur_entries = {}
                    cur_entries[key] = entry_obj
                    _atomic_write_json_fsync(ledger_path, {"version": 1, "entries": cur_entries})
        payload = {
            "ok": True,
            "action": "record",
            "source_id": key,
            "entry": entries[key],
            "ledger": str(ledger_path),
            "a9_db_synced": a9_synced,
            "dry_run": args.dry_run,
        }
        return _emit(payload, [f"[triage-ledger] recorded {key} status={args.status} ({today_val.isoformat()})"], args.json, 0)

    if args.action == "filter":
        token_index: dict[str, str] = {}
        for k in entries:
            for tok in _extract_source_tokens(k):
                token_index.setdefault(tok, k)
        include_deferred = bool(getattr(args, "include_deferred", False))
        unseen: list[str] = []
        already_seen: list[dict[str, Any]] = []
        deferred_ids: list[str] = []
        for raw_id in args.ids or []:
            matched_key = next((token_index[tok] for tok in _extract_source_tokens(raw_id) if tok in token_index), None)
            if matched_key:
                ent = entries[matched_key]
                ent_status = str(ent.get("status") or "")
                if ent_status == "deferred":
                    deferred_ids.append(raw_id)
                    if include_deferred:
                        unseen.append(raw_id)
                        continue
                already_seen.append({
                    "id": raw_id,
                    "matched_key": matched_key,
                    "status": ent_status,
                    "topic": ent.get("topic", ""),
                    "title": ent.get("title", ""),
                    "reason": ent.get("reason", ""),
                    "updated_at": ent.get("updated_at", ""),
                })
            else:
                unseen.append(raw_id)
        payload = {
            "ok": True,
            "action": "filter",
            "unseen": unseen,
            "already_seen": already_seen,
            "deferred_ids": deferred_ids,
            "include_deferred": include_deferred,
            "ledger": str(ledger_path),
        }
        lines = [f"[triage-ledger] unseen={len(unseen)} | already_seen={len(already_seen)} | deferred={len(deferred_ids)}"]
        for hit in already_seen:
            tag = "DEFERRED" if hit["status"] == "deferred" else ("REVIEWED" if hit["status"] == "reviewed_no_delta" else "SKIP")
            lines.append(f"  - {tag} {hit['id']} ({hit['status']} @ {hit['updated_at']}): {hit['reason'] or hit['title']}")
        return _emit(payload, lines, args.json, 0)

    if args.action == "list":
        q_val = (getattr(args, "query", "") or "").strip().lower()
        topic_filter = (getattr(args, "topic", "") or "").strip().lower()
        rows = []
        for k, v in entries.items():
            if args.status and v.get("status") != args.status:
                continue
            if topic_filter and topic_filter not in str(v.get("topic") or "").lower():
                continue
            if q_val:
                hay = " ".join([k, str(v.get("title") or ""), str(v.get("reason") or ""), str(v.get("topic") or "")]).lower()
                if q_val not in hay:
                    continue
            rows.append({"source_id": k, **v})
        rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        shown = rows[: max(1, args.limit)]
        payload = {"ok": True, "action": "list", "total": len(rows), "items": shown, "ledger": str(ledger_path)}
        lines = [f"[triage-ledger] total={len(rows)} | shown={len(shown)}"]
        for row in shown:
            t_tag = f" #{row['topic']}" if row.get("topic") else ""
            lines.append(f"  - {row['source_id']} [{row.get('status')} @ {row.get('updated_at')}]{t_tag}: {row.get('title') or row.get('reason')}")
        return _emit(payload, lines, args.json, 0)

    # prune: remove old 'skipped' items older than --older-than-days
    pruned: list[str] = []
    kept: dict[str, dict[str, Any]] = {}
    for k, v in entries.items():
        if v.get("status") == "skipped":
            try:
                dt = date.fromisoformat(str(v.get("updated_at") or ""))
                if (today_val - dt).days > args.older_than_days:
                    pruned.append(k)
                    continue
            except ValueError:
                pass
        kept[k] = v
    if pruned and not args.dry_run:
        with _ledger_file_lock(root):
            _atomic_write_json_fsync(ledger_path, {"version": 1, "entries": kept})
    payload = {"ok": True, "action": "prune", "pruned_count": len(pruned), "pruned": pruned, "remaining": len(kept), "dry_run": args.dry_run}
    return _emit(payload, [f"[triage-ledger] pruned={len(pruned)} (skipped > {args.older_than_days}d) | remaining={len(kept)}"], args.json, 0)


def _extract_dsh_digest(item: dict[str, Any], max_chars: int | None) -> str:
    kind = str(item.get("kind", "")).lower()
    if item.get("steps"):
        raw = " ; ".join(str(s).strip() for s in item["steps"][:3] if str(s).strip())
    elif kind in {"decision", "lesson"} and (item.get("choice") or item.get("reason")):
        parts = []
        if item.get("choice"):
            parts.append(f"[{item['choice']}]")
        if item.get("reason"):
            parts.append(str(item["reason"]).strip())
        raw = " ".join(parts)
    elif item.get("problem") or item.get("solution"):
        raw = f"{item.get('problem', '')} -> {item.get('solution', '')}".strip(" ->")
    else:
        raw = str(item.get("trigger") or "").strip()
    raw = re.sub(r"\s+", " ", raw).strip()
    if max_chars is not None and max_chars > 3 and len(raw) > max_chars:
        return raw[: max_chars - 3].rstrip() + "..."
    return raw


def _collect_repo_md_corpus(root: Path) -> list[tuple[str, str]]:
    skip_dirs = {".git", ".dsh-project-memory", "node_modules", ".uv-cache", ".uv-tools", ".venv", "venv", "dist", ".astro", "__pycache__"}
    docs: list[tuple[str, str]] = []
    for f in sorted(root.rglob("*.md")):
        rel_parts = f.relative_to(root).parts
        if any(part in skip_dirs or part == "video-knowledge-ingest" or part == "knowledge-kit-bootstrap" for part in rel_parts):
            continue
        try:
            docs.append((str(f.relative_to(root)).replace("\\", "/"), _read_utf8(f).lower()))
        except OSError:
            continue
    return docs


def _check_repo_overlap(item: dict[str, Any], corpus: list[tuple[str, str]]) -> str:
    if not corpus:
        return "candidate_for_promotion"
    title = str(item.get("title") or "")
    ref_files = [str(f).replace("\\", "/").lower() for f in (item.get("files") or []) if f]
    all_paths = {p.lower() for p, _ in corpus}
    for rf in ref_files:
        if any(rf in ap or Path(rf).name == Path(ap).name for ap in all_paths):
            return "likely_covered"
    tokens = [t.lower() for t in re.split(r"[\s：:，,、/（）()—→\-]+", title) if len(t.strip()) >= 3]
    if not tokens:
        return "candidate_for_promotion"
    for _, content in corpus:
        hits = sum(1 for tok in tokens if tok in content)
        if hits >= min(2, len(tokens)):
            return "likely_covered"
    return "candidate_for_promotion"


def cmd_inspect_dsh_memory(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    insights_path = root / ".dsh-project-memory" / "insights.json"
    if not insights_path.is_file():
        payload = {
            "ok": True,
            "found": False,
            "root": str(root),
            "total_raw": 0,
            "items": [],
            "remedies": [],
        }
        return _emit(
            payload,
            [f"[inspect-dsh-memory] No .dsh-project-memory/insights.json found under {root} (nothing to sync)."],
            args.json,
            0,
        )
    try:
        raw_obj = json.loads(_read_utf8(insights_path))
    except json.JSONDecodeError as exc:
        return _emit(
            {"ok": False, "error": f"Invalid JSON in {insights_path}: {exc}", "remedies": ["Fix or inspect insights.json"]},
            [f"[ERROR] Invalid JSON in {insights_path}: {exc}"],
            args.json,
            2,
        )

    raw_items = [it for it in (raw_obj.get("items") or []) if isinstance(it, dict)]
    filtered: list[dict[str, Any]] = []
    for it in raw_items:
        if it.get("draft") and not args.include_drafts:
            continue
        hits = int(it.get("hitCount") or 0)
        conf = float(it.get("confidence") or 0.0)
        if hits < args.min_hits or conf < args.min_confidence:
            continue
        filtered.append(it)

    filtered.sort(
        key=lambda x: (-int(x.get("hitCount") or 0), -float(x.get("confidence") or 0.0), str(x.get("updatedAt") or "")),
    )
    selected = filtered[: max(1, args.limit)]
    corpus = _collect_repo_md_corpus(root)
    max_chars = None if args.full else args.max_chars

    out_items: list[dict[str, Any]] = []
    for it in selected:
        out_items.append({
            "id": it.get("id"),
            "kind": it.get("kind"),
            "hitCount": int(it.get("hitCount") or 0),
            "confidence": float(it.get("confidence") or 0.0),
            "title": str(it.get("title") or "").strip(),
            "digest": _extract_dsh_digest(it, max_chars),
            "files": list(it.get("files") or [])[:5],
            "repo_overlap_hint": _check_repo_overlap(it, corpus),
        })

    payload = {
        "ok": True,
        "found": True,
        "root": str(root),
        "total_raw": len(raw_items),
        "matched_count": len(filtered),
        "returned_count": len(out_items),
        "shards_read": False,
        "items": out_items,
        "remedies": [],
    }
    lines = [
        f"[inspect-dsh-memory] raw={len(raw_items)} | matched={len(filtered)} | shown={len(out_items)} (min_hits={args.min_hits}, min_conf={args.min_confidence}, shards_read=False)"
    ]
    for idx, entry in enumerate(out_items, start=1):
        lines.append(
            f"  {idx}. [{entry['kind']} | hits={entry['hitCount']} | conf={entry['confidence']} | {entry['repo_overlap_hint']}] {entry['title']}"
        )
        if entry["digest"]:
            lines.append(f"     -> {entry['digest']}")
    return _emit(payload, lines, args.json, 0)


def _build_root_dispatch_prompt(input_path: Path, rubric_path: Path | None, gates_path: Path) -> str:
    rubric_ref = str(rubric_path) if rubric_path else "<rubric.md from --emit-rubric>"
    return (
        f"Root Agent: spawn an independent READ-ONLY reviewer subagent with ONLY draft `{input_path}` and rubric `{rubric_ref}` "
        f"(isolate drafting context). Have it write verdicts JSON `{{\"reviewer\": \"readonly-subagent\", \"verdicts\": [...]}}`, "
        f"then re-run `verify-gates --gates {gates_path} --input {input_path} --semantic-report <verdicts.json> --require-semantic`."
    )


def _write_rubric(rubric_path: Path, gates: dict[str, Any], input_path: Path, gates_path: Path) -> None:
    checks = gates.get("semantic_checks") or []
    domain = gates.get("domain") or gates.get("topic") or rubric_path.stem
    dispatch_prompt = _build_root_dispatch_prompt(input_path, rubric_path, gates_path)
    rows = [
        f"# L2 Semantic Review Rubric — {domain}",
        "",
        f"- **Target draft**: `{input_path}`",
        "- **Reviewer protocol**: Must be executed by an independent READ-ONLY reviewer spawned by the Root Agent (or a human). Do NOT rubber-stamp keyword hits, and never forge `'reviewer'` as a drafter self-review.",
        '- **Required JSON output schema**: `{"reviewer": "readonly-subagent|human", "verdicts": [{"id": "...", "status": "pass|fail", "evidence": "...", "reason": "..."}]}`',
        "",
        "## Root Agent Dispatch Prompt",
        "",
        dispatch_prompt,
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
        pat = rule.get("prefer_pattern") or rule.get("suggest_pattern")
        if not pat:
            return _emit(
                {
                    "ok": False,
                    "error": f"soft_warnings rule {rule.get('id', '<unnamed>')} missing 'prefer_pattern' or 'suggest_pattern'",
                    "remedies": ["Add 'prefer_pattern' (or 'suggest_pattern') to every soft_warnings entry in gates.json"],
                },
                [f"[ERROR] Invalid soft_warnings rule {rule.get('id', '<unnamed>')}: missing prefer_pattern/suggest_pattern"],
                args.json,
                2,
            )
        triggered = bool(re.search(rule["when_pattern"], draft, re.MULTILINE))
        passed = (not triggered) or bool(re.search(pat, draft, re.MULTILINE))
        results.append({"layer": "L1", "kind": "soft_warn", "id": rule["id"], "triggered": triggered, "passed": passed, "description": rule.get("description", "")})
        if triggered and not passed:
            l1_warn += 1
            remedies.append(f"{rule['id']} (warn): {rule.get('tip') or rule.get('fix') or rule.get('description', '')}")

    if "L2_PENDING_ROOT_REVIEW" in draft:
        l1_fail += 1
        results.append({
            "layer": "L1",
            "kind": "pending_marker",
            "id": "L2_PENDING_MARKER",
            "passed": False,
            "description": "Draft still contains unresolved L2_PENDING_ROOT_REVIEW marker",
        })
        remedies.append("L2_PENDING_MARKER: Remove L2_PENDING_ROOT_REVIEW marker and complete Root-dispatched L2 review")

    semantic_checks = gates.get("semantic_checks") or []
    if args.emit_rubric:
        _write_rubric(Path(args.emit_rubric), gates, input_path, gates_path)

    l2_fail = 0
    l2_warn = 0
    semantic_state = "none" if not semantic_checks else "L2_PENDING_ROOT_REVIEW"
    reviewer = ""
    root_dispatch_prompt: str | None = None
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
        reviewer = str(rep.get("reviewer") or "").strip()
        for v in rep.get("verdicts") or []:
            if isinstance(v, dict) and v.get("id"):
                verdict_map[str(v["id"])] = v

    if semantic_checks:
        if args.semantic_report:
            if reviewer.lower() in _SELF_REVIEWERS:
                semantic_state = "self_review_rejected"
                l2_fail += 1
                results.append({
                    "layer": "L2",
                    "kind": "hard",
                    "id": "L2_REVIEWER_IDENTITY",
                    "passed": False,
                    "status": "rejected",
                    "rule": "Independent reviewer provenance required",
                    "reason": f"Missing or self-review 'reviewer' value: {reviewer!r}",
                })
                remedies.append(
                    "SELF_REVIEW_FORBIDDEN: verdicts JSON must declare an independent 'reviewer' "
                    "(e.g. 'readonly-subagent' or 'human'). Subagents unable to spawn a reviewer must return L2_PENDING_ROOT_REVIEW to Root."
                )
            else:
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
        else:
            root_dispatch_prompt = _build_root_dispatch_prompt(
                input_path,
                Path(args.emit_rubric) if args.emit_rubric else None,
                gates_path,
            )
            if args.require_semantic:
                l2_fail += len(semantic_checks)
                remedies.append(
                    "L2_PENDING_ROOT_REVIEW: Subagents unable to spawn a child reviewer must STOP and return "
                    f"L2_PENDING_ROOT_REVIEW to Root (never self-review). {root_dispatch_prompt}"
                )

    ok = l1_fail == 0 and l2_fail == 0
    payload = {
        "ok": ok,
        "gates_file": str(gates_path),
        "input_file": str(input_path),
        "l1_failures": l1_fail,
        "l1_warnings": l1_warn,
        "semantic_state": semantic_state,
        "reviewer": reviewer or None,
        "root_dispatch_prompt": root_dispatch_prompt,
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
    if semantic_state == "L2_PENDING_ROOT_REVIEW" and semantic_checks:
        lines.append(
            f"  [L2:L2_PENDING_ROOT_REVIEW] {len(semantic_checks)} semantic check(s) await independent review. Subagents: return L2_PENDING_ROOT_REVIEW to Root (never self-review)."
        )
        if root_dispatch_prompt:
            lines.append(f"  [L2:DISPATCH] {root_dispatch_prompt}")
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


_ALLOWED_SKILL_FM_KEYS = frozenset({"name", "description", "license", "allowed-tools", "metadata", "compatibility"})
_SAFE_DESC_OPS_RE = re.compile(r"(?:->|<-|>=|<=)")


def _measure_body_line_lengths(content: str) -> tuple[int, list[tuple[int, int]]]:
    """Measure non-code, non-table body line lengths to detect compressed wall-of-text bloat."""
    in_frontmatter = False
    in_fence = False
    max_chars = 0
    wall_lines: list[tuple[int, int]] = []
    lines = content.splitlines()
    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if idx == 1 and stripped == "---":
            in_frontmatter = True
            continue
        if in_frontmatter:
            if stripped == "---":
                in_frontmatter = False
            continue
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not stripped or stripped.startswith("|"):
            continue
        ln_len = len(line)
        if ln_len > max_chars:
            max_chars = ln_len
        if ln_len > _SKILL_MAX_LINE_CHARS:
            wall_lines.append((idx, ln_len))
    return max_chars, wall_lines


def _audit_single_skill(skill_dir: Path, *, strict_quality: bool = False) -> dict[str, Any]:
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        errors.append({"code": "MISSING_SKILL_MD", "detail": f"Missing SKILL.md in {skill_dir}"})
        return {
            "name": skill_dir.name,
            "path": str(skill_dir),
            "lines": 0,
            "bytes": 0,
            "max_line_chars": 0,
            "references_count": 0,
            "orphan_references": [],
            "has_openai_yaml": False,
            "errors": errors,
            "warnings": warnings,
        }

    content = _read_utf8(skill_md)
    line_count = len(content.splitlines())
    bytes_size = len(content.encode("utf-8"))
    max_line_chars, wall_lines = _measure_body_line_lengths(content)
    fm = _parse_frontmatter(content)
    fm_name = fm.get("name", "")
    fm_desc = fm.get("description", "")
    fm_compat = fm.get("compatibility", "")

    unexpected_keys = sorted(k for k in fm if k not in _ALLOWED_SKILL_FM_KEYS)
    if unexpected_keys:
        warnings.append({
            "code": "UNEXPECTED_FM_KEYS",
            "detail": f"Unexpected frontmatter key(s): {', '.join(unexpected_keys)}.",
        })

    if not fm_name:
        errors.append({"code": "MISSING_NAME", "detail": "YAML frontmatter missing `name`."})
    else:
        if fm_name != skill_dir.name:
            errors.append({"code": "SKILL_NAME_MISMATCH", "detail": f"Frontmatter name `{fm_name}` != directory `{skill_dir.name}`."})
        if not _KEBAB_RE.match(fm_name) or len(fm_name) > 64:
            errors.append({"code": "INVALID_SKILL_NAME", "detail": f"`{fm_name}` must be lowercase ASCII kebab-case (<=64 chars)."})

    if len(fm_desc) < 20:
        errors.append({"code": "SKILL_DESC_TOO_SHORT", "detail": "Frontmatter `description` must be >= 20 chars explaining when to trigger."})
    elif len(fm_desc) > 1024:
        errors.append({"code": "SKILL_DESC_TOO_LONG", "detail": f"Frontmatter `description` is {len(fm_desc)} chars (hard limit 1024)."})
    desc_no_ops = _SAFE_DESC_OPS_RE.sub("", fm_desc)
    if "<" in desc_no_ops or ">" in desc_no_ops:
        errors.append({"code": "SKILL_DESC_ANGLE_BRACKETS", "detail": "Frontmatter `description` cannot contain raw angle brackets or XML tags (< or >; operators >=, <=, ->, <- are allowed)."})
    if strict_quality and 20 <= len(fm_desc) <= 1024 and not _NEG_BOUNDARY_RE.search(fm_desc):
        warnings.append({
            "code": "MISSING_NEGATIVE_BOUNDARY",
            "detail": "Frontmatter `description` lacks a negative trigger boundary (e.g. 'Do NOT use for ...' / '不适用于...'), increasing sibling skill misfires.",
        })

    if len(fm_compat) > 500:
        errors.append({"code": "SKILL_COMPAT_TOO_LONG", "detail": f"Frontmatter `compatibility` is {len(fm_compat)} chars (hard limit 500)."})

    if line_count > 300:
        errors.append({"code": "SKILL_TOO_LONG", "detail": f"SKILL.md is {line_count} lines (hard limit 300; move details to references/)."})
    elif line_count > 200:
        warnings.append({"code": "SKILL_LONG_WARN", "detail": f"SKILL.md is {line_count} lines (recommended <= 200)."})

    if bytes_size > _SKILL_HARD_BYTES:
        bucket = errors if strict_quality else warnings
        bucket.append({
            "code": "SKILL_BYTE_BLOAT_HIGH",
            "detail": f"SKILL.md is {bytes_size} bytes (> {_SKILL_HARD_BYTES} hard budget); split scenario playbooks into references/ and route on demand.",
        })
    elif bytes_size > _SKILL_WARN_BYTES:
        warnings.append({
            "code": "SKILL_BYTE_BLOAT",
            "detail": f"SKILL.md is {bytes_size} bytes (> {_SKILL_WARN_BYTES} recommended); move detailed tactics into references/ to avoid context rot.",
        })

    if wall_lines:
        worst_ln, worst_len = max(wall_lines, key=lambda x: x[1])
        bucket = errors if (strict_quality and worst_len > _SKILL_HARD_LINE_CHARS) else warnings
        bucket.append({
            "code": "WALL_OF_TEXT_LINE",
            "detail": (
                f"SKILL.md has {len(wall_lines)} ultra-long body line(s) > {_SKILL_MAX_LINE_CHARS} chars "
                f"(max {worst_len} chars at L{worst_ln}); split dense paragraphs into references/ instead of compressing lines."
            ),
        })

    linked_rel_paths: set[str] = set()
    for m in _MD_LINK_RE.finditer(content):
        raw_target = m.group(1)
        if raw_target.startswith(("http://", "https://", "mailto:", "file://", "#")):
            continue
        rel_path = raw_target.split("#", 1)[0]
        if rel_path.startswith("./"):
            rel_path = rel_path[2:]
        if rel_path:
            linked_rel_paths.add(rel_path.replace("\\", "/"))
            if not (skill_dir / rel_path).exists():
                errors.append({"code": "BROKEN_REL_LINK", "detail": f"Relative link target missing: `{raw_target}`"})

    refs_dir = skill_dir / "references"
    ref_files: list[str] = []
    orphan_refs: list[str] = []
    if refs_dir.is_dir():
        for rf in sorted(refs_dir.rglob("*.md")):
            if not rf.is_file():
                continue
            rel_ref = str(rf.relative_to(skill_dir)).replace("\\", "/")
            ref_files.append(rel_ref)
            if rel_ref not in linked_rel_paths and rel_ref not in content:
                orphan_refs.append(rel_ref)
                bucket = errors if strict_quality else warnings
                bucket.append({
                    "code": "ORPHAN_REFERENCE",
                    "detail": f"Reference `{rel_ref}` is never linked or routed from SKILL.md (agents will not know when to load it).",
                })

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
        "bytes": bytes_size,
        "max_line_chars": max_line_chars,
        "references_count": len(ref_files),
        "orphan_references": orphan_refs,
        "has_openai_yaml": has_openai,
        "errors": errors,
        "warnings": warnings,
    }


def _check_repo_skill_wiring(
    repo_root: Path,
    project_skills: list[str],
    *,
    strict_wiring: bool = False,
) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, Any]]:
    """Verify project-owned skills are actually wired into entry routers or active runtime prompts/workflows."""
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if not project_skills:
        return errors, warnings, {"project_skills": [], "wired": [], "unwired": [], "details": {}}

    entry_files: list[Path] = []
    for top in ("AGENTS.md", "CLAUDE.md", "README.md"):
        tp = repo_root / top
        if tp.is_file():
            entry_files.append(tp)
    for wf_dir in ("工作流", "workflows", "docs"):
        wd = repo_root / wf_dir
        if wd.is_dir():
            entry_files.extend(sorted(p for p in wd.rglob("*.md") if p.is_file()))

    runtime_files: list[Path] = []
    for rt_glob_dir in (
        repo_root / "scripts" / "automations" / "prompts",
        repo_root / ".claude" / "commands",
        repo_root / ".agents" / "commands",
    ):
        if rt_glob_dir.is_dir():
            runtime_files.extend(sorted(p for p in rt_glob_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".md", ".txt", ".json"}))
    for reg_file in (
        repo_root / "scripts" / "automations" / "registry.json",
        repo_root / ".agent-scheduler" / "registry.json",
    ):
        if reg_file.is_file():
            runtime_files.append(reg_file)

    other_skill_files: list[tuple[str, Path]] = []
    skills_root = repo_root / ".agents" / "skills"
    if skills_root.is_dir():
        for sd in sorted(skills_root.iterdir()):
            sm = sd / "SKILL.md"
            if sd.is_dir() and sm.is_file():
                other_skill_files.append((sd.name, sm))

    entry_texts = [(str(p.relative_to(repo_root)).replace("\\", "/"), _read_utf8(p)) for p in entry_files]
    runtime_texts = [(str(p.relative_to(repo_root)).replace("\\", "/"), _read_utf8(p)) for p in runtime_files]
    skill_texts = [(sname, str(p.relative_to(repo_root)).replace("\\", "/"), _read_utf8(p)) for sname, p in other_skill_files]

    details: dict[str, dict[str, Any]] = {}
    wired: list[str] = []
    unwired: list[str] = []
    for sname in sorted(set(project_skills)):
        e_hits = [rel for rel, txt in entry_texts if sname in txt]
        r_hits = [rel for rel, txt in runtime_texts if sname in txt]
        s_hits = [rel for other, rel, txt in skill_texts if other != sname and sname in txt]
        total = len(e_hits) + len(r_hits) + len(s_hits)
        details[sname] = {
            "entry_refs": e_hits,
            "runtime_refs": r_hits,
            "cross_skill_refs": s_hits,
            "total_refs": total,
        }
        if total == 0:
            unwired.append(sname)
            bucket = errors if strict_wiring else warnings
            bucket.append({
                "code": "UNWIRED_PROJECT_SKILL",
                "detail": (
                    f"Project skill `{sname}` has 0 references across AGENTS.md/CLAUDE.md/workflows/prompts/sibling skills; "
                    f"wire a clear trigger route so agents actually load it in live work."
                ),
            })
        else:
            wired.append(sname)
            if not e_hits:
                warnings.append({
                    "code": "SKILL_MISSING_ENTRY_ROUTE",
                    "detail": f"Project skill `{sname}` is referenced in runtime/sibling files but missing from top-level entry docs (AGENTS.md / README.md / workflows).",
                })

    stats = {
        "project_skills": sorted(set(project_skills)),
        "wired": wired,
        "unwired": unwired,
        "details": details,
    }
    return errors, warnings, stats


_KNOWN_TOOLKIT_SKILLS = frozenset({
    "video2agent-cli",
    "video-knowledge-ingest",
    "knowledge-kit-bootstrap",
    "skill-creator",
    "layered-documentation-governance",
    "multi-agent-scheduler",
    "soho-opportunity-discovery",
    "agent-browser-local",
})


def _check_repo_skill_tracking(
    repo_root: Path, strict: bool
) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, Any]]:
    """Audit `.agents/skills/` against `.gitignore` allowlist so repo-owned skills stay tracked."""
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    gitignore_path = repo_root / ".gitignore"
    skills_root = repo_root / ".agents" / "skills"

    allowlisted: list[str] = []
    skills_ignored = False
    if gitignore_path.is_file():
        active_lines = [
            ln.strip()
            for ln in _read_utf8(gitignore_path).splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        skills_ignored = any(
            ln in {".agents/", ".agents/*", ".agents/skills/", ".agents/skills/*"}
            for ln in active_lines
        ) and ("!.agents/skills/*" not in active_lines)
        for ln in active_lines:
            m = re.match(r"^!\.agents/skills/([^/\s]+)/?$", ln)
            if m and m.group(1) not in allowlisted:
                allowlisted.append(m.group(1))

    lock_skills: set[str] = set()
    lock_path = repo_root / "skills-lock.json"
    if lock_path.is_file():
        try:
            lock_data = json.loads(_read_utf8(lock_path))
            if isinstance(lock_data, dict) and isinstance(lock_data.get("skills"), dict):
                lock_skills = {str(k) for k in lock_data["skills"].keys()}
        except json.JSONDecodeError:
            pass

    for name in allowlisted:
        if not (skills_root / name / "SKILL.md").is_file():
            errors.append({
                "code": "ALLOWLISTED_SKILL_MISSING",
                "detail": f"Allowlisted in .gitignore but missing .agents/skills/{name}/SKILL.md",
            })

    untracked: list[str] = []
    installed_dirs: list[str] = []
    if skills_root.is_dir():
        for sd in sorted(skills_root.iterdir()):
            if not sd.is_dir() or not (sd / "SKILL.md").is_file():
                continue
            installed_dirs.append(sd.name)
            if (
                skills_ignored
                and sd.name not in allowlisted
                and sd.name not in _KNOWN_TOOLKIT_SKILLS
                and sd.name not in lock_skills
            ):
                untracked.append(sd.name)
                bucket = errors if strict else warnings
                bucket.append({
                    "code": "UNTRACKED_PROJECT_SKILL",
                    "detail": (
                        f".agents/skills/{sd.name}/ is ignored by .gitignore; add "
                        f"`!.agents/skills/{sd.name}/` to .gitignore or promote to my-skills."
                    ),
                })

    stats = {
        "repo_root": str(repo_root),
        "skills_ignored_by_gitignore": skills_ignored,
        "allowlisted": allowlisted,
        "installed": installed_dirs,
        "untracked_project_skills": untracked,
    }
    return errors, warnings, stats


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

    strict_quality = bool(getattr(args, "strict_quality", False))
    strict_wiring = bool(getattr(args, "strict_wiring", False))
    reports = [_audit_single_skill(sd, strict_quality=strict_quality) for sd in skill_dirs]
    tracking_info: dict[str, Any] | None = None
    tracking_errors: list[dict[str, str]] = []
    tracking_warnings: list[dict[str, str]] = []
    wiring_info: dict[str, Any] | None = None
    wiring_errors: list[dict[str, str]] = []
    wiring_warnings: list[dict[str, str]] = []
    if args.repo_root:
        rr = Path(args.repo_root).resolve()
        if not rr.is_dir():
            return _emit(
                {"ok": False, "error": f"Repo root not found: {rr}", "remedies": ["Pass an existing --repo-root directory"]},
                [f"[ERROR] Repo root not found: {rr}"],
                args.json,
                2,
            )
        tracking_errors, tracking_warnings, tracking_info = _check_repo_skill_tracking(
            rr, bool(args.strict_tracking)
        )
        proj_candidates = [
            s for s in (tracking_info.get("allowlisted", []) + tracking_info.get("untracked_project_skills", []))
            if (rr / ".agents" / "skills" / s / "SKILL.md").is_file()
        ]
        wiring_errors, wiring_warnings, wiring_info = _check_repo_skill_wiring(
            rr, proj_candidates, strict_wiring=strict_wiring
        )

    err_count = sum(len(r["errors"]) for r in reports) + len(tracking_errors) + len(wiring_errors)
    warn_count = sum(len(r["warnings"]) for r in reports) + len(tracking_warnings) + len(wiring_warnings)
    ok = err_count == 0
    remedies = (
        [e["detail"] for r in reports for e in r["errors"]]
        + [e["detail"] for e in tracking_errors]
        + [e["detail"] for e in wiring_errors]
    )

    lines = [f"[check-skill] skills={len(reports)} | ERROR={err_count} | WARN={warn_count}"]
    for r in reports:
        status = "OK" if not r["errors"] else "FAIL"
        openai_tag = " +openai.yaml" if r["has_openai_yaml"] else ""
        kb_tag = f", {r['bytes'] / 1024:.1f}KB" if r.get("bytes") else ""
        lines.append(f"  - {r['name']} ({r['lines']} lines{kb_tag}{openai_tag}) -> {status}")
        for e in r["errors"]:
            lines.append(f"    [ERROR] ({e['code']}) {e['detail']}")
        for w in r["warnings"]:
            lines.append(f"    [WARN ] ({w['code']}) {w['detail']}")
    if tracking_info is not None:
        lines.append(
            f"  tracking: allowlisted={len(tracking_info['allowlisted'])} | untracked={len(tracking_info['untracked_project_skills'])}"
        )
        for e in tracking_errors:
            lines.append(f"    [ERROR] ({e['code']}) {e['detail']}")
        for w in tracking_warnings:
            lines.append(f"    [WARN ] ({w['code']}) {w['detail']}")
    if wiring_info is not None and wiring_info["project_skills"]:
        lines.append(
            f"  wiring: project_skills={len(wiring_info['project_skills'])} | wired={len(wiring_info['wired'])} | unwired={len(wiring_info['unwired'])}"
        )
        for e in wiring_errors:
            lines.append(f"    [ERROR] ({e['code']}) {e['detail']}")
        for w in wiring_warnings:
            lines.append(f"    [WARN ] ({w['code']}) {w['detail']}")

    return _emit(
        {
            "ok": ok,
            "skills": reports,
            "tracking": tracking_info,
            "tracking_errors": tracking_errors,
            "tracking_warnings": tracking_warnings,
            "wiring": wiring_info,
            "wiring_errors": wiring_errors,
            "wiring_warnings": wiring_warnings,
            "error_count": err_count,
            "warning_count": warn_count,
            "remedies": remedies,
        },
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


def _check_local_images(
    md_path: Path, text: str, rel_label: str
) -> tuple[list[dict[str, str]], list[dict[str, str]], int]:
    """Validate relative image links and per-image / per-doc asset size budgets."""
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    local_images = 0
    seen_paths: dict[Path, int] = {}

    stripped = _FENCED_CODE_RE.sub("", text)
    stripped = _INLINE_CODE_RE.sub("", stripped)

    for match in _MD_IMAGE_RE.finditer(stripped):
        raw_target = match.group(1).strip()
        clean_target = (
            raw_target[1:-1].strip()
            if raw_target.startswith("<") and raw_target.endswith(">")
            else raw_target
        )
        if not clean_target:
            continue
        lower_target = clean_target.lower()
        if lower_target.startswith(("http://", "https://", "data:")):
            continue
        if "<" in clean_target or ">" in clean_target or "..." in clean_target:
            continue
        if lower_target.startswith("file://"):
            errors.append({
                "code": "LOCAL_IMAGE_ABSOLUTE_PATH",
                "location": rel_label,
                "detail": f"Use relative asset path instead of file:// URL: {clean_target}",
            })
            continue
        unquoted = unquote(clean_target)
        if Path(unquoted).is_absolute() or unquoted.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", unquoted):
            errors.append({
                "code": "LOCAL_IMAGE_ABSOLUTE_PATH",
                "location": rel_label,
                "detail": f"Use relative asset path instead of absolute path: {clean_target}",
            })
            continue

        local_images += 1
        img_path = (md_path.parent / unquoted).resolve()
        if not img_path.is_file():
            errors.append({
                "code": "BROKEN_IMAGE_LINK",
                "location": rel_label,
                "detail": f"Referenced local image not found: {clean_target}",
            })
            continue

        if img_path not in seen_paths:
            size = img_path.stat().st_size
            seen_paths[img_path] = size
            if size > _IMAGE_SINGLE_WARN_BYTES:
                warnings.append({
                    "code": "LARGE_IMAGE_ASSET",
                    "location": rel_label,
                    "detail": f"Image `{clean_target}` is {size / 1024:.1f} KB (>500 KB); compress or narrow --width.",
                })

    total_bytes = sum(seen_paths.values())
    if total_bytes > _IMAGE_DOC_WARN_BYTES:
        warnings.append({
            "code": "DOC_IMAGE_BUDGET_WARN",
            "location": rel_label,
            "detail": f"Total referenced image size in doc is {total_bytes / (1024 * 1024):.2f} MB (>2.00 MB).",
        })

    return errors, warnings, local_images


def _make_zero_anchor_warning(
    rel: str, has_non_bracket_ts: bool, source_key: str | None = None
) -> dict[str, str]:
    """Build a structured ZERO_VIDEO_ANCHORS_IN_STUDY_DOC warning with bracket-format guidance."""
    target_desc = f"for `{source_key}` " if source_key else ""
    detail = f"Study doc {target_desc}has 0 `[ID @ HH:MM:SS]` bracket video anchors."
    if has_non_bracket_ts:
        detail += " 检测到非方括号时间戳，请改为 `[ID @ HH:MM:SS]`。"
    return {
        "code": "ZERO_VIDEO_ANCHORS_IN_STUDY_DOC",
        "location": rel,
        "detail": detail,
    }


def _check_ledger_coverage(
    ledger_path: Path,
    md_files: list[Path],
    strict: bool,
    *,
    require_bracket_anchors: bool = False,
    doc_texts: dict[Path, str] | None = None,
    doc_rels: dict[Path, str] | None = None,
    warned_locs: set[str] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, Any]]:
    """Verify every `ingested` entry in the triage ledger has a matching anchored L2 study doc."""
    raw = json.loads(_read_utf8(ledger_path))
    entries = raw.get("entries") if isinstance(raw, dict) else {}
    if not isinstance(entries, dict):
        entries = {}

    study_docs = [
        md
        for md in md_files
        if md.name.lower() not in {"readme.md", "索引.md"}
    ]
    ingested_items = sorted(
        (str(k), v)
        for k, v in entries.items()
        if isinstance(v, dict) and v.get("status") == "ingested"
    )
    missing_ids: list[str] = []
    cov_errors: list[dict[str, str]] = []
    cov_warnings: list[dict[str, str]] = []
    for key, meta in ingested_items:
        tokens = {tok.lower() for tok in _extract_source_tokens(key) if tok}
        if ":" in key and "://" not in key:
            suffix = key.split(":", 1)[1].strip().lower()
            if len(suffix) >= 3:
                tokens.add(suffix)
        matched_docs = [
            md for md in study_docs if any(tok in md.name.lower() for tok in tokens)
        ]
        if not matched_docs:
            missing_ids.append(key)
            title = str(meta.get("title") or "").strip()
            detail = f"Ingested source `{key}` ({title or 'untitled'}) has no illustrated study doc."
            bucket = cov_errors if strict else cov_warnings
            bucket.append({"code": "MISSING_SOURCE_DOC", "location": ledger_path.name, "detail": detail})
        elif not key.lower().startswith("text:"):
            for md in matched_docs:
                rel = doc_rels[md] if (doc_rels and md in doc_rels) else md.name
                if warned_locs is not None and rel in warned_locs:
                    continue
                doc_txt = doc_texts[md] if (doc_texts and md in doc_texts) else _read_utf8(md)
                if len(_VIDEO_ANCHOR_RE.findall(doc_txt)) == 0:
                    has_non_bracket = bool(
                        _ANY_VIDEO_AT_TS_RE.search(doc_txt)
                        or _BACKTICK_VIDEO_ANCHOR_RE.search(doc_txt)
                    )
                    if require_bracket_anchors or not has_non_bracket:
                        cov_warnings.append(_make_zero_anchor_warning(rel, has_non_bracket, key))
                        if warned_locs is not None:
                            warned_locs.add(rel)

    covered_count = len(ingested_items) - len(missing_ids)
    stats = {
        "ingested_count": len(ingested_items),
        "covered_count": covered_count,
        "missing_count": len(missing_ids),
        "missing_ids": missing_ids,
    }
    return cov_errors, cov_warnings, stats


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
        md_files = []
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in _IGNORED_SCAN_DIRS
            )
            for fn in sorted(filenames):
                if fn.endswith(".md") and not fn.startswith("."):
                    md_files.append(Path(dirpath) / fn)
        md_files.sort()

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    video_anchors = 0
    text_anchors = 0
    local_images = 0
    stale_hits = 0
    stale_locations: list[dict[str, Any]] = []

    try:
        today_val = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
    except ValueError as exc:
        return _emit(
            {"ok": False, "error": f"Invalid --today date: {exc}", "remedies": ["Pass --today YYYY-MM-DD"]},
            [f"[ERROR] Invalid --today date: {exc}"],
            args.json,
            2,
        )

    doc_texts: dict[Path, str] = {}
    doc_rels: dict[Path, str] = {}
    warned_zero_locs: set[str] = set()

    for md in md_files:
        rel = md.name if target.is_file() else str(md.relative_to(target)).replace("\\", "/")
        txt = _read_utf8(md)
        doc_texts[md] = txt
        doc_rels[md] = rel
        doc_video_anchors = len(_VIDEO_ANCHOR_RE.findall(txt))
        video_anchors += doc_video_anchors
        if md.name.lower() not in {"readme.md", "索引.md"} and doc_video_anchors == 0:
            has_non_bracket = bool(
                _ANY_VIDEO_AT_TS_RE.search(txt) or _BACKTICK_VIDEO_ANCHOR_RE.search(txt)
            )
            if (target.is_file() and has_non_bracket) or (
                args.require_bracket_anchors
                and (has_non_bracket or bool(_SOURCE_TOKEN_RE.search(md.name)))
            ):
                warnings.append(_make_zero_anchor_warning(rel, has_non_bracket))
                warned_zero_locs.add(rel)
        valid_matches = list(_TEXT_VALID_RE.finditer(txt))
        text_anchors += len(valid_matches)
        for line_no, line_txt in enumerate(txt.splitlines(), 1):
            hits_in_line = len(_STALE_RE.findall(line_txt))
            if hits_in_line > 0:
                stale_hits += hits_in_line
                stale_locations.append({"file": rel, "line": line_no, "snippet": line_txt.strip()[:120]})
        errors.extend(_find_hygiene_issues(txt, rel))
        img_err, img_warn, img_count = _check_local_images(md, txt, rel)
        errors.extend(img_err)
        warnings.extend(img_warn)
        local_images += img_count
        if args.stale_days > 0:
            for vm in valid_matches:
                try:
                    anchor_dt = date.fromisoformat(vm.group(1))
                    if (today_val - anchor_dt).days > args.stale_days:
                        warnings.append({
                            "code": "ANCHOR_AGE_REVIEW",
                            "location": rel,
                            "detail": f"Anchor older than {args.stale_days}d ({vm.group(0)}): verify, refresh date, or retire.",
                        })
                except ValueError:
                    errors.append({
                        "code": "MALFORMED_TEXT_ANCHOR",
                        "location": rel,
                        "detail": f"Invalid calendar date in primary text anchor: {vm.group(0)}",
                    })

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

    coverage_stats: dict[str, Any] | None = None
    if args.ledger:
        ledger_path = Path(args.ledger)
        if not ledger_path.is_file():
            return _emit(
                {"ok": False, "error": f"Ledger file not found: {ledger_path}", "remedies": ["Pass a valid --ledger path"]},
                [f"[ERROR] Ledger file not found: {ledger_path}"],
                args.json,
                2,
            )
        try:
            c_err, c_warn, coverage_stats = _check_ledger_coverage(
                ledger_path,
                md_files,
                bool(args.strict_coverage),
                require_bracket_anchors=bool(args.require_bracket_anchors),
                doc_texts=doc_texts,
                doc_rels=doc_rels,
                warned_locs=warned_zero_locs,
            )
        except json.JSONDecodeError as exc:
            return _emit(
                {"ok": False, "error": f"Invalid ledger JSON: {exc}", "remedies": [f"Inspect {ledger_path}"]},
                [f"[ERROR] Invalid JSON in {ledger_path}: {exc}"],
                args.json,
                2,
            )
        errors.extend(c_err)
        warnings.extend(c_warn)

    ok = len(errors) == 0
    remedies = [f"{e['location']}: {e['detail']}" for e in errors]
    lines = [
        f"[check-anchors] files={len(md_files)} | video_anchors={video_anchors} | text_anchors={text_anchors} | local_images={local_images} | stale_mentions={stale_hits} | ERROR={len(errors)} | WARN={len(warnings)}"
    ]
    if index_stats:
        lines.append(
            f"  index: {index_stats['index_lines']}/100 lines | active_assertions={index_stats['active_assertions']} | archived={index_stats['archived_assertions']}"
        )
    if coverage_stats:
        lines.append(
            f"  coverage: {coverage_stats['covered_count']}/{coverage_stats['ingested_count']} ingested videos have study docs (missing={coverage_stats['missing_count']})"
        )
    for e in errors:
        lines.append(f"  [ERROR] ({e['code']}) {e['location']}: {e['detail']}")
    for w in warnings:
        lines.append(f"  [WARN ] ({w['code']}) {w['location']}: {w['detail']}")
    if args.list_stale:
        for loc in stale_locations:
            lines.append(f"  [STALE] {loc['file']}:{loc['line']}: {loc['snippet']}")

    return _emit(
        {
            "ok": ok,
            "files_scanned": len(md_files),
            "video_anchors": video_anchors,
            "text_anchors": text_anchors,
            "local_images": local_images,
            "stale_mentions": stale_hits,
            "stale_locations": stale_locations,
            "index_stats": index_stats,
            "coverage_stats": coverage_stats,
            "errors": errors,
            "warnings": warnings,
            "remedies": remedies,
        },
        lines,
        args.json,
        0 if ok else 1,
    )


_HOOK_STOP_NAME = "knowledge-handoff-guard"
_HOOK_STOP_SPEC: dict[str, Any] = {
    "Stop": [
        {
            "type": "command",
            "command": "knowledge-guard hook-stop",
            "timeout": 10,
        }
    ]
}


def _wire_hooks_json(hooks_path: Path, dry_run: bool, upgrade: bool = False) -> str:
    """Idempotently register the knowledge-handoff-guard Stop hook without touching user hooks."""
    existed = hooks_path.is_file()
    data: dict[str, Any] = {}
    if existed:
        try:
            loaded = json.loads(_read_utf8(hooks_path))
            if isinstance(loaded, dict):
                data = loaded
            else:
                return "skipped_non_object"
        except json.JSONDecodeError:
            return "skipped_invalid_json"

    if _HOOK_STOP_NAME not in data:
        status = "created" if not existed else "added"
    elif data[_HOOK_STOP_NAME] == _HOOK_STOP_SPEC:
        return "already_configured"
    elif upgrade:
        status = "upgraded"
    else:
        return "already_configured"

    if not dry_run:
        data[_HOOK_STOP_NAME] = _HOOK_STOP_SPEC
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return status


_HANDOFF_LIVE_RE = re.compile(
    r"(?:现状对标|当前现状|项目现状|实时现状|在途队列|Live\s+Status|Current\s+Bottleneck|Active\s+Queue|Project\s+Status)",
    re.IGNORECASE,
)
_HANDOFF_GROUNDED_SIGNAL_RE = re.compile(
    r"(?:\d+|项目状态|任务看板|\.db|queue|待发|在途|报价|冷静期|backlog|PR|CI|test)",
    re.IGNORECASE,
)
_HANDOFF_EXEC_LABEL_RE = re.compile(
    r"(?:执行栈(?:核查|排查|对齐|同步)|Execution\s+Stack(?:\s+Audit)?|Active\s+Stack\s+Audit)",
    re.IGNORECASE,
)
_HANDOFF_EXEC_ARTIFACT_RE = re.compile(
    r"(?:prompts/|SKILL\.md|hooks\.json|\.agents/skills/|自动化提示词|项目技能|scripts/[^\s`]*\.(?:py|mjs|sh|ps1))",
    re.IGNORECASE,
)
_HANDOFF_EXEC_OUTCOME_RE = re.compile(
    r"(?:已同步|已更新|已接入|已对齐|无须改动|无需改动|无需修改|no\s+change\s+needed|already\s+aligned|verified)",
    re.IGNORECASE,
)
_HANDOFF_BUCKET_SPECS: list[tuple[str, str, re.Pattern[str]]] = [
    ("applied", "已顺手落地 / Already Applied", re.compile(r"已顺手落地|Already\s+Applied", re.IGNORECASE)),
    (
        "active_push",
        "当下查漏补缺与探索小实验 / Gap Fixes & Low-Cost Experiments",
        re.compile(
            r"当下查漏补缺(?:与|及|\/|、)?探索小实验|查漏补缺与探索小实验|当下查漏补缺|探索小实验|现阶段业务推进|Gap\s+Fixes\s*&?\s*Low-Cost\s+Experiments|Gap\s+Fixes",
            re.IGNORECASE,
        ),
    ),
    ("staged", "已备好待触发 / Staged for Trigger", re.compile(r"已备好待触发|Staged\s+for\s+Trigger", re.IGNORECASE)),
    ("signoff", "需人拍板 / Owner Sign-Off", re.compile(r"需(?:老板|人)拍板|Owner\s+Sign-Off", re.IGNORECASE)),
]
_NO_ACTIVE_GAP_RE = re.compile(r"(?:NO_ACTIVE_GAP_REASON|本轮无现阶段动作原因)\s*[:：]\s*(.+)")
_DEEP_CORE_TRACK_RE = re.compile(
    r"(?:主营提效轨|核心主业轨|Core\s+Track|Primary\s+Track)",
    re.IGNORECASE,
)
_DEEP_EXPLORE_TRACK_RE = re.compile(
    r"(?:全域[^\s，。；：]*探索(?:与行动)?轨|全领域探索轨|Exploration\s+Track|Broad\s+Exploration)",
    re.IGNORECASE,
)
_DEEP_SWARM_EXEC_RE = re.compile(
    r"(?:Swarm|agent-scheduler|multi_agent_pipeline|run_workflow|异模型|红队|并行|多\s*Agent)",
    re.IGNORECASE,
)
_SINGLE_DOMAIN_ESCAPE_RE = re.compile(r"(?:SINGLE_DOMAIN_REASON|单域说明)", re.IGNORECASE)
_FIVE_DOMAIN_HITS_RE = [
    re.compile(r"(?:选品|新市场|赛道|机会研究|市场调研)", re.IGNORECASE),
    re.compile(r"(?:获客|新渠道|流量|群组|展会|社媒)", re.IGNORECASE),
    re.compile(r"(?:转化物料|手册|样品单|机会卡|菜单|模板|话术)", re.IGNORECASE),
    re.compile(r"(?:脚本审计|代码审计|代码缺口|风控审计|引擎审计)", re.IGNORECASE),
    re.compile(r"(?:财税|合规底表|退税|1039|税率|负面清单|PPWR)", re.IGNORECASE),
]
_LAZY_STAGE_EXCUSE_RE = re.compile(
    r"(?:0\s*首单|零首单|冻结期|只修不建|暂未走到|当前阶段用不上|未触发[^\n]{0,16}Swarm|重资产暂不|以后再看|留作冻结期后)",
    re.IGNORECASE,
)
_HOUSEKEEPING_BASENAMES = {
    "readme.md",
    "agents.md",
    "claude.md",
    "skill.md",
    "status.md",
    "kanban.csv",
    "项目状态.md",
    "任务看板.csv",
    "阶段复盘与下一步计划.md",
    "阶段复盘.md",
    "外部平台与第三方配置总账.md",
    "关注博主.json",
}
_LAZY_EXCUSE_RE = re.compile(
    r"^(?:纯知识归仓|纯存档|仅作笔记|仅归档|只写文档|docs\s*only|archive\s*only|just\s*learning|none|无|暂无|n/?a)[。.\s!！]*$",
    re.IGNORECASE,
)
_EMPTY_BUCKET_RE = re.compile(r"^(?:0\s*项|无|暂无|none|n/?a|nil|待定|TBD|-|—)$", re.IGNORECASE)


def _is_non_deliverable_housekeeping_path(rel_path: str, report_rel: str = "") -> bool:
    norm = rel_path.replace("\\", "/").strip().strip('"').lower()
    if _is_learning_artifact_path(rel_path):
        return True
    if report_rel and norm == report_rel.replace("\\", "/").strip().lower():
        return True
    if norm.startswith((".agents/", ".claude/")):
        return True
    base = Path(norm).name
    if base in _HOUSEKEEPING_BASENAMES:
        return True
    return False


def _verify_swarm_dir_evidence(swarm_dir: Path) -> tuple[bool, list[str], dict[str, Any]]:
    """Verify disk evidence of an external Swarm run (swarm-summary.json and/or 00-redteam-audit.md)."""
    info: dict[str, Any] = {
        "swarm_dir": str(swarm_dir),
        "summary_found": False,
        "summary_ok": False,
        "redteam_found": False,
        "redteam_bytes": 0,
        "deliverable_md_count": 0,
    }
    errors: list[str] = []
    if not swarm_dir.is_dir():
        return False, [f"Swarm directory not found: {swarm_dir}"], info

    summary_path = swarm_dir / "swarm-summary.json"
    if summary_path.is_file():
        info["summary_found"] = True
        try:
            sdata = json.loads(_read_utf8(summary_path))
            info["summary_ok"] = bool(sdata.get("ok"))
            if not info["summary_ok"]:
                errors.append(f"`{summary_path.name}` reports ok=false (incomplete or failed Swarm run).")
        except json.JSONDecodeError as exc:
            errors.append(f"`{summary_path.name}` is not valid JSON: {exc.msg}")

    redteam_path = swarm_dir / "00-redteam-audit.md"
    if redteam_path.is_file():
        rsize = redteam_path.stat().st_size
        info["redteam_found"] = True
        info["redteam_bytes"] = rsize
        if rsize < 500:
            errors.append(f"`{redteam_path.name}` is too small ({rsize}B < 500B).")

    md_files = [
        p for p in swarm_dir.glob("*.md")
        if p.name != "00-redteam-audit.md" and p.stat().st_size >= 1000
    ]
    info["deliverable_md_count"] = len(md_files)

    if not info["summary_found"] and not info["redteam_found"]:
        errors.append("Swarm dir lacks both `swarm-summary.json` and `00-redteam-audit.md`.")
    if info["deliverable_md_count"] == 0:
        errors.append("Swarm dir has 0 substantial Markdown deliverables (>=1000B).")

    return len(errors) == 0, errors, info


def _extract_markdown_section(text: str, heading_query: str) -> str | None:
    """Extract the first ATX heading section whose title contains heading_query."""
    lines = text.splitlines()
    query_low = heading_query.strip().lower()
    in_fence = False
    start_idx: int | None = None
    start_level = 7
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if not m:
            continue
        lvl = len(m.group(1))
        title = m.group(2).strip()
        if start_idx is None:
            if query_low in title.lower():
                start_idx = idx
                start_level = lvl
        elif lvl <= start_level:
            return "\n".join(lines[start_idx:idx])
    if start_idx is not None:
        return "\n".join(lines[start_idx:])
    return None


def _split_four_buckets(text: str) -> dict[str, str]:
    """Slice handoff Markdown into the 4 closure bucket blocks in document order."""
    hits: list[tuple[int, str, str]] = []
    seen_keys: set[str] = set()
    for line_idx, raw_line in enumerate(text.splitlines()):
        cleaned = re.sub(r"^[\s>#*\-\d.、]+", "", raw_line).strip()
        label_head = re.sub(r"^(?:[一二三四五六七八九十]+、|\*+|`+)", "", cleaned).strip()
        # Match only lines that open with one of the 4 bucket headers (not prose mentions).
        for key, label, pat in _HANDOFF_BUCKET_SPECS:
            if key not in seen_keys and pat.match(label_head):
                hits.append((line_idx, key, label))
                seen_keys.add(key)
                break
    lines = text.splitlines()
    buckets: dict[str, str] = {}
    for pos, (start_line, key, _) in enumerate(hits):
        end_line = hits[pos + 1][0] if pos + 1 < len(hits) else len(lines)
        buckets[key] = "\n".join(lines[start_line:end_line]).strip()
    return buckets


def _render_handoff_template(lang: str) -> str:
    if lang == "en":
        return (
            "### Post-Learning Review & Action Handoff (YYYY-MM-DD)\n\n"
            "- **Live Status Grounding**: Cite current project status, open bottlenecks, and active queues.\n"
            "- **Execution Stack Audit**: Checked `prompts/`, project `SKILL.md`s, and scripts -> list updated files or exact paths verified aligned.\n"
            "- **Already Applied**: <Repo docs, L2 sources, L1.5 playbooks, skill/prompt/script updates completed this pass>\n"
            "- **Gap Fixes & Low-Cost Experiments**:\n"
            "  - **Core Track**: <Concrete checks/fixes/materials advancing live active tracks, linked to verified repo files>\n"
            "  - **Exploration Track**: <Multi-domain deep research / new channels / tax-compliance baselines / creative experiments run via external `agent-scheduler` / `multi_agent_pipeline` Swarm + cross-model Red-Team, linked to verified deliverables; or `NO_ACTIVE_GAP_REASON: <12+ chars grounded reason>` if none apply>\n"
            "- **Staged for Trigger**: <Playbooks reserved for future milestones (post-sample / shipping / scale)>\n"
            "- **Owner Sign-Off Needed**: <Explicit decisions, money, outbound sends, or `0 items`>\n"
        )
    return (
        "### 本轮学习收口与业务推进（YYYY-MM-DD）\n\n"
        "- **现状对标**：引用当前 `项目状态.md`、在途队列与真实卡点。\n"
        "- **执行栈核查**：已核对 `prompts/`、项目 `SKILL.md` 与校验脚本 -> 写明具体同步文件或核查结论。\n"
        "- **已顺手落地**：<本轮完成的 L2 图文、L1.5 独立操作节、手册、项目技能、提示词与脚本改动>\n"
        "- **当下查漏补缺与探索小实验**：\n"
        "  - **主营提效轨**：<针对现役赛道落地的实证成品、物料、脚本审计或查漏动作，附仓内文件链接>\n"
        "  - **全域探索与行动轨**：<对照 5 大类矩阵、优先经 `agent-scheduler` / `multi_agent_pipeline.py` 派发外部 Swarm（低成本 `dsh` 并发 + 异模型红队盲审）产出的实证报告/底表/渠道名单，附仓内文件链接；如确无现阶段动作，须写 `本轮无现阶段动作原因：<结合现状说明，至少12字>` >\n"
        "- **已备好待触发**：<等后续接单、出货或放量节点才启用的预案>\n"
        "- **需老板拍板**：<需决策的红线/资金/外发项，无则写 `0 项`>\n"
    )


def cmd_check_handoff(args: argparse.Namespace) -> int:
    if args.emit_template:
        tpl = _render_handoff_template(args.emit_template)
        return _emit(
            {"ok": True, "lang": args.emit_template, "template": tpl, "remedies": []},
            [tpl.rstrip()],
            args.json,
            0,
        )

    source_count = sum([bool(args.report), args.text is not None, bool(args.stdin)])
    if source_count != 1:
        return _emit(
            {
                "ok": False,
                "error": "Provide exactly one of --report, --text, --stdin (or use --emit-template).",
                "remedies": ["Pass --report path/to/review.md or --stdin or --emit-template zh"],
            },
            ["[ERROR] Provide exactly one of --report, --text, --stdin (or --emit-template)."],
            args.json,
            2,
        )

    report_path: Path | None = None
    location_label = "handoff"
    if args.report:
        report_path = Path(args.report)
        if not report_path.is_file():
            return _emit(
                {"ok": False, "error": f"Report file not found: {report_path}", "remedies": ["Pass an existing Markdown report"]},
                [f"[ERROR] Report file not found: {report_path}"],
                args.json,
                2,
            )
        raw_text = _read_utf8(report_path)
        location_label = report_path.name
    elif args.text is not None:
        raw_text = args.text
    else:
        raw_text = sys.stdin.read()

    check_text = raw_text
    if args.section:
        extracted = _extract_markdown_section(raw_text, args.section)
        if extracted is None:
            return _emit(
                {
                    "ok": False,
                    "error": f"Section heading matching `{args.section}` not found.",
                    "remedies": ["Pass an exact substring of the target Markdown heading"],
                },
                [f"[ERROR] Section heading matching `{args.section}` not found."],
                args.json,
                2,
            )
        check_text = extracted

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    live_match = _HANDOFF_LIVE_RE.search(check_text)
    if not live_match or not _HANDOFF_GROUNDED_SIGNAL_RE.search(check_text):
        errors.append({
            "code": "MISSING_LIVE_STATUS_GROUNDING",
            "location": location_label,
            "detail": "Handoff must reference live repo status/queues (`现状对标`/`Live Status` + real status metrics or files).",
        })

    has_exec_label = bool(_HANDOFF_EXEC_LABEL_RE.search(check_text))
    has_exec_artifact = bool(_HANDOFF_EXEC_ARTIFACT_RE.search(check_text))
    has_exec_outcome = bool(_HANDOFF_EXEC_OUTCOME_RE.search(check_text))
    if not ((has_exec_label and (has_exec_artifact or has_exec_outcome)) or (has_exec_artifact and has_exec_outcome)):
        errors.append({
            "code": "MISSING_EXECUTION_STACK_AUDIT",
            "location": location_label,
            "detail": "Handoff must explicitly audit active execution layers (`执行栈核查` / `prompts/` / `SKILL.md` / `scripts/`) and state synced files or verified alignment.",
        })

    buckets = _split_four_buckets(check_text)
    missing_buckets = [label for key, label, _ in _HANDOFF_BUCKET_SPECS if key not in buckets]
    if missing_buckets:
        errors.append({
            "code": "MISSING_FOUR_BUCKETS",
            "location": location_label,
            "detail": f"Missing required 4-bucket section(s): {', '.join(missing_buckets)}",
        })

    has_valid_no_gap_reason = False
    if "active_push" in buckets:
        active_block = buckets["active_push"]
        reason_match = _NO_ACTIVE_GAP_RE.search(active_block)
        if reason_match:
            reason_val = reason_match.group(1).strip()
            compact_len = len(re.sub(r"\s+", "", reason_val))
            if compact_len < 12 or _LAZY_EXCUSE_RE.match(reason_val):
                errors.append({
                    "code": "DOC_ONLY_HANDOFF",
                    "location": location_label,
                    "detail": "`NO_ACTIVE_GAP_REASON` / `本轮无现阶段动作原因` must explain in >=12 non-space chars why no live-status action applies right now (rejecting doc-only excuses).",
                })
            else:
                has_valid_no_gap_reason = True
        else:
            # Strip the leading bucket heading label to inspect substantive payload.
            first_line, *rest_lines = active_block.splitlines()
            after_colon = ""
            if "：" in first_line:
                after_colon = first_line.split("：", 1)[1].strip()
            elif ":" in first_line:
                after_colon = first_line.split(":", 1)[1].strip()
            payload_text = "\n".join([after_colon, *rest_lines]).strip()
            stripped_payload = re.sub(r"^[\s>*\-\d.、]+", "", payload_text, flags=re.MULTILINE).strip()
            compact_payload = re.sub(r"\s+", "", stripped_payload)
            if not compact_payload or _EMPTY_BUCKET_RE.match(stripped_payload) or _LAZY_EXCUSE_RE.match(stripped_payload) or len(compact_payload) < 10:
                errors.append({
                    "code": "DOC_ONLY_HANDOFF",
                    "location": location_label,
                    "detail": "Gap Fixes & Low-Cost Experiments bucket cannot be empty or doc-only; add concrete checks/experiments or provide a grounded `NO_ACTIVE_GAP_REASON: ...`.",
                })

    verified_non_l2_deliverables: list[str] = []
    verified_l2_study_links: list[str] = []
    report_rel_posix = ""
    if args.repo_root:
        repo_root = Path(args.repo_root).resolve()
        if report_path is not None:
            try:
                report_rel_posix = report_path.resolve().relative_to(repo_root).as_posix()
            except ValueError:
                report_rel_posix = report_path.name
        search_roots: list[Path] = []
        if report_path is not None:
            search_roots.append(report_path.resolve().parent)
        search_roots.append(repo_root)
        stripped_md = _FENCED_CODE_RE.sub("", check_text)
        for m in _MD_LINK_RE.finditer(stripped_md):
            raw_target = unquote(m.group(1).strip())
            if raw_target.startswith(("http://", "https://", "mailto:", "#", "{", "<")):
                continue
            rel_target = raw_target.split("#", 1)[0].split("?", 1)[0].strip()
            if not rel_target:
                continue
            resolved_path: Path | None = None
            for base in search_roots:
                cand = (base / rel_target).resolve()
                if cand.exists():
                    resolved_path = cand
                    break
            if resolved_path is None:
                item = {
                    "code": "UNVERIFIED_FILE_REF",
                    "location": location_label,
                    "detail": f"Referenced local link `{rel_target}` does not exist under repository root.",
                }
                if args.strict:
                    errors.append(item)
                else:
                    warnings.append(item)
            else:
                try:
                    rel_from_root = resolved_path.relative_to(repo_root).as_posix()
                except ValueError:
                    rel_from_root = rel_target.replace("\\", "/")
                if _is_learning_artifact_path(rel_from_root):
                    base_low = Path(rel_from_root).name.lower()
                    if base_low.endswith(".md") and base_low != "readme.md" and "排期表" not in base_low:
                        if rel_from_root not in verified_l2_study_links:
                            verified_l2_study_links.append(rel_from_root)
                elif not _is_non_deliverable_housekeeping_path(rel_from_root, report_rel=report_rel_posix):
                    if rel_from_root not in verified_non_l2_deliverables:
                        verified_non_l2_deliverables.append(rel_from_root)

    swarm_evidence: dict[str, Any] | None = None
    swarm_dir_raw = getattr(args, "swarm_dir", None)
    if swarm_dir_raw:
        sw_ok, sw_errs, swarm_evidence = _verify_swarm_dir_evidence(Path(swarm_dir_raw))
        if not sw_ok:
            for sw_err in sw_errs:
                errors.append({
                    "code": "INVALID_SWARM_EVIDENCE",
                    "location": location_label,
                    "detail": sw_err,
                })

    a9_closure_eval: dict[str, Any] | None = None
    a9_shadow_eval: dict[str, Any] | None = None
    a9_gate_active = False

    require_swarm = bool(getattr(args, "require_swarm", False))
    min_l2_for_swarm = int(getattr(args, "min_l2_for_swarm", 3))
    if getattr(args, "require_deep", False) and not has_valid_no_gap_reason:
        # Resolve A9 deep-evidence gate if repo has A9 governance enabled
        eff_root = Path(args.repo_root).resolve() if args.repo_root else None
        if eff_root is None and report_path is not None:
            for parent in (report_path.resolve().parent, *report_path.resolve().parent.parents):
                if (parent / ".git").exists() or (parent / ".agents").is_dir():
                    eff_root = parent
                    break
        a9_gate = _load_repo_a9_gate(eff_root) if eff_root is not None else None
        a9_enforced_pass = False
        a9_tactical_mode = False
        if a9_gate is not None and eff_root is not None:
            a9_gate_active = True
            sdir = _resolve_repo_state_dir(eff_root, getattr(args, "state_dir", "") or "")
            a9_pol = a9_gate.get_a9_policy(state_dir=sdir)
            pilot_mode = (getattr(args, "pilot_mode", "") or a9_pol["a9_pilot_mode"]).strip().lower()
            p_active = (getattr(args, "policy_version", "") or a9_pol["active_policy_version"]).strip()
            bundle_id = _discover_bundle_id_for_handoff(
                eff_root,
                report_path,
                getattr(args, "bundle_id", "") or "",
            )
            ev = a9_gate.evaluate_learning_closure(
                bundle_id,
                p_active,
                repo_root=eff_root,
                state_dir=sdir,
            )
            a9_closure_eval = ev
            if pilot_mode == "shadow":
                a9_shadow_eval = {
                    "mode": "shadow",
                    "bundle_id": bundle_id,
                    "would_pass": bool(ev.get("closure_complete")),
                    "decision_valid": bool(ev.get("decision_valid")),
                    "projection_synced": bool(ev.get("projection_synced")),
                    "error_code": str(ev.get("error_code") or ""),
                    "error": str(ev.get("error") or ""),
                }
                a9_gate.append_shadow_event(
                    sdir,
                    {
                        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "action": "check-handoff",
                        **a9_shadow_eval,
                    },
                )
            elif pilot_mode == "enforce":
                if ev.get("closure_complete"):
                    a9_enforced_pass = True
                    a9_tactical_mode = str(ev.get("applicability_mode") or "") == "tactical_zero_external_shard"
                else:
                    errors.append({
                        "code": str(ev.get("error_code") or "MISSING_A9_COMMITTED_DECISION"),
                        "location": location_label,
                        "detail": str(ev.get("error") or "A9 deep-evidence closure incomplete (DECISION_VALID and PROJECTION_SYNCED both required)."),
                    })

        scope_text = buckets.get("active_push", "") or check_text
        if not (_DEEP_CORE_TRACK_RE.search(scope_text) and _DEEP_EXPLORE_TRACK_RE.search(scope_text)):
            errors.append({
                "code": "MISSING_DUAL_TRACK_COVERAGE",
                "location": location_label,
                "detail": "--require-deep requires explicit dual-track actions (`主营提效轨` + `全域探索与行动轨`, or `Core Track` + `Exploration Track`) in the Gap Fixes & Experiments bucket.",
            })
        has_swarm_exec = bool(_DEEP_SWARM_EXEC_RE.search(check_text)) or bool(swarm_evidence and swarm_evidence.get("summary_ok"))
        has_single_escape = bool(_SINGLE_DOMAIN_ESCAPE_RE.search(check_text))
        domain_hit_count = sum(1 for pat in _FIVE_DOMAIN_HITS_RE if pat.search(check_text))
        is_batch_learning = len(verified_l2_study_links) >= min_l2_for_swarm

        if require_swarm:
            if not (swarm_evidence and not any(e["code"] == "INVALID_SWARM_EVIDENCE" for e in errors)):
                if not (_DEEP_SWARM_EXEC_RE.search(check_text) and not has_single_escape):
                    errors.append({
                        "code": "BATCH_SWARM_REQUIRED",
                        "location": location_label,
                        "detail": "--require-swarm requires verified `--swarm-dir` disk evidence or concrete external Swarm + cross-model Red-Team execution (no `单域说明` bypass).",
                    })
        elif a9_enforced_pass:
            # Gate A9 authoritative closure (`DECISION_VALID ∧ PROJECTION_SYNCED`) verified both standard and tactical_zero_external_shard modes.
            pass
        elif is_batch_learning and has_single_escape and not (swarm_evidence and swarm_evidence.get("deliverable_md_count", 0) > 0):
            errors.append({
                "code": "BATCH_SWARM_REQUIRED",
                "location": location_label,
                "detail": f"Batch learning with >={min_l2_for_swarm} L2 study docs ({len(verified_l2_study_links)} linked) cannot bypass Stage-2 external Swarm or A9 closure via `单域说明`/`SINGLE_DOMAIN_REASON` or single atomic card.",
            })
        elif not has_swarm_exec:
            if not (has_single_escape and domain_hit_count >= 2):
                errors.append({
                    "code": "MISSING_SWARM_OR_MULTIDOMAIN_SIGNAL",
                    "location": location_label,
                    "detail": "--require-deep requires verified Gate A9 closure (`close-learning-a9`), concrete Swarm/cross-model Red-Team execution, or a grounded `SINGLE_DOMAIN_REASON`/`单域说明` after scanning >=2 domains (single-card shortcut removed).",
                })
        elif has_single_escape and _LAZY_STAGE_EXCUSE_RE.search(check_text) and not (swarm_evidence and swarm_evidence.get("deliverable_md_count", 0) > 0):
            errors.append({
                "code": "STAGE_LIMITED_BYPASS",
                "location": location_label,
                "detail": "Stage/freeze excuses (`0首单`/`冻结期`/`只修不建`/`暂未走到`/`未触发Swarm`) cannot be used inside `单域说明` to skip read-only external Swarm research or deliverables.",
            })

        has_real_deliverable = bool(verified_non_l2_deliverables) or bool(
            swarm_evidence and swarm_evidence.get("deliverable_md_count", 0) > 0
        )
        if args.repo_root and not has_real_deliverable and not a9_enforced_pass:
            errors.append({
                "code": "MISSING_VERIFIABLE_DELIVERABLE",
                "location": location_label,
                "detail": "--require-deep with --repo-root requires at least one verified local link to a genuine non-L2 empirical deliverable (excluding index/status/kanban/skill housekeeping files like `README.md`, `项目状态.md`, `任务看板.csv`, `.agents/skills/*`).",
            })

    ok = len(errors) == 0
    if ok and not a9_gate_active:
        receipt_root = Path(args.repo_root).resolve() if args.repo_root else None
        if receipt_root is None and args.report:
            cand_root = Path(args.report).resolve().parent
            for parent in (cand_root, *cand_root.parents):
                if (parent / ".git").exists() or (parent / ".agents").is_dir():
                    receipt_root = parent
                    break
        if receipt_root is not None:
            _write_handoff_receipt(
                receipt_root,
                require_deep=bool(getattr(args, "require_deep", False)),
                topic_key=getattr(args, "bundle_id", "") or "default",
            )
    remedies = [f"{e['location']}: {e['detail']}" for e in errors]
    lines = [
        f"[check-handoff] {'OK' if ok else 'FAIL'} | buckets={len(buckets)}/4 | ERROR={len(errors)} | WARN={len(warnings)}"
    ]
    for e in errors:
        lines.append(f"  [ERROR] ({e['code']}) {e['location']}: {e['detail']}")
    for w in warnings:
        lines.append(f"  [WARN ] ({w['code']}) {w['location']}: {w['detail']}")
    out_payload: dict[str, Any] = {
        "ok": ok,
        "buckets_found": sorted(buckets.keys()),
        "verified_deliverables": verified_non_l2_deliverables,
        "l2_study_links_count": len(verified_l2_study_links),
        "swarm_evidence": swarm_evidence,
        "errors": errors,
        "warnings": warnings,
        "remedies": remedies,
    }
    if a9_closure_eval is not None:
        out_payload["a9_closure"] = a9_closure_eval
    if a9_shadow_eval is not None:
        out_payload["a9_shadow"] = a9_shadow_eval
    return _emit(out_payload, lines, args.json, 0 if ok else 1)


def _is_learning_artifact_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip().strip('"')
    return norm.startswith("视频学习/") or norm == "视频学习" or norm == ".agents/.video-triage-ledger.json"


def _path_targets_learning_artifact(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/").strip().strip('"').strip("'")
    if not norm:
        return False
    if _is_learning_artifact_path(norm):
        return True
    return (
        "/视频学习/" in norm
        or norm.endswith("/视频学习")
        or norm.endswith("/.agents/.video-triage-ledger.json")
        or norm == ".video-triage-ledger.json"
        or norm.endswith("/.video-triage-ledger.json")
    )


_LEARNING_WRITE_TOOL_NAMES = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "create_file",
    "write",
    "edit",
    "multiedit",
    "notebookedit",
})
_LEARNING_PATH_ARG_KEYS = frozenset({
    "path",
    "file_path",
    "targetfile",
    "target_file",
    "absolutepath",
    "destination",
    "dest",
})
_SHELL_TOOL_NAMES = frozenset({
    "run_command",
    "run_shell_command",
    "bash",
    "shell",
    "execute_command",
    "terminal",
})
_SUBAGENT_TOOL_NAMES = frozenset({
    "invoke_subagent",
    "run_workflow",
    "agent",
    "task",
})
_READONLY_SUBAGENT_TYPES = frozenset({
    "research",
    "browser",
    "image-generator",
    "explore",
})
_SHELL_MUTATION_RE = re.compile(
    r"(write_text|write_bytes|Set-Content|Out-File|Add-Content|New-Item|Copy-Item|Move-Item|Remove-Item|"
    r"shutil\.(copy|move|rmtree)|sed\s+-i|\btee\s+|>>|(?<!2)>\s*['\"\w.\\/-]|\b(mkdir|mv|cp|rm)\s+|"
    r"open\([^)]*['\"][wax+])",
    re.IGNORECASE,
)
_LEDGER_MUTATION_RE = re.compile(
    r"triage-ledger.*(--action\s+(record|delete|remove|reset|import|update)|\b(record|delete|remove|reset)\b)",
    re.IGNORECASE | re.DOTALL,
)


def _shell_command_mutates_learning_artifact(cmd: str) -> bool:
    if not cmd:
        return False
    if "triage-ledger" in cmd and _LEDGER_MUTATION_RE.search(cmd):
        return True
    if "视频学习" not in cmd and ".video-triage-ledger.json" not in cmd:
        return False
    return bool(_SHELL_MUTATION_RE.search(cmd))


def _tool_call_mutates_learning_artifact(tool_name: str, tool_args: Any) -> bool:
    name = (tool_name or "").strip().lower()
    if isinstance(tool_args, str):
        try:
            tool_args = json.loads(tool_args)
        except json.JSONDecodeError:
            tool_args = {}
    if not isinstance(tool_args, dict):
        return False

    if name in _LEARNING_WRITE_TOOL_NAMES:
        for k, v in tool_args.items():
            if k.lower() in _LEARNING_PATH_ARG_KEYS and isinstance(v, str):
                if _path_targets_learning_artifact(v):
                    return True
        return False

    if name in _SHELL_TOOL_NAMES:
        for k in ("CommandLine", "command", "cmd", "script"):
            val = tool_args.get(k)
            if isinstance(val, str) and _shell_command_mutates_learning_artifact(val):
                return True
        return False

    if name in _SUBAGENT_TOOL_NAMES:
        sub_type = str(tool_args.get("TypeName") or tool_args.get("subagent_type") or "").strip().lower()
        if sub_type in _READONLY_SUBAGENT_TYPES:
            return False
        prompt_text = " ".join(
            str(tool_args.get(k) or "") for k in ("Prompt", "prompt", "Script", "Description")
        )
        if ("视频学习/" in prompt_text or ".video-triage-ledger.json" in prompt_text) and re.search(
            r"(写入|新建|创建|生成|入库|更新|编辑|落盘|write|edit|create|ingest|record)",
            prompt_text,
            re.IGNORECASE,
        ):
            return True
    return False


def _read_transcript_tail(payload: dict[str, Any], max_bytes: int = 65536) -> str | None:
    tpath_raw = payload.get("transcriptPath") or payload.get("transcript_path")
    if not isinstance(tpath_raw, str) or not tpath_raw.strip():
        return None
    tpath = Path(tpath_raw)
    if not tpath.is_file():
        return None
    try:
        with tpath.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            raw = fh.read()
            if start > 0:
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _session_touched_learning_artifacts(payload: dict[str, Any]) -> bool | None:
    """Return True if this session mutated learning artifacts (or failed check-handoff),
    False if a structured transcript proves zero learning mutations, or None if indeterminate."""
    text = _read_transcript_tail(payload, max_bytes=4 * 1024 * 1024)
    if text is None:
        return None

    is_structured = False
    for line in text.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        # Antigravity JSONL schema (step_index / PLANNER_RESPONSE / tool_calls)
        if "step_index" in obj or "tool_calls" in obj or obj.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC"):
            is_structured = True
            tool_calls = obj.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict) and _tool_call_mutates_learning_artifact(
                        str(tc.get("name") or ""), tc.get("args")
                    ):
                        return True

        # Claude Code JSONL schema (message.content[].type == "tool_use")
        msg = obj.get("message")
        if isinstance(msg, dict) and ("role" in msg or "content" in msg):
            is_structured = True
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        if _tool_call_mutates_learning_artifact(
                            str(block.get("name") or ""), block.get("input")
                        ):
                            return True

    if not is_structured:
        return None

    # If the current turn itself ran check-handoff and it failed, keep guarding this session.
    turn_tail = text[-65536:]
    last_input = payload.get("lastUserInput") or payload.get("prompt")
    if isinstance(last_input, str) and len(last_input.strip()) >= 6:
        idx = turn_tail.rfind(last_input.strip()[:48])
        if idx != -1:
            turn_tail = turn_tail[idx:]
    if "check-handoff" in turn_tail:
        after_last = turn_tail[turn_tail.rfind("check-handoff") :]
        if '"ok": false' in after_last or "[check-handoff] FAIL" in after_last:
            return True

    return False


def _collect_dirty_learning_files(root: Path, git_out: str) -> list[str]:
    dirty_learning: list[str] = []
    for line in git_out.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip()
        parts = raw_path.split(" -> ")
        if not any(_is_learning_artifact_path(p) for p in parts):
            continue
        rel = parts[-1].replace("\\", "/").strip().strip('"')
        cand = root / rel
        if rel.endswith("/") and cand.is_dir():
            for sub in sorted(cand.rglob("*")):
                if sub.is_file():
                    try:
                        dirty_learning.append(sub.relative_to(root).as_posix())
                    except ValueError:
                        pass
        else:
            dirty_learning.append(rel)
    return sorted(set(dirty_learning))


def _compute_dirty_learning_fingerprint(root: Path, dirty_paths: list[str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(set(dirty_paths)):
        p = root / rel
        if p.is_file():
            try:
                st = p.stat()
                if st.st_size <= 5 * 1024 * 1024:
                    fh = hashlib.sha256(p.read_bytes()).hexdigest()
                    h.update(f"{rel}\0{fh}\n".encode("utf-8"))
                else:
                    h.update(f"{rel}\0{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
            except OSError:
                h.update(f"{rel}\0ERR\n".encode("utf-8"))
        else:
            h.update(f"{rel}\0MISSING\n".encode("utf-8"))
    return h.hexdigest()


def _handoff_receipt_path(root: Path) -> Path:
    return root / ".agents" / ".handoff-verified.json"


def _write_handoff_receipt(root: Path, *, require_deep: bool, topic_key: str = "default") -> None:
    agents_dir = root / ".agents"
    if not agents_dir.is_dir():
        return
    rc, git_out, _ = _run_cmd(
        ["git", "-c", "core.quotepath=false", "-C", str(root), "status", "--porcelain", "-uall"],
        timeout=4,
    )
    if rc != 0 or not git_out:
        return
    dirty_learning = _collect_dirty_learning_files(root, git_out)
    if not dirty_learning:
        return
    dirty_l2_docs = [
        p for p in dirty_learning
        if p.lower().endswith(".md") and Path(p).name.lower() != "readme.md" and "排期表" not in p
    ]
    rpath = _handoff_receipt_path(root)
    topics: dict[str, Any] = {}
    if rpath.is_file():
        try:
            existing = json.loads(rpath.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and int(existing.get("schema_version") or 0) == 2 and isinstance(existing.get("topics"), dict):
                topics = dict(existing["topics"])
        except (OSError, json.JSONDecodeError):
            topics = {}
    slot_key = (topic_key or "default").strip() or "default"
    topics[slot_key] = {
        "fingerprint": _compute_dirty_learning_fingerprint(root, dirty_learning),
        "dirty_count": len(dirty_learning),
        "dirty_l2_count": len(dirty_l2_docs),
        "require_deep": bool(require_deep),
        "verified_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        with _ledger_file_lock(root):
            _atomic_write_json_fsync(rpath, {"schema_version": 2, "topics": topics})
    except OSError:
        pass


def _receipt_matches_dirty_learning(root: Path, dirty_learning: list[str], *, dirty_l2_count: int) -> bool:
    rpath = _handoff_receipt_path(root)
    if not rpath.is_file():
        return False
    try:
        data = json.loads(rpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict) or int(data.get("schema_version") or 0) != 2:
        return False
    topics = data.get("topics")
    if not isinstance(topics, dict) or not topics:
        return False
    expected_fp = _compute_dirty_learning_fingerprint(root, dirty_learning)
    for slot in topics.values():
        if not isinstance(slot, dict):
            continue
        if dirty_l2_count >= 2 and not slot.get("require_deep"):
            continue
        if slot.get("fingerprint") == expected_fp:
            return True
    return False


def _parse_yaml_frontmatter_and_body(text: str) -> tuple[dict[str, Any] | None, str, str | None]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", text, re.DOTALL)
    if not m:
        return None, text, "Missing YAML frontmatter block (`--- ... ---`)"
    raw_yaml, body = m.group(1), m.group(2)
    try:
        import yaml  # type: ignore[import-untyped]

        parsed = yaml.safe_load(raw_yaml)
    except ImportError:
        # Lightweight fallback parser when PyYAML is not installed (handles inline lists & scalars)
        parsed = {}
        for line in raw_yaml.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            kv = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", s)
            if not kv:
                continue
            k, v = kv.group(1), kv.group(2).strip()
            if v.startswith("[") and v.endswith("]"):
                inner = v[1:-1].strip()
                parsed[k] = [
                    x.strip().strip('"').strip("'")
                    for x in inner.split(",")
                    if x.strip()
                ] if inner else []
            elif re.fullmatch(r"-?\d+", v):
                parsed[k] = int(v)
            else:
                if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                    v = v[1:-1]
                parsed[k] = v
    except Exception as exc:
        return None, body, f"Invalid YAML frontmatter: {exc}"
    if not isinstance(parsed, dict):
        return None, body, "YAML frontmatter must be a mapping"
    return parsed, body, None


def _detect_active_stage_from_repo(cards_dir: Path) -> str:
    for parent in (cards_dir.parent, cards_dir.parent.parent, Path.cwd()):
        pol_path = parent / "scripts" / "soho-policy.default.json"
        if pol_path.is_file():
            try:
                pol = json.loads(_read_utf8(pol_path))
                st = str(pol.get("current_business_stage") or "").strip()
                if st in _CARD_VALID_BUSINESS_STAGES:
                    return st
            except (OSError, json.JSONDecodeError):
                pass
    return ""


def _validate_str_list_field(
    fm: dict[str, Any],
    field: str,
    rel: str,
    errors: list[dict[str, str]],
    *,
    allow_empty: bool = False,
) -> list[str]:
    val = fm.get(field)
    if val is None and allow_empty:
        return []
    if not isinstance(val, list):
        errors.append({
            "code": "INVALID_CARD_LIST_FIELD",
            "location": rel,
            "detail": f"Frontmatter field `{field}` must be a YAML list of strings.",
        })
        return []
    cleaned = [str(x).strip() for x in val if str(x).strip()]
    if not allow_empty and not cleaned:
        errors.append({
            "code": "INVALID_CARD_LIST_FIELD",
            "location": rel,
            "detail": f"Frontmatter field `{field}` must be a non-empty list.",
        })
    return cleaned


def cmd_check_cards(args: argparse.Namespace) -> int:
    cards_dir = Path(args.path).resolve()
    if not cards_dir.is_dir():
        return _emit(
            {
                "ok": False,
                "error": f"Cards directory not found: {cards_dir}",
                "remedies": ["Create playbooks/cards/<domain>/<card_id>.md or pass --path <dir>"],
            },
            [f"[ERROR] Cards directory not found: {cards_dir}"],
            args.json,
            2,
        )

    max_body_chars = max(50, int(args.max_body_chars))
    max_index_bytes = max(512, int(args.max_index_bytes))
    active_stage = (args.active_stage or "").strip() or _detect_active_stage_from_repo(cards_dir)
    index_path: Path | None = None
    if args.index:
        index_path = Path(args.index).resolve()
    else:
        cand_idx = cards_dir.parent / "INDEX.md"
        if cand_idx.is_file():
            index_path = cand_idx

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    parsed_cards: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}

    md_files = sorted(
        p for p in cards_dir.rglob("*.md")
        if p.is_file() and p.name.lower() != "readme.md"
    )
    if not md_files:
        errors.append({
            "code": "NO_CARDS_FOUND",
            "location": str(cards_dir),
            "detail": "No atomic playbook card Markdown files found under cards directory.",
        })

    for md_path in md_files:
        try:
            rel = md_path.relative_to(cards_dir).as_posix()
        except ValueError:
            rel = md_path.name
        rel_parts = Path(rel).parts
        domain = rel_parts[0] if len(rel_parts) >= 2 else ""
        if domain not in _CARD_VALID_DOMAINS:
            errors.append({
                "code": "INVALID_CARD_DOMAIN",
                "location": rel,
                "detail": f"Card must live under one of {sorted(_CARD_VALID_DOMAINS)}, got `{domain or '<root>'}`.",
            })

        raw_text = _read_utf8(md_path)
        for h_issue in _find_hygiene_issues(raw_text, rel):
            errors.append(h_issue)

        fm, body, parse_err = _parse_yaml_frontmatter_and_body(raw_text)
        if parse_err or fm is None:
            errors.append({
                "code": "MISSING_OR_INVALID_FRONTMATTER",
                "location": rel,
                "detail": parse_err or "Missing YAML frontmatter",
            })
            continue

        cid = str(fm.get("card_id") or "").strip()
        if not cid:
            errors.append({"code": "MISSING_CARD_FIELD", "location": rel, "detail": "Missing frontmatter `card_id`."})
        else:
            if not _KEBAB_RE.fullmatch(cid):
                errors.append({"code": "INVALID_CARD_ID", "location": rel, "detail": f"`card_id` must be kebab-case, got `{cid}`."})
            if cid != md_path.stem:
                errors.append({
                    "code": "CARD_ID_MISMATCH",
                    "location": rel,
                    "detail": f"Frontmatter card_id `{cid}` does not match filename `{md_path.stem}.md`.",
                })
            if cid in by_id:
                errors.append({
                    "code": "DUPLICATE_CARD_ID",
                    "location": rel,
                    "detail": f"Duplicate card_id `{cid}` (also in `{by_id[cid]['rel']}`).",
                })

        title = str(fm.get("title") or "").strip()
        if not title:
            errors.append({"code": "MISSING_CARD_FIELD", "location": rel, "detail": "Missing frontmatter `title`."})

        bstage = str(fm.get("business_stage") or "").strip()
        if bstage not in _CARD_VALID_BUSINESS_STAGES:
            errors.append({
                "code": "INVALID_BUSINESS_STAGE",
                "location": rel,
                "detail": f"`business_stage` must be one of {sorted(_CARD_VALID_BUSINESS_STAGES)}, got `{bstage}`.",
            })

        wstages = _validate_str_list_field(fm, "workflow_stage", rel, errors)
        triggers = _validate_str_list_field(fm, "triggers", rel, errors)
        tracks = _validate_str_list_field(fm, "tracks", rel, errors)
        markets = _validate_str_list_field(fm, "markets", rel, errors)
        supersedes = _validate_str_list_field(fm, "supersedes", rel, errors, allow_empty=True)
        evidence_sources = _validate_str_list_field(
            fm, "evidence_sources", rel, errors, allow_empty=bool(args.allow_empty_evidence)
        )

        prio = fm.get("priority")
        if isinstance(prio, bool) or not isinstance(prio, int) or not (1 <= prio <= 100):
            errors.append({
                "code": "INVALID_CARD_PRIORITY",
                "location": rel,
                "detail": f"`priority` must be an integer in 1..100, got `{prio!r}`.",
            })

        status = str(fm.get("status") or "").strip()
        if status not in _CARD_VALID_STATUSES:
            errors.append({
                "code": "INVALID_CARD_STATUS",
                "location": rel,
                "detail": f"`status` must be one of {sorted(_CARD_VALID_STATUSES)}, got `{status}`.",
            })

        upd = fm.get("updated_at")
        upd_str = upd.isoformat() if isinstance(upd, (date, datetime)) else str(upd or "").strip()
        if not _CARD_DATE_RE.fullmatch(upd_str):
            errors.append({
                "code": "INVALID_UPDATED_AT",
                "location": rel,
                "detail": f"`updated_at` must be YYYY-MM-DD, got `{upd_str}`.",
            })

        compact_body = re.sub(r"\s+", "", body.strip())
        body_chars = len(compact_body)
        if body_chars == 0:
            errors.append({"code": "EMPTY_CARD_BODY", "location": rel, "detail": "Card body cannot be empty."})
        elif body_chars > max_body_chars:
            errors.append({
                "code": "CARD_BODY_TOO_LONG",
                "location": rel,
                "detail": f"Card body has {body_chars} non-space chars (limit {max_body_chars}). Keep atomic cards concise.",
            })

        card_rec = {
            "card_id": cid,
            "rel": rel,
            "domain": domain,
            "title": title,
            "business_stage": bstage,
            "workflow_stage": wstages,
            "triggers": triggers,
            "tracks": tracks,
            "markets": markets,
            "priority": prio if isinstance(prio, int) and not isinstance(prio, bool) else 50,
            "status": status,
            "supersedes": supersedes,
            "evidence_sources": evidence_sources,
            "updated_at": upd_str,
            "body_chars": body_chars,
        }
        parsed_cards.append(card_rec)
        if cid and cid not in by_id:
            by_id[cid] = card_rec

    # Cross-card supersedes & overlap checks
    active_cards = [c for c in parsed_cards if c["status"] == "active"]
    for c in active_cards:
        for old_id in c["supersedes"]:
            target = by_id.get(old_id)
            if target is None:
                item = {
                    "code": "SUPERSEDES_TARGET_NOT_FOUND",
                    "location": c["rel"],
                    "detail": f"Card `{c['card_id']}` supersedes `{old_id}`, which was not found in cards directory.",
                }
                (errors if args.strict else warnings).append(item)
            elif target["status"] == "active":
                errors.append({
                    "code": "SUPERSEDED_CARD_STILL_ACTIVE",
                    "location": target["rel"],
                    "detail": f"Card `{old_id}` is superseded by `{c['card_id']}` but still has `status: active`.",
                })

    for i in range(len(active_cards)):
        for j in range(i + 1, len(active_cards)):
            a, b = active_cards[i], active_cards[j]
            if a["domain"] != b["domain"] or a["business_stage"] != b["business_stage"]:
                continue
            shared_ws = set(a["workflow_stage"]) & set(b["workflow_stage"])
            shared_tr = set(a["triggers"]) & set(b["triggers"])
            if shared_ws and (len(shared_tr) >= 2 or (shared_tr and set(a["triggers"]) == set(b["triggers"]))):
                item = {
                    "code": "OVERLAPPING_ACTIVE_CARDS",
                    "location": f"{a['rel']} <-> {b['rel']}",
                    "detail": (
                        f"Active cards `{a['card_id']}` and `{b['card_id']}` overlap on "
                        f"stage={sorted(shared_ws)} triggers={sorted(shared_tr)}; merge or use `supersedes`."
                    ),
                }
                (errors if args.strict else warnings).append(item)

    # Optional INDEX.md size & Stage-Gate isolation audit
    index_audit: dict[str, Any] = {"checked": False}
    if index_path is not None:
        index_audit["checked"] = True
        index_audit["path"] = str(index_path)
        if not index_path.is_file():
            errors.append({
                "code": "MISSING_PLAYBOOK_INDEX",
                "location": str(index_path),
                "detail": "Playbook INDEX.md not found; run `playbook_router.py build-index`.",
            })
        else:
            idx_bytes = index_path.stat().st_size
            idx_text = _read_utf8(index_path)
            index_audit["bytes"] = idx_bytes
            index_audit["max_bytes"] = max_index_bytes
            if idx_bytes > max_index_bytes:
                errors.append({
                    "code": "INDEX_TOO_LARGE",
                    "location": index_path.name,
                    "detail": f"{index_path.name} is {idx_bytes} bytes (limit {max_index_bytes} bytes).",
                })
            if active_stage:
                index_audit["active_stage"] = active_stage
                for c in parsed_cards:
                    cid = c["card_id"]
                    if not cid:
                        continue
                    in_index = bool(re.search(rf"\b{re.escape(cid)}\b", idx_text))
                    if c["status"] == "active" and c["business_stage"] == active_stage:
                        if not in_index:
                            errors.append({
                                "code": "ACTIVE_CARD_MISSING_FROM_INDEX",
                                "location": index_path.name,
                                "detail": f"Active `{active_stage}` card `{cid}` is missing from `{index_path.name}`.",
                            })
                    elif c["business_stage"] != active_stage:
                        if in_index:
                            errors.append({
                                "code": "DORMANT_CARD_LEAKED_IN_INDEX",
                                "location": index_path.name,
                                "detail": f"Dormant `{c['business_stage']}` card `{cid}` leaked into `{index_path.name}` (active={active_stage}).",
                            })

    stage_counts: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    for c in parsed_cards:
        st_k = c["business_stage"] or "unknown"
        stage_counts[st_k] = stage_counts.get(st_k, 0) + 1
        su_k = c["status"] or "unknown"
        status_counts[su_k] = status_counts.get(su_k, 0) + 1

    ok = len(errors) == 0
    payload = {
        "ok": ok,
        "cards_dir": str(cards_dir),
        "total_cards": len(parsed_cards),
        "stage_counts": stage_counts,
        "status_counts": status_counts,
        "active_stage": active_stage,
        "index_audit": index_audit,
        "errors": errors,
        "warnings": warnings,
        "remedies": [f"{e['location']}: {e['detail']}" for e in errors],
    }
    lines = [
        f"[check-cards] {'OK' if ok else 'FAIL'} | cards={len(parsed_cards)} | stages={stage_counts} | ERROR={len(errors)} | WARN={len(warnings)}"
    ]
    if index_audit.get("checked") and "bytes" in index_audit:
        lines.append(
            f"  [INDEX] {index_path.name if index_path else 'INDEX.md'}: {index_audit['bytes']}/{max_index_bytes} bytes"
            + (f" | active_stage={active_stage}" if active_stage else "")
        )
    for e in errors:
        lines.append(f"  [ERROR] ({e['code']}) {e['location']}: {e['detail']}")
    for w in warnings:
        lines.append(f"  [WARN ] ({w['code']}) {w['location']}: {w['detail']}")
    return _emit(payload, lines, args.json, 0 if ok else 1)


def cmd_hook_stop(args: argparse.Namespace) -> int:
    """Dual-host Stop hook (Antigravity + Claude Code): authoritative A9 closure check (no conversation-text bypass)."""
    if args.dry_run_payload:
        raw_stdin = _read_utf8(Path(args.dry_run_payload))
    else:
        raw_stdin = sys.stdin.read()
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    # Preserve native single-turn anti-loop & non-normal termination escape
    if payload.get("continuationActive") or payload.get("stop_hook_active"):
        print("{}")
        return 0
    term_reason = payload.get("terminationReason")
    if isinstance(term_reason, str) and term_reason and term_reason != "NO_TOOL_CALL":
        print("{}")
        return 0

    root_raw = payload.get("cwd")
    if not root_raw and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
        root_raw = payload["workspacePaths"][0]
    if not isinstance(root_raw, str) or not root_raw.strip():
        print("{}")
        return 0
    root = Path(root_raw)
    if not root.is_dir():
        print("{}")
        return 0

    is_claude = "hook_event_name" in payload and "hookEventName" not in payload
    decision_key = "block" if is_claude else "continue"

    # Authoritative Gate A9 path: query outreach.db `CLOSURE_COMPLETE := DECISION_VALID ∧ PROJECTION_SYNCED`
    a9_gate = _load_repo_a9_gate(root)
    if a9_gate is not None:
        sdir = _resolve_repo_state_dir(root, getattr(args, "state_dir", "") or "")
        a9_pol = a9_gate.get_a9_policy(state_dir=sdir)
        ws = a9_gate.evaluate_workspace_learning_closure(
            repo_root=root,
            state_dir=sdir,
            active_policy_version=a9_pol["active_policy_version"],
        )
        if not ws.get("ok"):
            ecode = str(ws.get("error_code") or "MISSING_A9_COMMITTED_DECISION")
            reason = (
                f"[A9:{ecode}] 检测到未结案的精学债务或派生投影异常（不采信孤立 .handoff-verified.json 或对话文本）。"
                "请完成 `freeze-pack` → 异家族隔离 `review-pack` → `close-learning-a9`（或运行 `outreach_state.py reconcile --apply` 修复派生）后再结束。"
            )
            print(json.dumps({"decision": decision_key, "reason": reason}, ensure_ascii=False))
            return 0
        # All DB bundles & triage entries are CLOSURE_COMPLETE (or zero learning debt exists).
        print("{}")
        return 0

    # Standalone repo fallback (no scripts/alignment/a9_evidence_gate.py):
    if not ((root / "视频学习").is_dir() or (root / ".agents" / ".video-triage-ledger.json").is_file()):
        print("{}")
        return 0

    # Fail-closed on corrupt derived JSON files
    for derived_p in (root / ".agents" / ".video-triage-ledger.json", _handoff_receipt_path(root)):
        if derived_p.is_file():
            try:
                json.loads(derived_p.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                reason = f"[CORRUPT_DERIVED_PROJECTION] 派生文件 `{derived_p.name}` 损坏，禁止放行。"
                print(json.dumps({"decision": decision_key, "reason": reason}, ensure_ascii=False))
                return 0

    rc, git_out, _ = _run_cmd(
        ["git", "-c", "core.quotepath=false", "-C", str(root), "status", "--porcelain", "-uall"],
        timeout=4,
    )
    if rc != 0 or not git_out:
        print("{}")
        return 0

    dirty_learning = _collect_dirty_learning_files(root, git_out)
    if not dirty_learning:
        print("{}")
        return 0

    if _session_touched_learning_artifacts(payload) is False:
        print("{}")
        return 0

    dirty_l2_docs = [
        p for p in dirty_learning
        if p.lower().endswith(".md") and Path(p).name.lower() != "readme.md" and "排期表" not in p
    ]
    if _receipt_matches_dirty_learning(root, dirty_learning, dirty_l2_count=len(dirty_l2_docs)):
        print("{}")
        return 0

    extra_deep = (
        "（本轮含 >=2 篇 L2 入库，必须加 `--require-deep` 并完成阶段二实证闭环）"
        if len(dirty_l2_docs) >= 2
        else ""
    )
    reason = (
        f"检测到知识入库改动（{', '.join(dirty_learning[:3])}），但本轮尚未跑通 `knowledge-guard check-handoff` 收口门禁{extra_deep}（已废除对话文本放行）。"
        "请先完成四栏交账与阶段二实证并跑通 `knowledge-guard check-handoff --require-deep` 后再结束。"
    )
    print(json.dumps({"decision": decision_key, "reason": reason}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knowledge-guard",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Lightweight, layout-agnostic deterministic guardrails for Video & Text Knowledge Engineering.\n"
            "Run via global `knowledge-guard` / `kguard` or `uv run <script>` on Python >= 3.12 (zero repo directory assumptions).\n"
            "Exit codes: 0=pass, 1=guardrail check failed, 2=usage/input error."
        ),
        epilog=(
            "Examples:\n"
            "  knowledge-guard guide --json\n"
            "  knowledge-guard doctor\n"
            "  knowledge-guard verify-gates --gates gates.json --input draft.md --emit-rubric rubric.md\n"
            "  knowledge-guard check-skill --path path/to/my-skill\n"
            "  knowledge-guard check-anchors --path path/to/notes"
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_guide = sub.add_parser("guide", help="Print structured Agent usage & exit-code contract")
    p_guide.add_argument("--json", action="store_true", help="Emit JSON output")
    p_guide.set_defaults(func=cmd_guide)

    p_doc = sub.add_parser("doctor", help="Check uv, Python >=3.12, and video2agent readiness")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output")
    p_doc.set_defaults(func=cmd_doctor)

    p_set = sub.add_parser(
        "setup-repo",
        help="Idempotently wire AGENTS.md, CLAUDE.md, .gitignore allowlist, and .claude->.agents sync without blank folders",
    )
    p_set.add_argument("--root", default=".", help="Target repository root directory (default: .)")
    p_set.add_argument("--with-commands", action="store_true", help="Copy bundled thin slash commands into .claude/commands/")
    p_set.add_argument("--with-hooks", action="store_true", help="Install portable knowledge-handoff Stop hook into .agents/hooks.json")
    p_set.add_argument("--commands-src", help="Optional custom source folder for command .md files")
    p_set.add_argument("--upgrade", action="store_true", help="Refresh existing wired rules block and bundled .claude/commands/*.md in place")
    p_set.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    p_set.add_argument("--skip-doctor", action="store_true", help="Skip host doctor check during setup")
    p_set.add_argument("--json", action="store_true", help="Emit JSON output")
    p_set.set_defaults(func=cmd_setup_repo)

    p_tr = sub.add_parser(
        "triage-ledger",
        help="Record, filter, list, or prune ingested/reviewed_no_delta/deferred/skipped/rejected_rule/retired sources in .agents/.video-triage-ledger.json",
    )
    p_tr.add_argument("--root", default=".", help="Repository root (default: .)")
    p_tr.add_argument("--action", required=True, choices=["record", "filter", "list", "prune"], help="Ledger action")
    p_tr.add_argument("--source-id", help="Video ID, Bilibili BV, or URL (required for record)")
    p_tr.add_argument("--status", choices=list(_VALID_LEDGER_STATUSES), help="Entry status")
    p_tr.add_argument("--title", default="", help="Optional video/source title")
    p_tr.add_argument("--topic", default="", help="Optional topic tag for cross-creator grouping/lookup (e.g. quoting, fraud, moq)")
    p_tr.add_argument("--reason", default="", help="Short reason for skip, defer, fast-scan no-delta, rejection, or retirement")
    p_tr.add_argument("--query", default="", help="Substring filter for list action (matches id/title/reason/topic)")
    p_tr.add_argument("--include-deferred", action="store_true", help="In filter action, return deferred IDs inside unseen so they can be reconsidered")
    p_tr.add_argument("--ids", nargs="*", help="Candidate IDs or URLs to filter against the ledger")
    p_tr.add_argument("--older-than-days", type=int, default=365, help="Prune 'skipped' records older than N days")
    p_tr.add_argument("--limit", type=int, default=20, help="Max entries to show in list (default: 20)")
    p_tr.add_argument("--today", help="Override YYYY-MM-DD date for deterministic pruning/recording")
    p_tr.add_argument("--bundle-id", default="", help="Optional A9 bundle_id to associate with this triage entry")
    p_tr.add_argument("--state-dir", default="", help="Optional override for A9 state directory")
    p_tr.add_argument("--dry-run", action="store_true", help="Preview changes without modifying ledger")
    p_tr.add_argument("--json", action="store_true", help="Emit JSON output")
    p_tr.set_defaults(func=cmd_triage_ledger)

    p_dsh = sub.add_parser(
        "inspect-dsh-memory",
        help="Read filtered insights from .dsh-project-memory/insights.json only (never reads shards/) for cross-Agent sync",
    )
    p_dsh.add_argument("--root", default=".", help="Repository root containing .dsh-project-memory/ (default: .)")
    p_dsh.add_argument("--min-hits", type=int, default=2, help="Minimum hitCount threshold (default: 2)")
    p_dsh.add_argument("--min-confidence", type=float, default=0.6, help="Minimum confidence threshold (default: 0.6)")
    p_dsh.add_argument("--include-drafts", action="store_true", help="Include draft insights")
    p_dsh.add_argument("--limit", type=int, default=8, help="Max items to return (default: 8)")
    p_dsh.add_argument("--max-chars", type=int, default=220, help="Truncate each digest to N chars (default: 220)")
    p_dsh.add_argument("--full", action="store_true", help="Do not truncate insight digests")
    p_dsh.add_argument("--json", action="store_true", help="Emit JSON output")
    p_dsh.set_defaults(func=cmd_inspect_dsh_memory)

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

    p_sk = sub.add_parser("check-skill", help="Audit SKILL.md compliance (naming, links, size/wall-of-text bloat, orphan references, hygiene, .gitignore tracking, live wiring)")
    p_sk.add_argument("--path", required=True, help="Skill directory (or folder of skills)")
    p_sk.add_argument("--repo-root", help="Optional repo root to check .gitignore allowlist coverage and live wiring for project skills")
    p_sk.add_argument("--strict-tracking", action="store_true", help="Treat untracked project skills in .agents/skills/ as ERROR instead of WARN")
    p_sk.add_argument("--strict-quality", action="store_true", help="Enforce strict byte/line bloat, orphan reference, and negative-boundary checks")
    p_sk.add_argument("--strict-wiring", action="store_true", help="Treat project skills with 0 references across repo entry/runtime routes as ERROR")
    p_sk.add_argument("--json", action="store_true", help="Emit JSON output")
    p_sk.set_defaults(func=cmd_check_skill)

    p_an = sub.add_parser("check-anchors", help="Scan Markdown files for redirect URLs, bad/stale anchors, privacy leaks, or missing study docs")
    p_an.add_argument("--path", required=True, help="Markdown file or directory to inspect")
    p_an.add_argument("--check-index", help="Optional opt-in index.md path for bidirectional KE-* coverage")
    p_an.add_argument("--ledger", help="Optional .agents/.video-triage-ledger.json path to verify 1:1 L2 study-doc coverage")
    p_an.add_argument("--strict-coverage", action="store_true", help="Treat missing L2 study docs for ingested ledger entries as ERROR")
    p_an.add_argument(
        "--require-bracket-anchors",
        action="store_true",
        help="Warn with ZERO_VIDEO_ANCHORS_IN_STUDY_DOC whenever a study doc lacks `[ID @ HH:MM:SS]` bracket anchors",
    )
    p_an.add_argument("--stale-days", type=int, default=180, help="Warn on [TEXT ...] anchors older than N days (0 disables, default: 180)")
    p_an.add_argument("--today", help="Override YYYY-MM-DD reference date for --stale-days")
    p_an.add_argument("--list-stale", action="store_true", help="List file:line locations for all stale markers found")
    p_an.add_argument("--json", action="store_true", help="Emit JSON output")
    p_an.set_defaults(func=cmd_check_anchors)

    p_cc = sub.add_parser(
        "check-cards",
        help="Validate Stage-Gated atomic playbook cards (frontmatter, <=500 chars, supersedes, and INDEX.md dormant isolation)",
    )
    p_cc.add_argument("--path", default="playbooks/cards", help="Atomic cards root directory (default: playbooks/cards)")
    p_cc.add_argument("--index", help="Optional path to playbooks/INDEX.md (auto-detects sibling INDEX.md if present)")
    p_cc.add_argument("--active-stage", default="", help="Active business_stage to verify INDEX.md dormant isolation (e.g. stage_0_1)")
    p_cc.add_argument("--max-body-chars", type=int, default=_CARD_MAX_BODY_CHARS, help="Max non-space chars per card body (default: 500)")
    p_cc.add_argument("--max-index-bytes", type=int, default=_CARD_INDEX_MAX_BYTES, help="Max UTF-8 bytes for INDEX.md (default: 2560)")
    p_cc.add_argument("--allow-empty-evidence", action="store_true", help="Allow empty evidence_sources list")
    p_cc.add_argument("--strict", action="store_true", help="Treat overlap and missing-supersedes-target warnings as ERROR")
    p_cc.add_argument("--json", action="store_true", help="Emit JSON output")
    p_cc.set_defaults(func=cmd_check_cards)

    p_ho = sub.add_parser("check-handoff", help="Verify post-learning closure includes live status grounding, execution-stack audit, and 4 buckets")
    p_ho.add_argument("--report", help="Path to Markdown review/closure report")
    p_ho.add_argument("--text", help="Inline Markdown handoff text to check")
    p_ho.add_argument("--stdin", action="store_true", help="Read handoff Markdown text from stdin")
    p_ho.add_argument("--section", help="Substring of Markdown heading to isolate the target closure section")
    p_ho.add_argument("--repo-root", help="Optional repository root to verify relative Markdown links")
    p_ho.add_argument("--strict", action="store_true", help="Treat broken local links as ERROR instead of WARN")
    p_ho.add_argument(
        "--require-deep",
        action="store_true",
        help="Enforce dual-track coverage, genuine non-housekeeping deliverable link, and multi-domain Swarm (blocks batch `单域说明` & stage/freeze excuses)",
    )
    p_ho.add_argument(
        "--swarm-dir",
        help="Optional Swarm campaign output directory to verify `swarm-summary.json` / `00-redteam-audit.md` and deliverables on disk",
    )
    p_ho.add_argument(
        "--require-swarm",
        action="store_true",
        help="Require verified `--swarm-dir` or concrete external Swarm + Red-Team execution with zero `单域说明` bypass",
    )
    p_ho.add_argument(
        "--min-l2-for-swarm",
        type=int,
        default=3,
        help="Minimum linked L2 study docs in a handoff that triggers mandatory Swarm under --require-deep (default: 3)",
    )
    p_ho.add_argument("--emit-template", choices=["zh", "en"], help="Print a compliant 4-bucket handoff template and exit")
    p_ho.add_argument("--bundle-id", default="", help="Optional A9 bundle_id for authoritative closure verification")
    p_ho.add_argument("--state-dir", default="", help="Optional override for A9 state directory")
    p_ho.add_argument("--pilot-mode", default="", help="Optional override for A9 pilot mode (shadow|enforce|off)")
    p_ho.add_argument("--policy-version", default="", help="Optional override for active A9 policy_version")
    p_ho.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ho.set_defaults(func=cmd_check_handoff)

    p_hs = sub.add_parser("hook-stop", help="Dual-host Stop hook entrypoint reading JSON on stdin")
    p_hs.add_argument("--dry-run-payload", help="Optional JSON file path to simulate stdin payload")
    p_hs.add_argument("--state-dir", default="", help="Optional override for A9 state directory")
    p_hs.set_defaults(func=cmd_hook_stop)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
