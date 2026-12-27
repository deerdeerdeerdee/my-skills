# /// script
# requires-python = ">=3.12"
# ///
"""Portable read-only Magpie gateway audit & 3-gate new-model probe helper.

Strictly read-only against ~/.config/magpie/: never edits Magpie config files
and never prints raw API keys or tokens.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULT_MAGPIE_DIR = Path.home() / ".config" / "magpie"
DEFAULT_GATEWAY_URL = "http://127.0.0.1:3425"
DEFAULT_EXPLORE_MODELS = [
    "group/glm-5.4",
    "group/kimi-k3.2-flash",
    "group/minimax-m4",
    "group/mimo-v2.6-pro",
]
GROUP_PATTERNS: list[tuple[str, str]] = [
    ("deepseek-v4.1-flash", r"deepseek[-_.]?v4[.-]1[-_.]?flash"),
    ("claude-opus-5.5", r"claude[-_.]?opus[-_.]?5[.-]5"),
    ("claude-sonnet-5.5", r"claude[-_.]?sonnet[-_.]?5[.-]5"),
    ("gpt-6.3-astra", r"gpt[-_.]?6[.-]3[-_.]?astra"),
    ("gpt-6.2-astra", r"gpt[-_.]?6[.-]2[-_.]?astra"),
    ("gpt-6.2-sol", r"gpt[-_.]?6[.-]2[-_.]?sol"),
    ("gpt-6.1-sol", r"gpt[-_.]?6[.-]1[-_.]?sol"),
    ("gemini-4-neon", r"gemini[-_.]?4[-_.]?neon"),
    ("glm-5.4", r"glm[-_.]?5[.-]4"),
    ("kimi-k3.2-flash", r"kimi[-_.]?k3[.-]2[-_.]?flash"),
    ("minimax-m4", r"minimax[-_.]?m4"),
    ("mimo-v2.6-pro", r"mimo[-_.]?v2[.-]6[-_.]?pro"),
]


def _load_json(path: Path) -> Any:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _latest_balances(bh: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, series in bh.items():
        if not isinstance(series, list) or not series:
            continue
        pid = key.split("|", 1)[0]
        last = series[-1]
        if isinstance(last, dict) and "amount" in last:
            out[pid] = f"{last['amount']}"
    return out


def _usage_24h(ufile: Path) -> dict[str, dict[str, Any]]:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)
    agg: dict[str, dict[str, Any]] = defaultdict(lambda: {"ok": 0, "fail": 0, "ttfts": []})
    if not ufile.is_file():
        return agg
    for line in ufile.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        ts_raw = str(row.get("t") or "")
        try:
            ts = dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except Exception:
            continue
        if ts < cutoff:
            continue
        pid = str(row.get("provider") or "?")
        if row.get("status") == 200:
            agg[pid]["ok"] += 1
            ttft = row.get("ttft_ms") or row.get("ms")
            if isinstance(ttft, (int, float)) and ttft > 0:
                agg[pid]["ttfts"].append(float(ttft) / 1000.0)
        else:
            agg[pid]["fail"] += 1
    return agg


def cmd_status(magpie_dir: Path, as_json: bool = False) -> int:
    pdoc = _load_json(magpie_dir / "providers.json")
    bh = _load_json(magpie_dir / "balance-history.json")
    gw = _load_json(magpie_dir / "gateway.json")
    balances = _latest_balances(bh)
    usage = _usage_24h(magpie_dir / "usage.jsonl")

    active_rows = []
    off_count = 0
    for p in pdoc.get("providers", []):
        on = not p.get("off", False) and p.get("enabled", True)
        if not on:
            off_count += 1
            continue
        pid = p["id"]
        n_keys = (1 if p.get("key") else 0) + len(p.get("keys") or [])
        u = usage[pid]
        total = u["ok"] + u["fail"]
        rate = f"{(u['ok'] / total * 100):.0f}%" if total else "-"
        p50 = f"{statistics.median(u['ttfts']):.1f}s" if u["ttfts"] else "-"
        budgets = p.get("budgets") or []
        bstr = ",".join(f"${b.get('usd')}/{b.get('period')}" for b in budgets if isinstance(b, dict)) or "-"
        active_rows.append(
            {
                "id": pid,
                "name": p.get("name") or pid,
                "keys": n_keys,
                "balance": balances.get(pid, "-"),
                "budget": bstr,
                "first_token_s": p.get("firstToken") or "-",
                "calls_24h": total,
                "ok_rate_24h": rate,
                "p50_ttft": p50,
            }
        )

    payload = {
        "gateway": {"addr": gw.get("addr"), "version": gw.get("version"), "pid": gw.get("pid")},
        "active_providers": active_rows,
        "standby_providers_count": off_count,
        "groups_count": len(pdoc.get("groups", [])),
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"Magpie Gateway: {gw.get('addr')} (v{gw.get('version')}, pid={gw.get('pid')})")
    print(f"Active providers: {len(active_rows)} | Cold standby (OFF): {off_count} | Groups: {payload['groups_count']}\n")
    print(f"{'Provider':20s} {'Keys':>4s} {'Balance':>9s} {'Budget':>9s} {'FT':>4s} {'24h':>5s} {'OK%':>5s} {'p50':>6s}")
    print("-" * 70)
    for r in active_rows:
        print(
            f"{r['id']:20s} {r['keys']:4d} {str(r['balance']):>9s} {r['budget']:>9s} "
            f"{str(r['first_token_s']):>4s} {r['calls_24h']:5d} {r['ok_rate_24h']:>5s} {r['p50_ttft']:>6s}"
        )
    return 0


def _call_chat(
    gateway_url: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    timeout: int = 25,
) -> tuple[float, dict[str, Any]]:
    body: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0, "max_tokens": 256}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    req = urllib.request.Request(
        f"{gateway_url.rstrip('/')}/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer magpie-local"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return time.perf_counter() - t0, raw


def probe_one(gateway_url: str, model: str) -> dict[str, Any]:
    res: dict[str, Any] = {
        "model": model,
        "json_ok": False,
        "tool_ok": False,
        "latency_s": None,
        "verdict": "FAIL",
        "error": "",
    }
    try:
        t1, r1 = _call_chat(
            gateway_url,
            model,
            [{"role": "user", "content": 'Return ONLY valid JSON: {"status":"ok","check":123}'}],
        )
        res["latency_s"] = round(t1, 2)
        content = (((r1.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if "{" in content and "}" in content:
            parsed = json.loads(content[content.find("{") : content.rfind("}") + 1])
            res["json_ok"] = parsed.get("status") == "ok" and parsed.get("check") == 123

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "ping_check",
                    "description": "Echo a probe token",
                    "parameters": {
                        "type": "object",
                        "properties": {"token": {"type": "string"}},
                        "required": ["token"],
                    },
                },
            }
        ]
        t2, r2 = _call_chat(
            gateway_url,
            model,
            [{"role": "user", "content": 'Call tool ping_check with token="alpha".'}],
            tools=tools,
        )
        msg = (r2.get("choices") or [{}])[0].get("message") or {}
        tcalls = msg.get("tool_calls") or []
        res["tool_ok"] = any((tc.get("function") or {}).get("name") == "ping_check" for tc in tcalls)
        res["latency_s"] = round(max(t1, t2), 2)
        if res["json_ok"] and res["tool_ok"] and res["latency_s"] <= 12.0:
            res["verdict"] = "PASS_PROD"
        elif res["json_ok"]:
            res["verdict"] = "CHAT_ONLY"
    except Exception as exc:
        res["error"] = str(exc)[:180]
    return res


def cmd_probe(gateway_url: str, models: list[str], as_json: bool = False) -> int:
    results = [probe_one(gateway_url, m) for m in models]
    if as_json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print(f"{'Model':36s} {'JSON':>5s} {'Tool':>5s} {'Time':>7s} {'Verdict':>10s}  Error")
        print("-" * 84)
        for r in results:
            print(
                f"{r['model']:36s} {str(r['json_ok']):>5s} {str(r['tool_ok']):>5s} "
                f"{(str(r['latency_s']) + 's') if r['latency_s'] is not None else '-':>7s} "
                f"{r['verdict']:>10s}  {r['error']}"
            )
    return 0 if all(r["verdict"] in ("PASS_PROD", "CHAT_ONLY") for r in results) else 1


def cmd_onboard(magpie_dir: Path, gateway_url: str, provider_id: str, run_probe: bool = True, as_json: bool = False) -> int:
    pdoc = _load_json(magpie_dir / "providers.json")
    prov = next((p for p in pdoc.get("providers", []) if p.get("id") == provider_id), None)
    if not prov:
        print(f"Provider not found: {provider_id}")
        return 1
    enabled_models = list(prov.get("models") or [])
    pool_models = list(dict.fromkeys(enabled_models + list(prov.get("pickedFrom") or [])))
    matched: list[dict[str, Any]] = []
    novel: list[str] = []
    for mid in pool_models:
        gid = next((g for g, pat in GROUP_PATTERNS if re.search(pat, mid, re.IGNORECASE)), None)
        if gid:
            entry: dict[str, Any] = {
                "target_group": f"group/{gid}",
                "provider_model": f"{provider_id}/{mid}",
                "enabled_on_provider": mid in enabled_models,
            }
            if run_probe and entry["enabled_on_provider"]:
                entry["probe"] = probe_one(gateway_url, entry["provider_model"])
            matched.append(entry)
        else:
            novel.append(mid)

    report = {
        "provider": provider_id,
        "unlisted": bool(prov.get("unlisted")),
        "firstToken": prov.get("firstToken"),
        "matched_workspace_models": matched,
        "novel_species_candidates": novel[:15],
    }
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print(f"Provider: {provider_id} | unlisted={report['unlisted']} | firstToken={report['firstToken']}")
    print("\nMatched existing workspace groups:")
    for m in matched:
        pr = m.get("probe")
        pstr = (
            f" | probe={pr['verdict']} ({pr['latency_s']}s)"
            if pr
            else (" | (enable on provider to probe)" if not m["enabled_on_provider"] else "")
        )
        print(f"  {m['target_group']:28s} <- {m['provider_model']}{pstr}")
    if novel:
        print(f"\nUnmapped / novel models ({len(novel)} total, showing up to 15): {novel[:15]}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Portable read-only Magpie audit & 3-gate probe")
    ap.add_argument("--magpie-dir", default=str(DEFAULT_MAGPIE_DIR), help="Magpie config dir (default: ~/.config/magpie)")
    ap.add_argument("--gateway-url", default=DEFAULT_GATEWAY_URL, help="Magpie local gateway URL")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Inspect active providers, balances, budgets, and 24h health")
    p_st.add_argument("--json", action="store_true")

    p_pr = sub.add_parser("probe", help="Run 3-gate promotion check (JSON + Tool Calling + <12s latency)")
    p_pr.add_argument("--model", action="append", default=[], help="Model ID (e.g. group/glm-5.4)")
    p_pr.add_argument("--all-explore", action="store_true", help="Probe default exploration models")
    p_pr.add_argument("--json", action="store_true")

    p_ob = sub.add_parser("onboard", help="Detect group mappings & probe a newly added provider (read-only)")
    p_ob.add_argument("provider_id", help="Provider ID in Magpie (e.g. raccoon)")
    p_ob.add_argument("--no-probe", action="store_true", help="Only inspect mappings without live probing")
    p_ob.add_argument("--json", action="store_true")

    args = ap.parse_args()
    magpie_dir = Path(args.magpie_dir).expanduser()
    if args.cmd == "status":
        return cmd_status(magpie_dir, as_json=args.json)
    if args.cmd == "onboard":
        return cmd_onboard(magpie_dir, args.gateway_url, args.provider_id, run_probe=not args.no_probe, as_json=args.json)
    models = list(args.model)
    if args.all_explore or not models:
        models = list(DEFAULT_EXPLORE_MODELS)
    return cmd_probe(args.gateway_url, models, as_json=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
