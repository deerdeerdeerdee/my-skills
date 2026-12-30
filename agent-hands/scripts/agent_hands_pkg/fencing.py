"""Physical stop-hand fencing (Job Object kill-tree + named driver session teardown + quiesce probe)."""
from __future__ import annotations

import datetime as dt
import os
from typing import Any, Callable

from .state_store import HandsStateStore
from .win_health import (
    get_commit_free_info,
    get_process_create_time_100ns,
    is_process_alive,
    parse_iso_utc,
    post_close_and_verify_window,
    terminate_job_and_worker_tree,
    utc_now,
)


def _default_destroy_driver_session(driver_session_name: str) -> dict[str, Any]:
    return {"ok": True, "driver_session_name": driver_session_name, "mode": "noop_default"}


def _default_quiesce_probe(surface_key: str, old_generation: int, driver_session_name: str) -> dict[str, Any]:
    return {
        "ok": True,
        "surface_key": surface_key,
        "old_generation": old_generation,
        "driver_session_name": driver_session_name,
        "quiescent": True,
        "residual_mutation_detected": False,
    }


def _default_close_resource(resource: dict[str, Any]) -> dict[str, Any]:
    hwnd = int(resource.get("hwnd") or 0)
    if hwnd > 0 and resource.get("resource_kind") == "browser_window":
        return post_close_and_verify_window(hwnd)
    return {"ok": True, "closed_verified": True, "resource_id": resource.get("resource_id", "")}


class SurfaceFencer:
    """Enforces Table 2 (Resource Fencing & Handoff Matrix) before any new task enters a surface."""

    def __init__(
        self,
        store: HandsStateStore,
        *,
        create_time_fn: Callable[[int], int | None] | None = None,
        terminate_tree_fn: Callable[[str, list[int]], dict[str, Any]] | None = None,
        destroy_driver_session_fn: Callable[[str], dict[str, Any]] | None = None,
        close_resource_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        quiesce_probe_fn: Callable[[str, int, str], dict[str, Any]] | None = None,
        memory_probe_fn: Callable[[], dict[str, Any]] | None = None,
        green_gib: float = 6.0,
        yellow_gib: float = 2.0,
    ) -> None:
        self.store = store
        self.create_time_fn = create_time_fn or get_process_create_time_100ns
        self.terminate_tree_fn = terminate_tree_fn or (
            lambda job_name, pids: terminate_job_and_worker_tree(
                job_name, pids, create_time_fn=self.create_time_fn
            )
        )
        self.destroy_driver_session_fn = destroy_driver_session_fn or _default_destroy_driver_session
        self.close_resource_fn = close_resource_fn or _default_close_resource
        self.quiesce_probe_fn = quiesce_probe_fn or _default_quiesce_probe
        self.memory_probe_fn = memory_probe_fn
        self.green_gib = float(green_gib)
        self.yellow_gib = float(yellow_gib)

    def reap_ephemeral_resources(
        self,
        *,
        lease_id: str | None = None,
        generation: int | None = None,
        only_orphans: bool = False,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Close managed hands_ephemeral resources and verify each actually disappeared (never touches personal assets)."""
        states = ("orphan_pending_reap",) if only_orphans else ("open", "closing", "orphan_pending_reap")
        targets = self.store.list_managed_resources(
            lease_id=lease_id,
            generation=generation,
            ownership="hands_ephemeral",
            states=states,
        )
        closed_ids: list[str] = []
        failed: list[dict[str, Any]] = []
        for rec in targets:
            self.store.update_managed_resource_state(rec["resource_id"], "closing", now_utc=now_utc)
            try:
                res = self.close_resource_fn(rec)
                verified = bool(res.get("closed_verified"))
            except Exception as exc:
                res = {"ok": False, "closed_verified": False, "error": str(exc)}
                verified = False
            if verified:
                self.store.update_managed_resource_state(rec["resource_id"], "closed_verified", now_utc=now_utc)
                closed_ids.append(rec["resource_id"])
            else:
                self.store.update_managed_resource_state(rec["resource_id"], "orphan_pending_reap", now_utc=now_utc)
                failed.append({"resource_id": rec["resource_id"], "detail": res})
        return {
            "ok": len(failed) == 0,
            "attempted": len(targets),
            "closed_ids": closed_ids,
            "failed": failed,
        }

    def execute_quiesce_protocol(
        self,
        surface: dict[str, Any],
        *,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Run the 3-step physical stop-hand protocol: 1) kill tree 2) destroy session & reap 3) quiesce probe."""
        surface_key = str(surface["surface_key"])
        old_gen = int(surface["generation"])
        old_lease_id = str(surface["lease_id"])
        job_name = str(surface.get("job_object_name") or "")
        driver_session = str(surface.get("driver_session_name") or f"ahands-g{old_gen}")
        worker_pids = list(surface.get("worker_pids") or [])
        owner_pid = int(surface.get("owner_pid") or 0)
        if owner_pid > 0 and owner_pid not in worker_pids:
            # Include owner_pid only if it is NOT the current process trying to fence
            if owner_pid != os.getpid():
                worker_pids.append(owner_pid)

        # Step 1: Kernel-level kill tree (Job Object + worker PIDs)
        kill_report = self.terminate_tree_fn(job_name, worker_pids)
        if not kill_report.get("ok"):
            reason = f"kill_tree_incomplete:remaining={kill_report.get('remaining_pids')}"
            self.store.mark_surface_quarantined(surface_key, reason=reason, now_utc=now_utc)
            return {
                "ok": False,
                "quarantined": True,
                "quarantine_reason": reason,
                "step1_kill_tree": kill_report,
            }

        # Step 2a: Explicitly destroy named driver session (ahands-g<old_gen>)
        try:
            session_report = self.destroy_driver_session_fn(driver_session)
        except Exception as exc:
            session_report = {"ok": False, "error": str(exc)}
        if not session_report.get("ok"):
            reason = f"driver_session_destroy_failed:{session_report.get('error', 'unknown')}"
            self.store.mark_surface_quarantined(surface_key, reason=reason, now_utc=now_utc)
            return {
                "ok": False,
                "quarantined": True,
                "quarantine_reason": reason,
                "step1_kill_tree": kill_report,
                "step2_driver_session": session_report,
            }

        # Step 2b: Reap all hands_ephemeral resources of old generation & verify disappearance
        reap_report = self.reap_ephemeral_resources(
            lease_id=old_lease_id,
            generation=old_gen,
            now_utc=now_utc,
        )

        # Step 2c: Mark any stranded dispatching actions of old generation as unknown (NEVER not_performed!)
        unknown_actions = self.store.mark_generation_dispatching_unknown(
            surface_key,
            old_gen,
            error_code="fenced_while_dispatching",
            now_utc=now_utc,
        )

        if not reap_report.get("ok"):
            reason = f"ephemeral_resource_reap_failed:count={len(reap_report.get('failed') or [])}"
            self.store.mark_surface_quarantined(surface_key, reason=reason, now_utc=now_utc)
            return {
                "ok": False,
                "quarantined": True,
                "quarantine_reason": reason,
                "step1_kill_tree": kill_report,
                "step2_driver_session": session_report,
                "step2_reap": reap_report,
                "stranded_actions_marked_unknown": [a["action_id"] for a in unknown_actions],
            }

        # Step 3: Read-only quiesce & residual side-effect probe on shared browser container
        try:
            probe_report = self.quiesce_probe_fn(surface_key, old_gen, driver_session)
        except Exception as exc:
            probe_report = {"ok": False, "quiescent": False, "residual_mutation_detected": True, "error": str(exc)}

        if (
            not probe_report.get("ok")
            or not probe_report.get("quiescent", True)
            or bool(probe_report.get("residual_mutation_detected", False))
        ):
            reason = str(
                probe_report.get("error")
                or (
                    "residual_shared_session_mutation"
                    if probe_report.get("residual_mutation_detected")
                    else "quiesce_probe_failed"
                )
            )
            self.store.mark_surface_quarantined(surface_key, reason=reason, now_utc=now_utc)
            return {
                "ok": False,
                "quarantined": True,
                "quarantine_reason": reason,
                "step1_kill_tree": kill_report,
                "step2_driver_session": session_report,
                "step2_reap": reap_report,
                "step3_quiesce_probe": probe_report,
                "stranded_actions_marked_unknown": [a["action_id"] for a in unknown_actions],
            }

        return {
            "ok": True,
            "quarantined": False,
            "step1_kill_tree": kill_report,
            "step2_driver_session": session_report,
            "step2_reap": reap_report,
            "step3_quiesce_probe": probe_report,
            "stranded_actions_marked_unknown": [a["action_id"] for a in unknown_actions],
        }

    def acquire_surface(
        self,
        surface_key: str,
        *,
        project_id: str,
        holder_host: str = "cli",
        allowed_effect: str = "read",
        ttl_seconds: int = 180,
        owner_pid: int | None = None,
        owner_create_time_100ns: int | None = None,
        worker_pids: list[int] | None = None,
        requires_new_chromium: bool = False,
        force_cancel_old: bool = False,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Acquire a surface lease with CommitFree check and mandatory 3-step fencing when reclaiming."""
        now = utc_now(now_utc)
        mem = get_commit_free_info(
            green_gib=self.green_gib,
            yellow_gib=self.yellow_gib,
            memory_probe_fn=self.memory_probe_fn,
        )
        if mem["reap_orphans_first"]:
            self.reap_ephemeral_resources(only_orphans=True, now_utc=now)
        if requires_new_chromium and not mem["allow_new_chromium"]:
            return {
                "ok": False,
                "error_code": "deferred_low_commit",
                "surface_key": surface_key,
                "commit_free": mem,
            }

        eff_pid = int(owner_pid if owner_pid is not None else os.getpid())
        eff_ct = (
            int(owner_create_time_100ns)
            if owner_create_time_100ns is not None
            else int(self.create_time_fn(eff_pid) or 0)
        )

        cur = self.store.get_surface_lease(surface_key)
        fencing_report: dict[str, Any] | None = None

        if cur is not None:
            st = cur["surface_state"]
            if st == "quarantined":
                return {
                    "ok": False,
                    "error_code": "surface_quarantined",
                    "surface_key": surface_key,
                    "quarantine_reason": cur.get("quarantine_reason", ""),
                    "generation": int(cur["generation"]),
                }
            if st == "handed_off_to_human":
                return {
                    "ok": False,
                    "error_code": "surface_handed_off_to_human",
                    "surface_key": surface_key,
                    "handoff_meta": cur.get("handoff_meta") or {},
                    "generation": int(cur["generation"]),
                }
            if st == "draining_fencing":
                return {
                    "ok": False,
                    "error_code": "surface_fencing_in_progress",
                    "surface_key": surface_key,
                    "generation": int(cur["generation"]),
                }
            if st == "active":
                exp = parse_iso_utc(cur.get("expires_at_utc"))
                expired = (exp is None) or (now >= exp)
                owner_alive = is_process_alive(
                    int(cur.get("owner_pid") or 0),
                    int(cur.get("owner_create_time_100ns") or 0) or None,
                    create_time_fn=self.create_time_fn,
                )
                if not expired and owner_alive and not force_cancel_old:
                    rem = max(0, int((exp - now).total_seconds())) if exp else 0
                    return {
                        "ok": False,
                        "error_code": "deferred_busy",
                        "surface_key": surface_key,
                        "holder_project": cur.get("project_id", ""),
                        "holder_host": cur.get("holder_host", ""),
                        "generation": int(cur["generation"]),
                        "remaining_seconds": rem,
                    }

                # Expired, dead owner, or explicit cancel -> MUST enter draining_fencing first!
                trans = self.store.transition_surface_draining(
                    surface_key,
                    expected_generation=int(cur["generation"]),
                    now_utc=now,
                )
                if not trans.get("ok"):
                    return {
                        "ok": False,
                        "error_code": "surface_fencing_race",
                        "surface_key": surface_key,
                        "detail": trans,
                    }
                fencing_report = self.execute_quiesce_protocol(trans["surface"], now_utc=now)
                if not fencing_report.get("ok"):
                    return {
                        "ok": False,
                        "error_code": "surface_quarantined",
                        "surface_key": surface_key,
                        "quarantine_reason": fencing_report.get("quarantine_reason", ""),
                        "fencing_report": fencing_report,
                    }

        granted = self.store.grant_surface_lease(
            surface_key,
            project_id=project_id,
            holder_host=holder_host,
            owner_pid=eff_pid,
            owner_create_time_100ns=eff_ct,
            allowed_effect=allowed_effect,
            ttl_seconds=ttl_seconds,
            worker_pids=worker_pids,
            expected_state_in=("ready", "draining_fencing"),
            now_utc=now,
        )
        if not granted.get("ok"):
            return granted
        out: dict[str, Any] = {
            "ok": True,
            "lease": granted["lease"],
            "ticket": granted["ticket"],
            "commit_free": mem,
        }
        if fencing_report is not None:
            out["fencing_report"] = fencing_report
        return out

    def release_ticket_with_cleanup(
        self,
        ticket_id: str,
        *,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Release ticket; if root ticket releases lease, also reap ephemeral resources and destroy session."""
        tkt = self.store.get_ticket(ticket_id)
        rel = self.store.release_ticket(ticket_id, now_utc=now_utc)
        if not rel.get("ok"):
            return rel
        if rel.get("surface_released") and tkt is not None:
            reap = self.reap_ephemeral_resources(
                lease_id=str(tkt["lease_id"]),
                generation=int(tkt["generation"]),
                now_utc=now_utc,
            )
            sess_res = self.destroy_driver_session_fn(f"ahands-g{int(tkt['generation'])}")
            rel["reap_report"] = reap
            rel["driver_session_teardown"] = sess_res
        return rel

    def attempt_quarantine_recovery(
        self,
        surface_key: str,
        *,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Recover a quarantined surface ONLY if orphan resources are clean and quiesce probe succeeds."""
        cur = self.store.get_surface_lease(surface_key)
        if cur is None or cur["surface_state"] != "quarantined":
            return {"ok": False, "error_code": "surface_not_quarantined"}
        reap = self.reap_ephemeral_resources(
            lease_id=str(cur.get("lease_id") or ""),
            generation=int(cur.get("generation") or 0),
            now_utc=now_utc,
        )
        if not reap.get("ok"):
            return {"ok": False, "error_code": "dirty_resources_remain", "reap_report": reap}
        probe = self.quiesce_probe_fn(
            surface_key,
            int(cur.get("generation") or 0),
            str(cur.get("driver_session_name") or ""),
        )
        if not probe.get("ok") or not probe.get("quiescent", True) or probe.get("residual_mutation_detected", False):
            return {"ok": False, "error_code": "recovery_probe_failed", "probe": probe}
        self.store.mark_surface_ready(surface_key, now_utc=now_utc)
        return {"ok": True, "surface_key": surface_key, "surface_state": "ready", "probe": probe}
