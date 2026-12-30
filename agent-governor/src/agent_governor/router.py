"""0-Token deterministic capability discovery, turn-intent routing, task prefetch, and bypass guards."""
from __future__ import annotations

import json
import re
from typing import Any

from .config import GovernorConfig

_ASCII_WORD_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,}", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CJK_ASCII_SPACE_RE = re.compile(
    r"(?<=[\u4e00-\u9fff])\s+(?=[a-z0-9])|(?<=[a-z0-9])\s+(?=[\u4e00-\u9fff])",
    re.IGNORECASE,
)
_CMD_SPLIT_RE = re.compile(r"(?:\r?\n|;|&&|\|\|)")
_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "with", "this", "that", "from", "into", "help", "please",
        "can", "you", "how", "what", "why", "check", "use", "using", "make", "need",
        "我们", "一下", "这个", "那个", "怎么", "可以", "帮我", "现在", "目前", "觉得",
        "方案", "不错", "讨论", "思考", "谢谢", "你好", "好的", "今天", "天气", "总结",
    }
)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "…"
    budget = max(1, max_bytes - len(suffix.encode("utf-8")))
    cut = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return cut + suffix


def _extract_tokens(text: str) -> tuple[set[str], set[str]]:
    low = (text or "").lower()
    ascii_toks = {m.group(0) for m in _ASCII_WORD_RE.finditer(low) if len(m.group(0)) >= 3 and m.group(0) not in _STOP_WORDS}
    cjk_runs = [m.group(0) for m in _CJK_RUN_RE.finditer(low)]
    cjk_grams: set[str] = set()
    for run in cjk_runs:
        if run not in _STOP_WORDS:
            cjk_grams.add(run)
        for i in range(max(0, len(run) - 1)):
            bg = run[i : i + 2]
            if bg not in _STOP_WORDS:
                cjk_grams.add(bg)
    return ascii_toks, cjk_grams


def _normalize_cjk_spacing(text: str) -> str:
    return _CJK_ASCII_SPACE_RE.sub("", (text or "").lower())


def _tag_matches(query_low: str, ascii_toks: set[str], tag: str, *, query_compact: str = "") -> bool:
    t = (tag or "").strip().lower()
    if not t:
        return False
    if re.search(r"[\u4e00-\u9fff]", t):
        t_comp = _normalize_cjk_spacing(t)
        q_comp = query_compact or _normalize_cjk_spacing(query_low)
        return len(t_comp) >= 2 and (t in query_low or t_comp in q_comp)
    if any(ch in t for ch in (" ", "/", ".", "-", "_", ":")):
        if len(t) >= 4:
            return t in query_low
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", query_low))
    if len(t) <= 2:
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", query_low))
    return (t in ascii_toks) or bool(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", query_low))


def _score_item(
    item: dict[str, Any],
    query_low: str,
    ascii_toks: set[str],
    cjk_grams: set[str],
    *,
    domain_filter: str = "",
    enforcement_filter: str = "",
    boost_ids: set[str] | None = None,
) -> tuple[float, list[str]]:
    if domain_filter:
        doms = {str(item.get("domain") or "").lower()} | {str(d).lower() for d in (item.get("domains") or [])}
        if domain_filter.lower() not in doms:
            return 0.0, []
    if enforcement_filter and str(item.get("enforcement") or "").upper() != enforcement_filter.upper():
        return 0.0, []

    score = 0.0
    signals: list[str] = []
    q_comp = _normalize_cjk_spacing(query_low)

    item_id = str(item.get("id") or "")
    short_id = str(item.get("short_id") or "")
    is_boosted = bool(boost_ids and (item_id in boost_ids or short_id in boost_ids))

    # 1. Explicit regex patterns
    for pat in item.get("intent_patterns") or []:
        try:
            if pat and re.search(pat, query_low, flags=re.IGNORECASE):
                score += 4.5
                signals.append(f"re:{pat[:24]}")
        except re.error:
            continue

    # 2. Exact intent_tags / triggers
    tag_hits = 0
    for tag in item.get("intent_tags") or []:
        if _tag_matches(query_low, ascii_toks, tag, query_compact=q_comp):
            tag_hits += 1
            score += 3.2 if tag_hits <= 3 else 1.2
            signals.append(f"tag:{tag}")

    # 3. Direct name / short_id hit
    sid_low = short_id.lower()
    if sid_low and len(sid_low) >= 3 and _tag_matches(query_low, ascii_toks, sid_low, query_compact=q_comp):
        score += 4.0
        signals.append(f"id:{short_id}")

    # 4. Token overlap with title + summary + replaces_diy
    haystack = " ".join(
        [
            str(item.get("title") or ""),
            str(item.get("summary") or ""),
            " ".join(item.get("replaces_diy") or []),
        ]
    ).lower()
    hay_ascii, hay_cjk = _extract_tokens(haystack)
    common_ascii = ascii_toks & hay_ascii
    common_cjk = cjk_grams & hay_cjk
    if common_ascii:
        score += min(3.0, 1.0 * len(common_ascii))
        signals.extend(f"tok:{t}" for t in sorted(common_ascii)[:3])
    if common_cjk:
        score += min(2.4, 0.7 * len(common_cjk))
        signals.extend(f"cjk:{g}" for g in sorted(common_cjk)[:3])

    if is_boosted:
        score += 3.2 if score > 0 else 2.2
        signals.insert(0, "domain_route_boost")

    if score <= 0:
        return 0.0, []

    # Small priority tie-breaker + enforcement boost
    pri = int(item.get("priority") or 50)
    enf = str(item.get("enforcement") or "")
    enf_bonus = 0.35 if enf == "A_MANDATORY" else (0.2 if enf == "B_CONTEXT_PUSH" else 0.0)
    score += round(enf_bonus + min(0.5, pri / 200.0), 3)
    return round(score, 3), signals[:6]


def _match_domain_routes(cfg: GovernorConfig, query_text: str) -> list[dict[str, Any]]:
    routes = cfg.routing.get("domain_routes")
    if not isinstance(routes, list):
        return []
    q_low = (query_text or "").lower()
    q_comp = _normalize_cjk_spacing(q_low)
    ascii_toks, _ = _extract_tokens(q_low)
    hits: list[dict[str, Any]] = []
    for rt in routes:
        if not isinstance(rt, dict):
            continue
        rid = str(rt.get("id") or "").strip()
        if not rid:
            continue
        matched_by: list[str] = []
        for pat in rt.get("patterns") or []:
            try:
                if pat and re.search(pat, query_text or "", flags=re.IGNORECASE):
                    matched_by.append(f"re:{pat[:24]}")
            except re.error:
                continue
        for kw in rt.get("keywords") or []:
            if _tag_matches(q_low, ascii_toks, str(kw), query_compact=q_comp):
                matched_by.append(f"kw:{kw}")
        if matched_by:
            hits.append(
                {
                    "id": rid,
                    "domain": str(rt.get("domain") or "").strip(),
                    "boost_ids": [str(x).strip() for x in (rt.get("boost_ids") or []) if str(x).strip()],
                    "hint": str(rt.get("hint") or "").strip(),
                    "matched_by": matched_by[:4],
                }
            )
    return hits


def find_capabilities(
    index: dict[str, Any],
    query: str,
    *,
    cfg: GovernorConfig | None = None,
    top_k: int = 5,
    domain: str = "",
    enforcement: str = "",
    min_score: float = 0.8,
) -> dict[str, Any]:
    """Deterministic 0-Token capability discovery across scripts, skills, playbooks, and external tools."""
    q = (query or "").strip()
    if not q:
        return {"ok": True, "query": q, "matches": [], "domain_routes": []}

    route_hits = _match_domain_routes(cfg, q) if cfg is not None else []
    boost_ids: set[str] = set()
    for rh in route_hits:
        boost_ids.update(rh.get("boost_ids") or [])

    q_low = q.lower()
    ascii_toks, cjk_grams = _extract_tokens(q_low)
    scored: list[tuple[float, dict[str, Any], list[str]]] = []

    for item in index.get("items") or []:
        sc, sigs = _score_item(item, q_low, ascii_toks, cjk_grams, domain_filter=domain, enforcement_filter=enforcement, boost_ids=boost_ids)
        if sc >= float(min_score):
            scored.append((sc, item, sigs))

    scored.sort(key=lambda tup: (-tup[0], str(tup[1].get("id") or "")))
    matches = [
        {
            "id": item["id"], "short_id": item.get("short_id", ""), "kind": item["kind"],
            "domain": item.get("domain", ""), "enforcement": item.get("enforcement", "C_ON_DEMAND"),
            "score": sc, "matched_signals": sigs, "title": item.get("title", ""),
            "summary": item.get("summary", ""), "canonical_cmd": item.get("canonical_cmd", ""),
            "preconditions": item.get("preconditions", []), "path": item.get("path", ""),
        }
        for sc, item, sigs in scored[: max(1, int(top_k))]
    ]
    return {"ok": True, "query": q, "matches": matches, "domain_routes": route_hits}


def route_turn_intent(
    cfg: GovernorConfig,
    index: dict[str, Any],
    user_text: str,
    *,
    already_injected: set[str] | None = None,
) -> dict[str, Any]:
    """Classify an interactive user message and build a <=800B contextual push reminder (or silent skip)."""
    text = (user_text or "").strip()
    if len(text) < 2:
        return {"ok": True, "matched": False, "inject_text": "", "route_ids": [], "item_ids": []}

    min_score = float(cfg.routing.get("turn_intent_min_score") or 2.8)
    max_bytes = int(cfg.routing.get("max_turn_inject_bytes") or 800)
    res = find_capabilities(index, text, cfg=cfg, top_k=12, min_score=min_score)
    route_hits = res.get("domain_routes") or []
    matches = res.get("matches") or []

    if not route_hits and (not matches or float(matches[0]["score"]) < min_score):
        return {"ok": True, "matched": False, "inject_text": "", "route_ids": [], "item_ids": []}

    seen = already_injected or set()
    route_ids = [r["id"] for r in route_hits]
    # Pick compact balanced set: <=1 skill, <=2 playbooks, <=3 scripts/external_tools
    picked_skills: list[dict[str, Any]] = []
    picked_cards: list[dict[str, Any]] = []
    picked_tools: list[dict[str, Any]] = []
    for m in matches:
        if m["kind"] == "skill" and len(picked_skills) < 1:
            picked_skills.append(m)
        elif m["kind"] == "playbook" and len(picked_cards) < 2:
            picked_cards.append(m)
        elif m["kind"] in {"script", "external_tool"} and len(picked_tools) < 3:
            picked_tools.append(m)

    candidate_keys = set(route_ids) | {x["id"] for x in picked_skills + picked_cards + picked_tools}
    if candidate_keys and candidate_keys.issubset(seen):
        return {"ok": True, "matched": True, "deduped": True, "inject_text": "", "route_ids": route_ids, "item_ids": []}

    lines: list[str] = ["[agov 场景路由提醒]"]
    for rh in route_hits[:2]:
        if rh.get("hint"):
            lines.append(f"- 规则: {rh['hint']}")
    if picked_skills:
        lines.append("- 优先技能: " + ", ".join(f"`{s['short_id']}`" for s in picked_skills))
    for card in picked_cards:
        lines.append(f"- 卡片 `{card['short_id']}`: {card['title']}")
    for tool in picked_tools:
        tag = "[标准入口]" if tool.get("enforcement") == "A_MANDATORY" else "[推荐工具]"
        cmd = tool.get("canonical_cmd") or tool.get("path") or tool["short_id"]
        lines.append(f"- {tag} `{cmd}`")

    inject_text = _truncate_utf8("\n".join(lines), max_bytes)
    return {
        "ok": True,
        "matched": True,
        "deduped": False,
        "route_ids": route_ids,
        "item_ids": [x["id"] for x in picked_skills + picked_cards + picked_tools],
        "inject_text": inject_text,
        "bytes": len(inject_text.encode("utf-8")),
    }


def route_task_prefetch(
    cfg: GovernorConfig,
    index: dict[str, Any],
    *,
    task_id: str = "",
    domain: str = "",
    workflow_stage: str = "",
    triggers: list[str] | None = None,
    track_id: str = "",
    market: str = "",
    workspace_mode: str = "repo",
    max_bytes: int = 1500,
) -> dict[str, Any]:
    """Assemble a deterministic static-first Task Capability Manifest for background/headless/isolated runs."""
    dom = (domain or "").strip().lower()
    ws = (workflow_stage or "").strip().lower()
    tr_set = {str(x).strip().lower() for x in (triggers or []) if str(x).strip()}
    tk_low = (track_id or "").strip().lower()
    mk_up = (market or "").strip().upper()
    if not dom and not ws and not tr_set:
        return {"ok": True, "task_id": task_id, "workspace_mode": workspace_mode, "cards": [], "tools": [], "skills": [], "manifest_md": "", "bytes": 0}

    cards: list[tuple[float, dict[str, Any]]] = []
    tools: list[tuple[float, dict[str, Any]]] = []
    skills: list[dict[str, Any]] = []

    for item in index.get("items") or []:
        kind = item.get("kind")
        idom = str(item.get("domain") or "").lower()
        idoms = {idom} | {str(d).lower() for d in (item.get("domains") or [])}
        if kind == "playbook":
            sc = 0.0
            if dom and dom in idoms:
                sc += 3.0
            if ws and ws in {str(x).lower() for x in (item.get("workflow_stage") or [])}:
                sc += 3.5
            tags = {str(x).lower() for x in (item.get("intent_tags") or [])}
            sc += 2.0 * len(tr_set & tags)
            tracks = {str(x).lower() for x in (item.get("tracks") or ["ALL"])}
            if tk_low and tk_low in tracks:
                sc += 1.5
            elif tk_low and "all" not in tracks:
                continue
            markets = {str(x).upper() for x in (item.get("markets") or ["ALL"])}
            if mk_up and mk_up in markets:
                sc += 1.5
            elif mk_up and "ALL" not in markets:
                continue
            if sc > 0:
                cards.append((sc + int(item.get("priority") or 50) / 200.0, item))
        elif kind in {"script", "external_tool"}:
            enf = str(item.get("enforcement") or "")
            sc = 0.0
            if dom and dom in idoms:
                sc += 3.0
            tags = {str(x).lower() for x in (item.get("intent_tags") or [])}
            sc += 2.0 * len(tr_set & tags)
            if enf == "A_MANDATORY" and (not dom or dom in idoms):
                sc += 2.5
            if sc > 0:
                tools.append((sc + int(item.get("priority") or 50) / 200.0, item))
        elif kind == "skill" and item.get("scope") == "project":
            if not dom or dom in idoms or dom in str(item.get("summary") or "").lower():
                skills.append(item)

    cards.sort(key=lambda t: (-t[0], t[1]["id"]))
    tools.sort(key=lambda t: (-t[0], t[1]["id"]))
    top_cards = [c for _, c in cards[:3]]
    top_tools = [t for _, t in tools[:5]]
    top_skills = skills[:2]

    lines = [f"## Task Capability Manifest ({task_id or dom or 'general'} | mode={workspace_mode})"]
    if workspace_mode == "isolated":
        lines.append("- Isolated workdir active: follow the tools and rules below explicitly (repo AGENTS.md is not in cwd).")
    if top_skills:
        lines.append("- Skills: " + ", ".join(f"`{s['short_id']}`" for s in top_skills))
    if top_cards:
        lines.append("- Active Playbook Cards:")
        for c in top_cards:
            lines.append(f"  - `{c['short_id']}` {c['title']}: {c['summary'][:90]}")
    if top_tools:
        lines.append("- Authorized Tools:")
        for t in top_tools:
            badge = "MUST" if t.get("enforcement") == "A_MANDATORY" else "USE"
            lines.append(f"  - [{badge}] `{t.get('canonical_cmd') or t.get('path')}`")

    manifest_md = _truncate_utf8("\n".join(lines), max_bytes)
    return {"ok": True, "task_id": task_id, "workspace_mode": workspace_mode, "cards": [c["short_id"] for c in top_cards], "tools": [t["id"] for t in top_tools], "skills": [s["short_id"] for s in top_skills], "manifest_md": manifest_md, "bytes": len(manifest_md.encode("utf-8"))}


def _strip_shell_comments(cmd_text: str) -> str:
    cleaned: list[str] = []
    for raw_ln in (cmd_text or "").splitlines():
        ln = re.sub(r"(?:^|\s)#.*$", "", raw_ln).strip()
        if ln:
            cleaned.append(ln)
    return "\n".join(cleaned)


def _expand_tool_aliases(tool_name: str, tool_args: dict[str, Any] | str | None) -> set[str]:
    tname = str(tool_name or "").strip()
    aliases = {tname}
    if tname == "call_mcp_tool" and isinstance(tool_args, dict):
        srv = str(tool_args.get("ServerName") or tool_args.get("server_name") or "").strip()
        tn = str(tool_args.get("ToolName") or tool_args.get("tool_name") or "").strip()
        if srv and tn:
            srv_u = srv.replace("-", "_")
            aliases.update({f"mcp_{srv}_{tn}", f"mcp_{srv_u}_{tn}", f"mcp__{srv}__{tn}", f"mcp__{srv_u}__{tn}"})
            if srv_u.endswith("_image"):
                aliases.add(f"mcp_{srv_u[:-6]}_{tn}")
    return aliases


def check_tool_bypass(
    cfg: GovernorConfig,
    tool_name: str,
    tool_args: dict[str, Any] | str | None,
) -> dict[str, Any]:
    """Check a PreToolUse invocation against declarative zero-false-positive bypass guards."""
    tname = str(tool_name or "").strip()
    aliases = _expand_tool_aliases(tname, tool_args)
    is_shell_tool = tname.lower() in {"run_command", "bash", "shell"}
    cmd_raw = ""
    if is_shell_tool and isinstance(tool_args, dict):
        cmd_raw = str(tool_args.get("CommandLine") or tool_args.get("command") or tool_args.get("cmd") or "")
    elif isinstance(tool_args, str):
        cmd_raw = tool_args

    full_args_text = (
        tool_args
        if isinstance(tool_args, str)
        else json.dumps(tool_args or {}, ensure_ascii=False)
    )
    segments: list[str] = []
    if is_shell_tool and cmd_raw:
        stripped = _strip_shell_comments(cmd_raw)
        segments = [seg.strip() for seg in _CMD_SPLIT_RE.split(stripped) if seg.strip()]
    if not segments:
        segments = [_strip_shell_comments(full_args_text) if is_shell_tool else full_args_text]

    for bg in cfg.bypass_guards:
        mode = str(bg.get("mode") or "warn_only").strip().lower()
        if mode == "off":
            continue
        tools = [str(x).strip() for x in (bg.get("tools") or []) if str(x).strip()]
        if tools and not any(
            any(re.fullmatch(t, al) or t == al or t == "*" for al in aliases)
            for t in tools
        ):
            continue
        allow_paths = [str(x).strip().lower().replace("\\", "/") for x in (bg.get("allow_paths") or []) if str(x).strip()]
        allow_contains = [str(x).strip().lower() for x in (bg.get("allow_cmd_contains") or []) if str(x).strip()]
        pat = str(bg.get("pattern") or "").strip()

        for seg in segments:
            norm_seg = seg.lower().replace("\\", "/")
            if allow_paths and any(ap in norm_seg for ap in allow_paths):
                continue
            if allow_contains and any(ac in norm_seg for ac in allow_contains):
                continue
            matched = True
            if pat:
                try:
                    matched = bool(re.search(pat, seg, flags=re.IGNORECASE))
                except re.error:
                    matched = False
            if matched:
                decision = mode if mode in {"deny", "ask", "force_ask"} else "allow"
                return {"ok": True, "matched": True, "guard_id": str(bg.get("id") or "bypass_guard"), "mode": mode, "decision": decision, "message": str(bg.get("message") or "Bypass guard triggered.")}

    return {"ok": True, "matched": False, "guard_id": "", "mode": "off", "decision": "allow", "message": ""}
