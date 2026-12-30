"""Append-only usage & miss JSONL telemetry and zero-hit metabolism reporting."""
from __future__ import annotations

from collections import Counter
import datetime as dt
import json
import os
from pathlib import Path
import re
from typing import Any

from .config import GovernorConfig, to_posix
from .reachability import analyze_static_reachability


def _utc_now(now_utc: dt.datetime | None = None) -> dt.datetime:
    if now_utc is None:
        return dt.datetime.now(dt.timezone.utc)
    return now_utc.astimezone(dt.timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=dt.timezone.utc)


def _iso_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str) -> dt.datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        return d.astimezone(dt.timezone.utc) if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _append_jsonl(path: Path, row: dict[str, Any]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        return True
    except OSError:
        return False


def _read_jsonl(path: Path, *, cutoff_utc: dt.datetime | None = None) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        for raw_line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            s = raw_line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if cutoff_utc is not None:
                ts = _parse_iso_utc(str(obj.get("ts_utc") or ""))
                if ts is not None and ts < cutoff_utc:
                    continue
            out.append(obj)
    except OSError:
        return []
    return out


def record_usage(
    cfg: GovernorConfig, *, capability_id: str, caller_mode: str = "interactive",
    host: str = "", ok: bool = True, detail: str = "", now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    row = {
        "ts_utc": _iso_utc(_utc_now(now_utc)), "project_id": cfg.project_id,
        "capability_id": str(capability_id or "").strip(), "caller_mode": str(caller_mode or "interactive").strip(),
        "host": str(host or "").strip(), "ok": bool(ok), "detail": str(detail or "")[:180],
    }
    return {"ok": _append_jsonl(cfg.usage_log, row), "row": row}


def record_miss(
    cfg: GovernorConfig, *, miss_type: str, rule_id: str, mode: str = "warn_only",
    host: str = "", caller_mode: str = "interactive", subject: str = "", reason: str = "",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    row = {
        "ts_utc": _iso_utc(_utc_now(now_utc)), "project_id": cfg.project_id,
        "miss_type": str(miss_type or "").strip(), "rule_id": str(rule_id or "").strip(),
        "mode": str(mode or "warn_only").strip(), "host": str(host or "").strip(),
        "caller_mode": str(caller_mode or "interactive").strip(),
        "subject": str(subject or "")[:120], "reason": str(reason or "")[:240],
    }
    return {"ok": _append_jsonl(cfg.misses_log, row), "row": row}


def _scan_ephemeral_clusters(cfg: GovernorConfig) -> list[dict[str, Any]]:
    tel = cfg.telemetry
    eph_raw = str(tel.get("ephemeral_dir") or "").strip()
    if not eph_raw:
        return []
    eph_dir = Path(eph_raw)
    if not eph_dir.is_absolute():
        eph_dir = (cfg.repo_root / eph_dir).resolve()
    if not eph_dir.is_dir():
        return []
    threshold = max(2, int(tel.get("ephemeral_promote_threshold") or 3))
    buckets: dict[str, list[str]] = {}
    for p in sorted(eph_dir.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in {".py", ".mjs", ".js", ".ps1", ".sh"}:
            continue
        stem = re.sub(r"^\d{4}[-_]?\d{2}[-_]?\d{2}[-_]*", "", p.stem.lower())
        stem = re.sub(r"[-_]?v?\d+$", "", stem)
        key = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-", stem).strip("-") or p.stem.lower()
        buckets.setdefault(key, []).append(to_posix(p.relative_to(eph_dir)))
    return [
        {"cluster": k, "count": len(v), "files": v[:10], "promote_recommended": len(v) >= threshold}
        for k, v in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(v) >= threshold
    ]


def _resolve_playbook_hits_file(cfg: GovernorConfig, *, must_exist: bool = False) -> Path | None:
    pb_hits_raw = str(cfg.telemetry.get("playbook_hits_path") or "").strip()
    if not pb_hits_raw:
        return None
    p = Path(pb_hits_raw)
    if p.is_absolute():
        return p.resolve()
    repo_cand = (cfg.repo_root / p).resolve()
    if must_exist and repo_cand.is_file():
        return repo_cand
    return (cfg.state_dir / p).resolve()


def record_playbook_hits(
    cfg: GovernorConfig,
    card_ids: list[str] | tuple[str, ...],
    *,
    caller_mode: str = "context_push",
    host: str = "",
    sync_hits_file: bool = True,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record inline-pushed or read playbook card hits into `usage_log` and optional `playbook_hits_path`."""
    clean_ids: list[str] = []
    seen: set[str] = set()
    for raw in card_ids or ():
        s = str(raw or "").strip()
        if s.startswith("playbook:"):
            s = s.split(":", 1)[1].strip()
        if s and s not in seen:
            seen.add(s)
            clean_ids.append(s)
    if not clean_ids:
        return {"ok": True, "recorded": 0, "cards": []}

    ref = _utc_now(now_utc)
    now_iso = _iso_utc(ref)
    for cid in clean_ids:
        record_usage(cfg, capability_id=f"playbook:{cid}", caller_mode=caller_mode, host=host, ok=True, detail="playbook_hit", now_utc=ref)

    hits_file = _resolve_playbook_hits_file(cfg, must_exist=False) if sync_hits_file else None
    if hits_file is not None:
        cards_map: dict[str, Any] = {}
        if hits_file.is_file():
            try:
                raw_obj = json.loads(hits_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw_obj, dict) and isinstance(raw_obj.get("cards"), dict):
                    cards_map = dict(raw_obj["cards"])
            except (OSError, json.JSONDecodeError):
                cards_map = {}
        for cid in clean_ids:
            cur = cards_map.get(cid) if isinstance(cards_map.get(cid), dict) else {}
            cards_map[cid] = {"hit_count": int(cur.get("hit_count") or 0) + 1, "last_hit_at_utc": now_iso}
        try:
            hits_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = hits_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"version": 1, "updated_at_utc": now_iso, "cards": cards_map}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, hits_file)
        except OSError:
            pass
    return {"ok": True, "recorded": len(clean_ids), "cards": clean_ids}


def _load_external_hit_ids(cfg: GovernorConfig, *, cutoff_utc: dt.datetime | None = None) -> set[str]:
    hit_ids: set[str] = set()
    p = _resolve_playbook_hits_file(cfg, must_exist=True)
    if p is None or not p.is_file():
        return hit_ids
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        cards = raw.get("cards") if isinstance(raw, dict) else {}
        if isinstance(cards, dict):
            for cid, info in cards.items():
                if not isinstance(info, dict) or int(info.get("hit_count") or 0) <= 0:
                    continue
                if cutoff_utc is not None:
                    ts = _parse_iso_utc(str(info.get("last_hit_at_utc") or ""))
                    if ts is not None and ts < cutoff_utc:
                        continue
                hit_ids.add(f"playbook:{cid}")
                hit_ids.add(str(cid))
    except (OSError, json.JSONDecodeError):
        pass
    return hit_ids


def build_telemetry_report(
    cfg: GovernorConfig,
    index: dict[str, Any],
    *,
    days: int = 30,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    ref = _utc_now(now_utc)
    cutoff = ref - dt.timedelta(days=max(1, int(days)))
    usage_rows = _read_jsonl(cfg.usage_log, cutoff_utc=cutoff)
    miss_rows = _read_jsonl(cfg.misses_log, cutoff_utc=cutoff)

    usage_by_cap = Counter(str(r.get("capability_id") or "") for r in usage_rows if r.get("capability_id"))
    usage_by_host = Counter(str(r.get("host") or "unknown") for r in usage_rows)
    misses_by_rule = Counter(str(r.get("rule_id") or "unknown") for r in miss_rows)
    misses_by_host = Counter(str(r.get("host") or "unknown") for r in miss_rows)
    misses_by_type = Counter(str(r.get("miss_type") or "unknown") for r in miss_rows)

    seen_ids = set(usage_by_cap.keys()) | _load_external_hit_ids(cfg, cutoff_utc=cutoff)
    active_stage = str(index.get("active_stage") or "").strip()

    direct_active_ids: set[str] = set()
    for item in index.get("items") or []:
        cid = str(item.get("id") or "")
        sid = str(item.get("short_id") or "")
        if cid and (cid in seen_ids or sid in seen_ids):
            direct_active_ids.add(cid)

    reach = analyze_static_reachability(cfg, index, direct_active_ids=direct_active_ids)
    embedded_map: dict[str, list[str]] = reach.get("embedded_by") or {}

    active_direct: list[dict[str, Any]] = []
    active_embedded: list[dict[str, Any]] = []
    dormant_stage: list[dict[str, Any]] = []
    true_zero_hit: list[dict[str, Any]] = []
    classification: dict[str, str] = {}

    for item in index.get("items") or []:
        cid = str(item.get("id") or "")
        sid = str(item.get("short_id") or "")
        if not cid:
            continue
        kind = str(item.get("kind") or "")
        enf = str(item.get("enforcement") or "")
        dom = str(item.get("domain") or "")
        bstage = str(item.get("business_stage") or "").strip()

        if active_stage and bstage and bstage != active_stage:
            dormant_stage.append({"id": cid, "kind": kind, "domain": dom, "business_stage": bstage, "active_stage": active_stage, "state": "DORMANT_STAGE"})
            classification[cid] = "DORMANT_STAGE"
        elif cid in direct_active_ids:
            cnt = int(usage_by_cap.get(cid, 0) or usage_by_cap.get(sid, 0))
            active_direct.append({"id": cid, "kind": kind, "enforcement": enf, "domain": dom, "usage_count": cnt, "state": "ACTIVE_DIRECT"})
            classification[cid] = "ACTIVE_DIRECT"
        elif cid in embedded_map or sid in embedded_map:
            eb = embedded_map.get(cid) or embedded_map.get(sid) or []
            active_embedded.append({"id": cid, "kind": kind, "enforcement": enf, "domain": dom, "embedded_by": list(eb), "suggest_hide_from_agent_menu": bool(kind == "script"), "state": "ACTIVE_EMBEDDED"})
            classification[cid] = "ACTIVE_EMBEDDED"
        else:
            true_zero_hit.append({"id": cid, "kind": kind, "enforcement": enf, "domain": dom, "state": "TRUE_ZERO_HIT"})
            classification[cid] = "TRUE_ZERO_HIT"

    for ditem in index.get("dormant_items") or []:
        if isinstance(ditem, dict) and str(ditem.get("id") or "") and str(ditem["id"]) not in classification:
            cid = str(ditem["id"])
            dormant_stage.append({"id": cid, "kind": str(ditem.get("kind") or "playbook"), "domain": str(ditem.get("domain") or ""), "business_stage": str(ditem.get("business_stage") or ""), "active_stage": str(ditem.get("active_stage") or active_stage), "state": "DORMANT_STAGE"})
            classification[cid] = "DORMANT_STAGE"

    eph_clusters = _scan_ephemeral_clusters(cfg)
    total_events = len(usage_rows) + len(miss_rows)
    miss_rate = round(len(miss_rows) / total_events, 4) if total_events > 0 else 0.0
    state_map = {"ACTIVE_DIRECT": active_direct, "ACTIVE_EMBEDDED": active_embedded, "DORMANT_STAGE": dormant_stage, "TRUE_ZERO_HIT": true_zero_hit}

    return {
        "ok": True, "project_id": cfg.project_id, "window_days": int(days), "generated_at_utc": _iso_utc(ref),
        "usage_count": len(usage_rows), "miss_count": len(miss_rows), "miss_rate": miss_rate,
        "top_used": [{"id": k, "count": v} for k, v in usage_by_cap.most_common(15)],
        "usage_by_host": dict(usage_by_host),
        "top_misses": [{"rule_id": k, "count": v} for k, v in misses_by_rule.most_common(15)],
        "misses_by_host": dict(misses_by_host), "misses_by_type": dict(misses_by_type),
        "zero_hit_count": len(true_zero_hit), "zero_hit_sample": true_zero_hit[:25],
        "state_counts": {k: len(v) for k, v in state_map.items()}, "states": state_map,
        "active_direct": active_direct, "active_embedded": active_embedded,
        "dormant_stage": dormant_stage, "true_zero_hit": true_zero_hit, "classification": classification,
        "suggest_hide_from_agent_menu": [x["id"] for x in active_embedded if x.get("suggest_hide_from_agent_menu")],
        "reachability_summary": reach.get("summary") or {}, "ephemeral_clusters": eph_clusters,
        "mcp_escalation_recommended": bool(len(miss_rows) >= 10 and miss_rate > 0.15),
    }
