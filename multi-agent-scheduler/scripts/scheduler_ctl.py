# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "tzdata>=2024.1",
# ]
# ///
"""Portable repo-hosted task scheduler & multi-agent headless failover CLI."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Iterator
import uuid
import zipfile
from zoneinfo import ZoneInfo

STATE_DIRNAME = ".agent-scheduler"
DEFAULT_RUNNER_ORDER = ["agy", "dsh", "codex", "claude"]
VALID_RUNNERS = tuple(DEFAULT_RUNNER_ORDER)
SKILL_ROOT = Path(__file__).resolve().parent.parent

QUOTA_ERROR_RE = re.compile(
    r"(?:quota|rate[ _-]?limit|429|resource_exhausted|insufficient[ _-]?credits?|"
    r"out of credits?|capacity|overloaded|usage limit|limit exceeded)",
    re.IGNORECASE,
)
NEEDS_INPUT_RE = re.compile(r"NEEDS_HUMAN_INPUT\s*:\s*(.+)", re.IGNORECASE)


def configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def ensure_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def to_utc_iso(value: dt.datetime) -> str:
    return ensure_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(raw: str) -> dt.datetime:
    txt = raw.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(txt)
    return ensure_utc(parsed)


def format_operator_time(value: dt.datetime, operator_tz: str = "Asia/Shanghai") -> str:
    tz = ZoneInfo(operator_tz)
    local_dt = ensure_utc(value).astimezone(tz)
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} ({operator_tz})"


def state_dir_for(repo_root: str | Path | None = None, state_dir: str | Path | None = None) -> Path:
    if state_dir:
        return Path(state_dir).resolve()
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    return root / STATE_DIRNAME


def _parse_cron_field(token: str, min_val: int, max_val: int, *, map_seven: bool = False) -> tuple[bool, set[int]]:
    txt = token.strip()
    if txt == "*":
        vals = set(range(min_val, max_val + 1))
        if map_seven and 7 in vals:
            vals.discard(7)
            vals.add(0)
        return True, vals

    allowed: set[int] = set()
    for part in txt.split(","):
        p = part.strip()
        if not p:
            raise ValueError(f"Empty cron segment in '{token}'")
        step = 1
        if "/" in p:
            base, step_raw = p.split("/", 1)
            step = int(step_raw)
            if step <= 0:
                raise ValueError(f"Cron step must be positive in '{token}'")
        else:
            base = p

        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_raw, hi_raw = base.split("-", 1)
            lo, hi = int(lo_raw), int(hi_raw)
        else:
            val = int(base)
            lo, hi = val, val

        if lo > hi or lo < min_val or hi > max_val:
            raise ValueError(f"Cron value out of bounds [{min_val}..{max_val}] in '{token}'")
        for num in range(lo, hi + 1, step):
            allowed.add(0 if (map_seven and num == 7) else num)
    return False, allowed


def parse_cron_expr(expr: str) -> tuple[str, tuple[tuple[bool, set[int]], ...]]:
    tokens = (expr or "").strip().split()
    tz_name = "UTC"
    if tokens and tokens[0].startswith("CRON_TZ="):
        tz_name = tokens[0].split("=", 1)[1].strip() or "UTC"
        tokens = tokens[1:]
    if len(tokens) != 5:
        raise ValueError(f"Cron expression must have 5 fields (+ optional CRON_TZ): '{expr}'")
    ZoneInfo(tz_name)
    specs = (
        _parse_cron_field(tokens[0], 0, 59),
        _parse_cron_field(tokens[1], 0, 23),
        _parse_cron_field(tokens[2], 1, 31),
        _parse_cron_field(tokens[3], 1, 12),
        _parse_cron_field(tokens[4], 0, 7, map_seven=True),
    )
    return tz_name, specs


def cron_matches_utc(expr: str, dt_utc: dt.datetime) -> bool:
    tz_name, (m_spec, h_spec, dom_spec, mon_spec, dow_spec) = parse_cron_expr(expr)
    local_dt = ensure_utc(dt_utc).astimezone(ZoneInfo(tz_name))
    if local_dt.minute not in m_spec[1]:
        return False
    if local_dt.hour not in h_spec[1]:
        return False
    if local_dt.month not in mon_spec[1]:
        return False

    cron_dow = (local_dt.weekday() + 1) % 7
    dom_match = local_dt.day in dom_spec[1]
    dow_match = cron_dow in dow_spec[1]
    if (not dom_spec[0]) and (not dow_spec[0]):
        return dom_match or dow_match
    return dom_match and dow_match


def latest_due_slot(expr: str, now_utc: dt.datetime, lookback_minutes: int = 15) -> str | None:
    ref = ensure_utc(now_utc).replace(second=0, microsecond=0)
    for delta in range(max(0, lookback_minutes) + 1):
        cand = ref - dt.timedelta(minutes=delta)
        if cron_matches_utc(expr, cand):
            return cand.strftime("%Y-%m-%dT%H:%MZ")
    return None


@contextmanager
def file_lock(lock_path: Path, timeout_seconds: float = 10.0) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"pid={os.getpid()}\n".encode("ascii", errors="ignore"))
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock {lock_path}")
            time.sleep(0.05)
    try:
        yield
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


@contextmanager
def _open_db(state_dir: Path) -> Iterator[sqlite3.Connection]:
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "state.db"
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS slot_leases (
                task_id TEXT NOT NULL,
                slot_key TEXT NOT NULL,
                run_id TEXT NOT NULL,
                status TEXT NOT NULL,
                runner TEXT NOT NULL DEFAULT '',
                trigger_source TEXT NOT NULL DEFAULT '',
                native_session_id TEXT NOT NULL DEFAULT '',
                resume_hint TEXT NOT NULL DEFAULT '',
                zero_token INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL DEFAULT '',
                log_path TEXT NOT NULL DEFAULT '',
                started_at_utc TEXT NOT NULL,
                finished_at_utc TEXT NOT NULL DEFAULT '',
                expires_at_utc TEXT NOT NULL,
                operator_time TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (task_id, slot_key)
            );
            CREATE TABLE IF NOT EXISTS runner_health (
                runner TEXT PRIMARY KEY,
                cooldown_until_utc TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT 'ok',
                last_error TEXT NOT NULL DEFAULT '',
                updated_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS review_items (
                item_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                slot_key TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'human_input',
                title TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at_utc TEXT NOT NULL,
                operator_time TEXT NOT NULL DEFAULT '',
                resolved_at_utc TEXT NOT NULL DEFAULT ''
            );
            """
        )
        yield conn
    finally:
        conn.close()


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def init_workspace(
    *,
    repo_root: str | Path | None = None,
    state_dir: str | Path | None = None,
    operator_tz: str = "Asia/Shanghai",
    runner_order: list[str] | None = None,
) -> dict[str, Any]:
    ZoneInfo(operator_tz)
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    sdir = state_dir_for(root, state_dir)
    for sub in ("prompts", "inbox", "logs", "logs/runs", "bin"):
        (sdir / sub).mkdir(parents=True, exist_ok=True)

    order = [r for r in (runner_order or DEFAULT_RUNNER_ORDER) if r in VALID_RUNNERS]
    if not order:
        order = list(DEFAULT_RUNNER_ORDER)

    reg_path = sdir / "registry.json"
    if not reg_path.is_file():
        _write_json_atomic(
            reg_path,
            {
                "schema_version": 1,
                "operator_timezone": operator_tz,
                "default_runner_order": order,
                "automations": [],
                "retired_automations": [],
            },
        )

    cfg_path = sdir / "config.json"
    if not cfg_path.is_file():
        _write_json_atomic(
            cfg_path,
            {
                "paused_all": False,
                "disabled_tasks": [],
                "runner_order": order,
                "cooldown_minutes": 30,
                "scheduler_installed": False,
                "platform": sys.platform,
            },
        )

    render_review_inbox(sdir, operator_tz=operator_tz)
    with _open_db(sdir):
        pass

    return {
        "ok": True,
        "repo_root": str(root),
        "state_dir": str(sdir),
        "operator_timezone": operator_tz,
        "runner_order": order,
    }


def _load_registry_and_config(sdir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    if not (sdir / "registry.json").is_file():
        init_workspace(state_dir=sdir)
    reg = _read_json(sdir / "registry.json", {"schema_version": 1, "operator_timezone": "Asia/Shanghai", "automations": [], "retired_automations": []})
    cfg = _read_json(sdir / "config.json", {"paused_all": False, "disabled_tasks": [], "runner_order": list(DEFAULT_RUNNER_ORDER), "cooldown_minutes": 30})
    return reg, cfg


def add_task(
    *,
    task_id: str,
    name: str,
    cron: str,
    prompt_text: str = "",
    prompt_source: str = "",
    precheck_cmd: str = "",
    timeout_seconds: int = 300,
    repo_root: str | Path | None = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    parse_cron_expr(cron)
    tid = re.sub(r"[^a-zA-Z0-9_-]+", "-", task_id.strip()).strip("-").lower()
    if not tid:
        raise ValueError("task_id must not be empty")
    if prompt_source:
        content = Path(prompt_source).read_text(encoding="utf-8-sig")
    elif prompt_text:
        content = prompt_text
    else:
        raise ValueError("Either prompt_text or prompt_source is required")

    sdir = state_dir_for(repo_root, state_dir)
    reg, _ = _load_registry_and_config(sdir)
    automations = [a for a in reg.get("automations", []) if a.get("id") != tid]
    prompt_rel = f"prompts/{tid}.md"
    (sdir / prompt_rel).write_text(content.rstrip() + "\n", encoding="utf-8")

    entry = {
        "id": tid,
        "display_name": name.strip() or tid,
        "cron": cron.strip(),
        "prompt_file": prompt_rel,
        "precheck_cmd": precheck_cmd.strip(),
        "timeout_seconds": int(timeout_seconds),
    }
    automations.append(entry)
    reg["automations"] = automations
    _write_json_atomic(sdir / "registry.json", reg)
    return {"ok": True, "task": entry, "state_dir": str(sdir)}


def set_task_enabled(task_id: str, enabled: bool, *, state_dir: Path) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    ids = {a.get("id") for a in reg.get("automations", [])}
    if task_id not in ids:
        return {"ok": False, "error": f"Unknown active task: {task_id}"}
    disabled = set(cfg.get("disabled_tasks") or [])
    if enabled:
        disabled.discard(task_id)
    else:
        disabled.add(task_id)
    cfg["disabled_tasks"] = sorted(disabled)
    _write_json_atomic(state_dir / "config.json", cfg)
    return {"ok": True, "task_id": task_id, "enabled": enabled}


def retire_task(
    task_id: str,
    *,
    reason: str = "",
    purge_files: bool = False,
    dry_run: bool = False,
    state_dir: Path,
) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    op_tz = reg.get("operator_timezone", "Asia/Shanghai")
    automations = list(reg.get("automations") or [])
    retired = list(reg.get("retired_automations") or [])
    idx = next((i for i, a in enumerate(automations) if a.get("id") == task_id), -1)
    if idx < 0:
        if any(r.get("id") == task_id for r in retired):
            return {"ok": True, "already_retired": True, "task_id": task_id, "history_retained": True}
        return {"ok": False, "task_id": task_id, "error": f"Unknown task: {task_id}"}

    entry = dict(automations[idx])
    prompts_root = (state_dir / "prompts").resolve()
    prompt_rel = str(entry.get("prompt_file") or "")
    cand_prompt = (state_dir / prompt_rel).resolve() if prompt_rel else None
    deletable_prompt = cand_prompt if (purge_files and cand_prompt and cand_prompt.is_file() and prompts_root in cand_prompt.parents) else None

    now_u = utc_now()
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "task_id": task_id,
            "would_delete_files": [str(deletable_prompt)] if deletable_prompt else [],
            "history_retained": True,
        }

    automations.pop(idx)
    entry["retired_at_utc"] = to_utc_iso(now_u)
    entry["retired_at_operator_time"] = format_operator_time(now_u, op_tz)
    if reason:
        entry["retire_reason"] = reason
    deleted: list[str] = []
    if deletable_prompt is not None:
        deletable_prompt.unlink()
        deleted.append(str(deletable_prompt))
        entry["files_purged"] = True
        entry.pop("prompt_file", None)

    retired.append(entry)
    reg["automations"] = automations
    reg["retired_automations"] = retired
    _write_json_atomic(state_dir / "registry.json", reg)

    disabled = [x for x in (cfg.get("disabled_tasks") or []) if x != task_id]
    if disabled != (cfg.get("disabled_tasks") or []):
        cfg["disabled_tasks"] = disabled
        _write_json_atomic(state_dir / "config.json", cfg)

    return {
        "ok": True,
        "task_id": task_id,
        "retired_at_utc": entry["retired_at_utc"],
        "retired_at_operator_time": entry["retired_at_operator_time"],
        "deleted_files": deleted,
        "history_retained": True,
    }


def acquire_slot_lease(
    state_dir: Path,
    *,
    task_id: str,
    slot_key: str,
    trigger_source: str,
    operator_tz: str,
    ttl_seconds: int = 1800,
    now_utc: dt.datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    ref = ensure_utc(now_utc or utc_now())
    now_iso = to_utc_iso(ref)
    exp_iso = to_utc_iso(ref + dt.timedelta(seconds=max(60, ttl_seconds)))
    run_id = f"{task_id}-{ref.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    op_str = format_operator_time(ref, operator_tz)

    with _open_db(state_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT run_id, status, expires_at_utc FROM slot_leases WHERE task_id = ? AND slot_key = ?",
                (task_id, slot_key),
            ).fetchone()
            if row and not force:
                st = str(row["status"])
                if st in ("succeeded", "skipped_precheck", "needs_human_input") or (
                    st == "running" and str(row["expires_at_utc"]) > now_iso
                ):
                    conn.execute("ROLLBACK")
                    return {"acquired": False, "reason": "already_claimed", "existing_run_id": row["run_id"], "status": st}

            conn.execute(
                """
                INSERT OR REPLACE INTO slot_leases (
                    task_id, slot_key, run_id, status, trigger_source,
                    started_at_utc, expires_at_utc, operator_time
                ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (task_id, slot_key, run_id, trigger_source, now_iso, exp_iso, op_str),
            )
            conn.execute("COMMIT")
            return {"acquired": True, "run_id": run_id, "operator_time": op_str}
        except Exception:
            conn.execute("ROLLBACK")
            raise


def finish_slot_lease(
    state_dir: Path,
    *,
    run_id: str,
    status: str,
    runner: str = "",
    native_session_id: str = "",
    resume_hint: str = "",
    zero_token: bool = False,
    summary: str = "",
    log_path: str = "",
    now_utc: dt.datetime | None = None,
) -> None:
    fin = to_utc_iso(ensure_utc(now_utc or utc_now()))
    with _open_db(state_dir) as conn:
        conn.execute(
            """
            UPDATE slot_leases
            SET status = ?, runner = ?, native_session_id = ?, resume_hint = ?,
                zero_token = ?, summary = ?, log_path = ?, finished_at_utc = ?
            WHERE run_id = ?
            """,
            (status, runner, native_session_id, resume_hint, 1 if zero_token else 0, summary[:800], log_path, fin, run_id),
        )


def get_runner_health(
    state_dir: Path,
    *,
    runners: list[str] | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    ref_iso = to_utc_iso(ensure_utc(now_utc or utc_now()))
    out = {
        r: {"runner": r, "in_cooldown": False, "cooldown_until_utc": "", "last_status": "ok", "last_error": ""}
        for r in (runners or DEFAULT_RUNNER_ORDER)
    }
    if not (state_dir / "state.db").is_file():
        return out
    with _open_db(state_dir) as conn:
        for row in conn.execute("SELECT * FROM runner_health").fetchall():
            r = str(row["runner"])
            cd = str(row["cooldown_until_utc"] or "")
            out[r] = {
                "runner": r,
                "in_cooldown": bool(cd and cd > ref_iso),
                "cooldown_until_utc": cd,
                "last_status": str(row["last_status"] or "ok"),
                "last_error": str(row["last_error"] or ""),
            }
    return out


def record_runner_result(
    state_dir: Path,
    *,
    runner: str,
    ok: bool,
    error: str = "",
    quota_hit: bool = False,
    cooldown_minutes: int = 30,
    now_utc: dt.datetime | None = None,
) -> None:
    ref = ensure_utc(now_utc or utc_now())
    cd_iso = to_utc_iso(ref + dt.timedelta(minutes=max(1, cooldown_minutes))) if quota_hit else ""
    status = "ok" if ok else ("cooldown" if quota_hit else "error")
    with _open_db(state_dir) as conn:
        conn.execute(
            """
            INSERT INTO runner_health (runner, cooldown_until_utc, last_status, last_error, updated_at_utc)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(runner) DO UPDATE SET
                cooldown_until_utc = CASE WHEN excluded.cooldown_until_utc != '' THEN excluded.cooldown_until_utc ELSE '' END,
                last_status = excluded.last_status,
                last_error = excluded.last_error,
                updated_at_utc = excluded.updated_at_utc
            """,
            (runner, cd_iso, status, error[:400], to_utc_iso(ref)),
        )


def render_review_inbox(state_dir: Path, *, operator_tz: str = "Asia/Shanghai") -> Path:
    inbox_path = state_dir / "inbox" / "REVIEW_INBOX.md"
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    open_rows: list[dict[str, Any]] = []
    if (state_dir / "state.db").is_file():
        with _open_db(state_dir) as conn:
            open_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM review_items WHERE status = 'open' ORDER BY created_at_utc DESC"
                ).fetchall()
            ]
    lines = [
        "# Scheduled Task Review Inbox",
        "",
        f"- Updated: {format_operator_time(utc_now(), operator_tz)}",
        f"- Open items: {len(open_rows)}",
        "",
    ]
    if not open_rows:
        lines.append("No pending human review items.")
    else:
        for row in open_rows:
            lines.append(f"## [{row['item_id']}] {row['title']}")
            lines.append(f"- Task: `{row['task_id']}` | Slot: `{row['slot_key']}` | Created: {row['operator_time']}")
            if row.get("details"):
                lines.append(f"- Context: {row['details']}")
            lines.append("")
    inbox_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return inbox_path


def record_review_item(
    state_dir: Path,
    *,
    task_id: str,
    slot_key: str,
    title: str,
    details: str,
    operator_tz: str,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    ref = ensure_utc(now_utc or utc_now())
    item_id = f"rev-{ref.strftime('%Y%m%d%H%M')}-{uuid.uuid4().hex[:5]}"
    op_str = format_operator_time(ref, operator_tz)
    with _open_db(state_dir) as conn:
        conn.execute(
            """
            INSERT INTO review_items (item_id, task_id, slot_key, kind, title, details, status, created_at_utc, operator_time)
            VALUES (?, ?, ?, 'human_input', ?, ?, 'open', ?, ?)
            """,
            (item_id, task_id, slot_key, title[:200], details[:1000], to_utc_iso(ref), op_str),
        )
    inbox_path = render_review_inbox(state_dir, operator_tz=operator_tz)
    return {"item_id": item_id, "inbox_path": str(inbox_path)}


def resolve_review_item(state_dir: Path, item_id: str, *, operator_tz: str = "Asia/Shanghai") -> dict[str, Any]:
    with _open_db(state_dir) as conn:
        cur = conn.execute(
            "UPDATE review_items SET status = 'resolved', resolved_at_utc = ? WHERE item_id = ? AND status = 'open'",
            (to_utc_iso(utc_now()), item_id),
        )
        changed = cur.rowcount
    inbox_path = render_review_inbox(state_dir, operator_tz=operator_tz)
    return {"ok": changed > 0, "item_id": item_id, "resolved": changed > 0, "inbox_path": str(inbox_path)}


def resolve_runner_binary(runner: str) -> str:
    candidates = [runner]
    if sys.platform == "win32":
        candidates = [f"{runner}.exe", f"{runner}.cmd", runner]
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return ""


def build_runner_invocation(
    runner: str,
    binary: str,
    prompt: str,
    repo_root: Path,
    timeout_seconds: int = 300,
) -> tuple[list[str], str, str]:
    sid = str(uuid.uuid4())
    if runner == "agy":
        cmd = [binary, "--input-format", "stream-json", "--output-format", "stream-json", "--mode", "auto", "--print-timeout", f"{timeout_seconds}s"]
        stdin_text = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        return cmd, stdin_text, ""
    if runner == "dsh":
        cmd = [binary, "--profile", "headless", "--json", "--permission-mode", "workspace-write", "--approval-policy", "never", "-"]
        return cmd, prompt, "dsh --profile interactive"
    if runner == "codex":
        cmd = [binary, "exec", "--json", "-s", "workspace-write", "--approve-for-me", "-C", str(repo_root), "-"]
        return cmd, prompt, "codex resume --last"
    if runner == "claude":
        cmd = [binary, "-p", "--output-format", "json", "--session-id", sid, "--allowedTools", "Read,Write,Edit,Glob,Grep"]
        return cmd, prompt, f"claude --resume {sid}"
    raise ValueError(f"Unsupported runner: {runner}")


def _default_subprocess_runner(cmd: list[str], stdin_text: str, cwd: Path, timeout_s: int) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        cmd,
        input=stdin_text,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(30, timeout_s),
        **kwargs,
    )


def _run_precheck(cmd_str: str, cwd: Path) -> tuple[bool, str]:
    if not cmd_str:
        return True, ""
    proc = subprocess.run(cmd_str, shell=True, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if proc.returncode == 10:
        return False, (proc.stdout or proc.stderr or "precheck returned exit 10 (skip)").strip()
    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and out.startswith("{"):
        try:
            obj = json.loads(out)
            if obj.get("skip") is True or obj.get("should_run") is False:
                return False, str(obj.get("reason") or "precheck skip=true")
        except json.JSONDecodeError:
            pass
    return True, ""


def execute_task(
    *,
    task_id: str,
    repo_root: Path,
    state_dir: Path,
    trigger_source: str = "manual",
    slot_key: str = "",
    force: bool = False,
    dry_run: bool = False,
    runner_override: str = "",
    now_utc: dt.datetime | None = None,
    runner_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    op_tz = reg.get("operator_timezone", "Asia/Shanghai")
    entry = next((a for a in reg.get("automations", []) if a.get("id") == task_id), None)
    if not entry:
        return {"ok": False, "task_id": task_id, "error": f"Unknown task: {task_id}"}

    ref = ensure_utc(now_utc or utc_now())
    skey = slot_key or ref.strftime("%Y-%m-%dT%H:%MZ")
    if dry_run:
        return {"ok": True, "dry_run": True, "task_id": task_id, "slot_key": skey}

    lease = acquire_slot_lease(state_dir, task_id=task_id, slot_key=skey, trigger_source=trigger_source, operator_tz=op_tz, now_utc=ref, force=force)
    if not lease.get("acquired"):
        return {"ok": True, "task_id": task_id, "status": "already_claimed", "slot_key": skey, "existing_run_id": lease.get("existing_run_id")}

    run_id = lease["run_id"]
    should_run, skip_reason = _run_precheck(str(entry.get("precheck_cmd") or ""), repo_root)
    if not should_run:
        finish_slot_lease(state_dir, run_id=run_id, status="skipped_precheck", zero_token=True, summary=skip_reason, now_utc=ref)
        return {"ok": True, "task_id": task_id, "run_id": run_id, "status": "skipped_precheck", "zero_token": True, "summary": skip_reason}
    prompt_body = (state_dir / entry["prompt_file"]).read_text(encoding="utf-8-sig")
    prompt = (
        f"[TIME CONTEXT] UTC={to_utc_iso(ref)} | Operator={format_operator_time(ref, op_tz)} | Cron={entry['cron']}\n"
        "[HUMAN HANDOFF] If context, inputs, or layout approval are missing, emit `NEEDS_HUMAN_INPUT: <short title>` instead of waiting interactively.\n\n"
        f"{prompt_body}"
    )

    order = [runner_override] if runner_override else list(cfg.get("runner_order") or DEFAULT_RUNNER_ORDER)
    health = get_runner_health(state_dir, runners=order, now_utc=ref)
    exec_fn = runner_fn or _default_subprocess_runner
    cd_mins = int(cfg.get("cooldown_minutes") or 30)
    timeout_s = int(entry.get("timeout_seconds") or 300)

    attempts: list[dict[str, Any]] = []
    for rname in order:
        if rname not in VALID_RUNNERS:
            continue
        if not runner_override and health.get(rname, {}).get("in_cooldown"):
            attempts.append({"runner": rname, "skipped": "in_cooldown"})
            continue
        binary = rname if runner_fn else resolve_runner_binary(rname)
        if not binary:
            attempts.append({"runner": rname, "skipped": "binary_not_found"})
            continue

        cmd, stdin_text, hint = build_runner_invocation(rname, binary, prompt, repo_root, timeout_s)
        try:
            proc = exec_fn(cmd, stdin_text, repo_root, timeout_s)
        except Exception as exc:
            err = str(exc)
            q_hit = bool(QUOTA_ERROR_RE.search(err))
            record_runner_result(state_dir, runner=rname, ok=False, error=err, quota_hit=q_hit, cooldown_minutes=cd_mins, now_utc=ref)
            attempts.append({"runner": rname, "error": err, "quota_hit": q_hit})
            continue

        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if proc.returncode != 0:
            q_hit = bool(QUOTA_ERROR_RE.search(combined))
            record_runner_result(state_dir, runner=rname, ok=False, error=combined[:300], quota_hit=q_hit, cooldown_minutes=cd_mins, now_utc=ref)
            attempts.append({"runner": rname, "returncode": proc.returncode, "quota_hit": q_hit, "error": combined[:200]})
            continue

        record_runner_result(state_dir, runner=rname, ok=True, now_utc=ref)
        log_file = state_dir / "logs" / "runs" / f"{run_id}.json"
        _write_json_atomic(log_file, {"run_id": run_id, "task_id": task_id, "runner": rname, "slot_key": skey, "attempts": attempts, "stdout": proc.stdout, "stderr": proc.stderr})

        match = NEEDS_INPUT_RE.search(combined)
        if match:
            title = match.group(1).strip()
            rev = record_review_item(state_dir, task_id=task_id, slot_key=skey, title=title, details=combined[:600], operator_tz=op_tz, now_utc=ref)
            finish_slot_lease(state_dir, run_id=run_id, status="needs_human_input", runner=rname, resume_hint=hint, summary=title, log_path=str(log_file), now_utc=ref)
            return {"ok": True, "task_id": task_id, "run_id": run_id, "status": "needs_human_input", "runner": rname, "review_item": rev, "attempts": attempts}

        finish_slot_lease(state_dir, run_id=run_id, status="succeeded", runner=rname, resume_hint=hint, summary=(proc.stdout or "completed").strip()[:200], log_path=str(log_file), now_utc=ref)
        return {"ok": True, "task_id": task_id, "run_id": run_id, "status": "succeeded", "runner": rname, "attempts": attempts}

    finish_slot_lease(state_dir, run_id=run_id, status="failed", summary=f"All runners exhausted: {attempts}", now_utc=ref)
    return {"ok": False, "task_id": task_id, "run_id": run_id, "status": "failed", "attempts": attempts}


def run_tick(
    *,
    repo_root: Path,
    state_dir: Path,
    now_utc: dt.datetime | None = None,
    dry_run: bool = False,
    runner_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    ref = ensure_utc(now_utc or utc_now())
    if cfg.get("paused_all"):
        return {"ok": True, "paused_all": True, "utc": to_utc_iso(ref), "triggered": []}

    disabled = set(cfg.get("disabled_tasks") or [])
    triggered: list[dict[str, Any]] = []
    with file_lock(state_dir / "tick.lock"):
        for entry in reg.get("automations", []):
            tid = str(entry.get("id") or "")
            if not tid or tid in disabled:
                continue
            slot = latest_due_slot(str(entry["cron"]), ref, lookback_minutes=15)
            if not slot:
                continue
            res = execute_task(
                task_id=tid,
                repo_root=repo_root,
                state_dir=state_dir,
                trigger_source="tick",
                slot_key=slot,
                dry_run=dry_run,
                now_utc=ref,
                runner_fn=runner_fn,
            )
            triggered.append(res)
    return {"ok": True, "utc": to_utc_iso(ref), "operator_time": format_operator_time(ref, reg.get("operator_timezone", "Asia/Shanghai")), "triggered": triggered}


def _repo_slug(repo_root: Path) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo_root.name).strip("-").lower() or "repo"
    digest = hashlib.sha1(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:6]
    return f"{clean}-{digest}"


def _default_cmd_runner(cmd: list[str], *, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, input=stdin_text, capture_output=True, text=True, encoding="utf-8", errors="replace", **kwargs)


def _target_platform(platform: str) -> str:
    p = (platform or "auto").lower()
    if p != "auto":
        return p
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def install_scheduler(
    *,
    repo_root: Path,
    state_dir: Path,
    interval_minutes: int = 5,
    platform: str = "auto",
    dry_run: bool = False,
    home_dir: Path | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    plat = _target_platform(platform)
    slug = _repo_slug(repo_root)
    runner = cmd_runner or _default_cmd_runner
    launcher_py = Path(__file__).resolve()

    if plat == "windows":
        task_name = rf"\AgentScheduler\{slug}"
        pyw = state_dir / "bin" / "tick-hidden.pyw"
        if not dry_run:
            pyw.parent.mkdir(parents=True, exist_ok=True)
            pyw.write_text(
                "import pathlib, subprocess, sys\n"
                f"ctl = pathlib.Path({str(launcher_py)!r})\n"
                f"repo = pathlib.Path({str(repo_root.resolve())!r})\n"
                f"sdir = pathlib.Path({str(state_dir.resolve())!r})\n"
                "subprocess.run([sys.executable, str(ctl), 'tick', '--root', str(repo), '--state-dir', str(sdir)], "
                "creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), stdin=subprocess.DEVNULL)\n",
                encoding="utf-8",
            )
            exe = str(Path(sys.executable).with_name("pythonw.exe"))
            if not Path(exe).is_file():
                exe = sys.executable
            proc = runner(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(interval_minutes), "/TN", task_name, "/TR", f'"{exe}" "{pyw}"'])
            if proc.returncode != 0:
                return {"ok": False, "platform": plat, "identifier": task_name, "error": proc.stderr or proc.stdout}
    elif plat == "linux":
        marker = f"# AGENT_SCHEDULER_{slug}"
        task_name = marker
        if not dry_run:
            cur = runner(["crontab", "-l"])
            existing = [ln for ln in (cur.stdout or "").splitlines() if marker not in ln]
            uv_bin = shutil.which("uv") or sys.executable
            cmd_line = f'*/{interval_minutes} * * * * {shlex.quote(uv_bin)} run {shlex.quote(str(launcher_py))} tick --root {shlex.quote(str(repo_root.resolve()))} {marker}'
            proc = runner(["crontab", "-"], stdin_text="\n".join([*existing, cmd_line]) + "\n")
            if proc.returncode != 0:
                return {"ok": False, "platform": plat, "identifier": task_name, "error": proc.stderr or proc.stdout}
    else:
        label = f"io.agent-scheduler.{slug}"
        task_name = label
        home = home_dir or Path.home()
        plist_path = home / "Library" / "LaunchAgents" / f"{label}.plist"
        if not dry_run:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            uv_bin = shutil.which("uv") or sys.executable
            payload = {"Label": label, "ProgramArguments": [uv_bin, "run", str(launcher_py), "tick", "--root", str(repo_root.resolve())], "StartInterval": interval_minutes * 60, "RunAtLoad": True}
            plist_path.write_bytes(plistlib.dumps(payload))
            proc = runner(["launchctl", "load", str(plist_path)])
            if proc.returncode != 0:
                return {"ok": False, "platform": plat, "identifier": label, "error": proc.stderr or proc.stdout}

    if not dry_run:
        _, cfg = _load_registry_and_config(state_dir)
        cfg["scheduler_installed"] = True
        cfg["scheduler_platform"] = plat
        cfg["scheduler_id"] = task_name
        _write_json_atomic(state_dir / "config.json", cfg)
    return {"ok": True, "dry_run": dry_run, "platform": plat, "identifier": task_name, "interval_minutes": interval_minutes}


def uninstall_scheduler(
    *,
    repo_root: Path,
    state_dir: Path,
    platform: str = "auto",
    dry_run: bool = False,
    home_dir: Path | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    plat = _target_platform(platform)
    slug = _repo_slug(repo_root)
    runner = cmd_runner or _default_cmd_runner
    residual = False

    if plat == "windows":
        task_name = rf"\AgentScheduler\{slug}"
        if not dry_run:
            q = runner(["schtasks", "/Query", "/TN", task_name])
            if q.returncode == 0:
                runner(["schtasks", "/Delete", "/TN", task_name, "/F"])
            residual = runner(["schtasks", "/Query", "/TN", task_name]).returncode == 0
    elif plat == "linux":
        marker = f"# AGENT_SCHEDULER_{slug}"
        task_name = marker
        if not dry_run:
            cur = runner(["crontab", "-l"])
            kept = [ln for ln in (cur.stdout or "").splitlines() if marker not in ln]
            runner(["crontab", "-"], stdin_text=("\n".join(kept) + "\n") if kept else "")
            after = runner(["crontab", "-l"])
            residual = marker in (after.stdout or "")
    else:
        label = f"io.agent-scheduler.{slug}"
        task_name = label
        home = home_dir or Path.home()
        plist_path = home / "Library" / "LaunchAgents" / f"{label}.plist"
        if not dry_run:
            if plist_path.is_file():
                runner(["launchctl", "unload", str(plist_path)])
                plist_path.unlink()
            residual = plist_path.is_file()

    if not dry_run:
        _, cfg = _load_registry_and_config(state_dir)
        cfg["scheduler_installed"] = False
        _write_json_atomic(state_dir / "config.json", cfg)
    return {"ok": not residual, "dry_run": dry_run, "platform": plat, "identifier": task_name, "residual_installed": residual}


def decommission_host(
    *,
    repo_root: Path,
    state_dir: Path,
    backup_dest: str = "",
    platform: str = "auto",
    home_dir: Path | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    dest_dir = Path(backup_dest) if backup_dest else repo_root / ".agent-scheduler-backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().strftime("%Y%m%d-%H%M%SZ")
    zip_path = dest_dir / f"agent-scheduler-backup-{stamp}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(state_dir.rglob("*")):
            if path.is_file() and path.name != "tick.lock":
                zf.write(path, path.relative_to(state_dir.parent).as_posix())

    env_keys: list[str] = []
    env_file = repo_root / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
            ln = raw.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                env_keys.append(ln.split("=", 1)[0].strip())

    uninst = uninstall_scheduler(repo_root=repo_root, state_dir=state_dir, platform=platform, home_dir=home_dir, cmd_runner=cmd_runner)
    return {"ok": bool(uninst.get("ok")), "backup_zip": str(zip_path), "env_key_names": env_keys, "uninstall": uninst}


def build_doctor_report(*, repo_root: Path, state_dir: Path, platform: str = "auto", cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    op_tz = reg.get("operator_timezone", "Asia/Shanghai")
    ref = utc_now()
    health = get_runner_health(state_dir, runners=cfg.get("runner_order") or DEFAULT_RUNNER_ORDER, now_utc=ref)
    runners = [
        {"priority": idx, "runner": r, "binary": resolve_runner_binary(r), **health.get(r, {})}
        for idx, r in enumerate(cfg.get("runner_order") or DEFAULT_RUNNER_ORDER, 1)
    ]
    open_reviews = 0
    if (state_dir / "state.db").is_file():
        with _open_db(state_dir) as conn:
            open_reviews = int(conn.execute("SELECT COUNT(*) FROM review_items WHERE status = 'open'").fetchone()[0])

    return {
        "ok": True,
        "utc": to_utc_iso(ref),
        "operator_time": format_operator_time(ref, op_tz),
        "platform": _target_platform(platform),
        "scheduler_installed": bool(cfg.get("scheduler_installed")),
        "paused_all": bool(cfg.get("paused_all")),
        "active_tasks": len(reg.get("automations", [])),
        "retired_tasks": len(reg.get("retired_automations", [])),
        "open_review_items": open_reviews,
        "runners": runners,
    }


def export_plugin(dest: Path, *, overwrite: bool = False) -> dict[str, Any]:
    target = Path(dest).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "multi-agent-scheduler",
        "version": "1.0.0",
        "description": "Repo-hosted deterministic cron scheduler and headless multi-agent failover.",
        "skills": ["skills/multi-agent-scheduler"],
        "rules": ["rules/AGENTS.md"],
    }
    _write_json_atomic(target / "plugin.json", manifest)
    (target / "rules").mkdir(parents=True, exist_ok=True)
    (target / "rules" / "AGENTS.md").write_text(
        "# Multi-Agent Scheduler Rules\n\n"
        "- If a repository contains `.agent-scheduler/registry.json`, load `multi-agent-scheduler` before editing or creating scheduled jobs.\n"
        "- Do not create duplicate desktop-UI automations when OS tick scheduling is active.\n"
        "- Keep timestamps stored as `UTC` internally and rendered in the configured `operator_timezone`.\n",
        encoding="utf-8",
    )
    skill_dest = target / "skills" / "multi-agent-scheduler"
    if skill_dest.exists() and overwrite:
        shutil.rmtree(skill_dest)
    shutil.copytree(SKILL_ROOT, skill_dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv"))
    return {"ok": True, "plugin_dir": str(target), "config_json_untouched": True}


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Portable multi-agent repo scheduler & failover CLI.")
    parser.add_argument("--root", default="", help="Target repository root (defaults to cwd)")
    parser.add_argument("--state-dir", default="", help="Override .agent-scheduler directory")
    sub = parser.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init")
    p_init.add_argument("--operator-tz", default="Asia/Shanghai")
    p_init.add_argument("--order", default=",".join(DEFAULT_RUNNER_ORDER))
    p_init.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add")
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--name", default="")
    p_add.add_argument("--cron", required=True)
    p_add.add_argument("--prompt", default="")
    p_add.add_argument("--prompt-file", default="")
    p_add.add_argument("--precheck-cmd", default="")
    p_add.add_argument("--timeout", type=int, default=300)
    p_add.add_argument("--json", action="store_true")

    for cmd_name in ("list", "doctor", "pause-all", "resume-all"):
        p = sub.add_parser(cmd_name)
        p.add_argument("--json", action="store_true")

    for cmd_name in ("enable", "disable"):
        p = sub.add_parser(cmd_name)
        p.add_argument("task_id")
        p.add_argument("--json", action="store_true")

    p_ret = sub.add_parser("retire")
    p_ret.add_argument("task_id")
    p_ret.add_argument("--reason", default="")
    p_ret.add_argument("--purge-files", action="store_true")
    p_ret.add_argument("--dry-run", action="store_true")
    p_ret.add_argument("--json", action="store_true")

    p_ord = sub.add_parser("set-order")
    p_ord.add_argument("order_csv")
    p_ord.add_argument("--json", action="store_true")

    p_inst = sub.add_parser("install")
    p_inst.add_argument("--interval", type=int, default=5)
    p_inst.add_argument("--platform", default="auto")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.add_argument("--json", action="store_true")

    p_un = sub.add_parser("uninstall")
    p_un.add_argument("--platform", default="auto")
    p_un.add_argument("--dry-run", action="store_true")
    p_un.add_argument("--json", action="store_true")

    p_dec = sub.add_parser("decommission")
    p_dec.add_argument("--backup-dest", default="")
    p_dec.add_argument("--platform", default="auto")
    p_dec.add_argument("--json", action="store_true")

    p_tick = sub.add_parser("tick")
    p_tick.add_argument("--now-utc", default="")
    p_tick.add_argument("--dry-run", action="store_true")
    p_tick.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run")
    p_run.add_argument("--id", required=True)
    p_run.add_argument("--slot-key", default="")
    p_run.add_argument("--force", action="store_true")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--runner", default="")
    p_run.add_argument("--json", action="store_true")

    p_logs = sub.add_parser("logs")
    p_logs.add_argument("--id", default="")
    p_logs.add_argument("--limit", type=int, default=20)
    p_logs.add_argument("--json", action="store_true")

    p_res = sub.add_parser("resume")
    p_res.add_argument("--run-id", default="")
    p_res.add_argument("--last", action="store_true")
    p_res.add_argument("--json", action="store_true")

    p_rev = sub.add_parser("resolve-review")
    p_rev.add_argument("item_id")
    p_rev.add_argument("--json", action="store_true")

    p_exp = sub.add_parser("export-plugin")
    p_exp.add_argument("--dest", required=True)
    p_exp.add_argument("--overwrite", action="store_true")
    p_exp.add_argument("--json", action="store_true")

    args = parser.parse_args()
    cmd = args.cmd or "doctor"
    repo_root = Path(args.root).resolve() if args.root else Path.cwd().resolve()
    sdir = state_dir_for(repo_root, args.state_dir or None)

    def _emit(payload: dict[str, Any]) -> int:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload.get("ok", True) else 1

    if cmd == "init":
        return _emit(init_workspace(repo_root=repo_root, state_dir=sdir, operator_tz=args.operator_tz, runner_order=[x.strip() for x in args.order.split(",") if x.strip()]))
    if cmd == "add":
        return _emit(add_task(task_id=args.id, name=args.name, cron=args.cron, prompt_text=args.prompt, prompt_source=args.prompt_file, precheck_cmd=args.precheck_cmd, timeout_seconds=args.timeout, repo_root=repo_root, state_dir=sdir))
    if cmd == "list":
        reg, cfg = _load_registry_and_config(sdir)
        return _emit({"ok": True, "automations": reg.get("automations", []), "retired": reg.get("retired_automations", []), "paused_all": cfg.get("paused_all", False)})
    if cmd in ("enable", "disable"):
        return _emit(set_task_enabled(args.task_id, cmd == "enable", state_dir=sdir))
    if cmd == "retire":
        return _emit(retire_task(args.task_id, reason=args.reason, purge_files=args.purge_files, dry_run=args.dry_run, state_dir=sdir))
    if cmd in ("pause-all", "resume-all"):
        _, cfg = _load_registry_and_config(sdir)
        cfg["paused_all"] = cmd == "pause-all"
        _write_json_atomic(sdir / "config.json", cfg)
        return _emit({"ok": True, "paused_all": cfg["paused_all"]})
    if cmd == "set-order":
        order = [x.strip().lower() for x in args.order_csv.split(",") if x.strip()]
        invalid = [x for x in order if x not in VALID_RUNNERS]
        if not order or invalid:
            return _emit({"ok": False, "error": f"Invalid runner(s): {invalid or args.order_csv}"})
        _, cfg = _load_registry_and_config(sdir)
        cfg["runner_order"] = order
        _write_json_atomic(sdir / "config.json", cfg)
        return _emit({"ok": True, "runner_order": order})
    if cmd == "install":
        return _emit(install_scheduler(repo_root=repo_root, state_dir=sdir, interval_minutes=args.interval, platform=args.platform, dry_run=args.dry_run))
    if cmd == "uninstall":
        return _emit(uninstall_scheduler(repo_root=repo_root, state_dir=sdir, platform=args.platform, dry_run=args.dry_run))
    if cmd == "decommission":
        return _emit(decommission_host(repo_root=repo_root, state_dir=sdir, backup_dest=args.backup_dest, platform=args.platform))
    if cmd == "tick":
        ref = parse_utc_iso(args.now_utc) if args.now_utc else None
        return _emit(run_tick(repo_root=repo_root, state_dir=sdir, now_utc=ref, dry_run=args.dry_run))
    if cmd == "run":
        return _emit(execute_task(task_id=args.id, repo_root=repo_root, state_dir=sdir, slot_key=args.slot_key, force=args.force, dry_run=args.dry_run, runner_override=args.runner))
    if cmd == "doctor":
        return _emit(build_doctor_report(repo_root=repo_root, state_dir=sdir))
    if cmd == "logs":
        rows: list[dict[str, Any]] = []
        if (sdir / "state.db").is_file():
            with _open_db(sdir) as conn:
                if args.id:
                    q = conn.execute("SELECT * FROM slot_leases WHERE task_id = ? ORDER BY started_at_utc DESC LIMIT ?", (args.id, args.limit))
                else:
                    q = conn.execute("SELECT * FROM slot_leases ORDER BY started_at_utc DESC LIMIT ?", (args.limit,))
                rows = [dict(r) for r in q.fetchall()]
        return _emit({"ok": True, "runs": rows})
    if cmd == "resume":
        with _open_db(sdir) as conn:
            if args.run_id:
                row = conn.execute("SELECT * FROM slot_leases WHERE run_id = ?", (args.run_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM slot_leases ORDER BY started_at_utc DESC LIMIT 1").fetchone()
        if not row:
            return _emit({"ok": False, "error": "No run records found"})
        return _emit({"ok": True, "run": dict(row), "inbox_path": str(sdir / "inbox" / "REVIEW_INBOX.md")})
    if cmd == "resolve-review":
        reg, _ = _load_registry_and_config(sdir)
        return _emit(resolve_review_item(sdir, args.item_id, operator_tz=reg.get("operator_timezone", "Asia/Shanghai")))
    if cmd == "export-plugin":
        return _emit(export_plugin(Path(args.dest), overwrite=args.overwrite))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
