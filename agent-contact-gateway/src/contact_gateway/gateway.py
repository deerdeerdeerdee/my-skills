"""Zero-cost-first B2B contact discovery, email enrichment waterfall, and free social intel gateway."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable

from .config import get_state_dir, load_credentials, load_limits, mask_secret
from .providers import (
    ApolloOfficialClient,
    HttpFn,
    HunterClient,
    MonidClient,
    verify_mx_dns,
)
from .storage import GatewayStorage, make_cache_key

DEFAULT_DECISION_TITLES: tuple[str, ...] = (
    "founder",
    "co-founder",
    "owner",
    "managing director",
    "director",
    "ceo",
    "chief executive",
    "purchasing",
    "procurement",
    "buyer",
    "buying",
    "operations",
    "production",
    "supply chain",
    "general manager",
    "commercial",
    "head of",
    "principal",
    "gérant",
    "achats",
    "geschäftsführer",
    "directeur",
)

DEFAULT_EXCLUDE_TITLES: tuple[str, ...] = (
    "intern",
    "student",
    "assistant",
    "receptionist",
    "customer service",
    "customer support",
    "driver",
    "cashier",
    "volunteer",
    "hr ",
    "human resources",
    "recruiter",
)

SOCIAL_ROUTE_MAP: dict[tuple[str, str], str] = {
    ("reddit", "search"): "/free/reddit/search",
    ("reddit", "subreddit"): "/free/reddit/subreddit-posts",
    ("reddit", "post"): "/free/reddit/post",
    ("reddit", "comments"): "/free/reddit/comments",
    ("tiktok", "search"): "/free/tiktok/search",
    ("tiktok", "profile"): "/free/tiktok/profile",
    ("tiktok", "videos"): "/free/tiktok/videos",
    ("tiktok", "comments"): "/free/tiktok/comments",
    ("tiktok", "transcript"): "/free/tiktok/transcript",
    ("youtube", "search"): "/free/youtube/search",
    ("youtube", "video"): "/free/youtube/video",
    ("youtube", "comments"): "/free/youtube/comments",
    ("youtube", "transcript"): "/free/youtube/transcript",
    ("youtube", "channel"): "/free/youtube/channel",
    ("x", "search"): "/free/x/search",
}


def normalize_domain(raw: str) -> str:
    s = str(raw or "").strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = s.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    return s.removeprefix("www.")


def score_title_relevance(title: str, target_titles: list[str] | None = None) -> int:
    """Rank a candidate's title for B2B purchasing/decision-making relevance (0-100)."""
    t = str(title or "").strip().lower()
    if not t:
        return 10
    for ex in DEFAULT_EXCLUDE_TITLES:
        if ex in t:
            return 0
    score = 20
    if target_titles:
        for kw in target_titles:
            kw_l = str(kw or "").strip().lower()
            if kw_l and kw_l in t:
                score += 45
                break
    for kw in DEFAULT_DECISION_TITLES:
        if kw in t:
            score += 30
            break
    if any(w in t for w in ("purchasing", "procurement", "buyer", "buying", "achats", "operations", "production", "managing director", "owner", "founder", "principal")):
        score += 10
    return min(100, score)


class ContactGateway:
    """Unified zero-cost-first contact discovery & social intel engine."""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        include_home: bool = True,
        home_dir: Path | None = None,
        extra_env_paths: list[Path] | None = None,
        http_fn: HttpFn | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        mx_fn: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        self.state_dir = get_state_dir(state_dir, home_dir=home_dir)
        self.storage = GatewayStorage(self.state_dir)
        self.creds = load_credentials(
            state_dir=self.state_dir if state_dir else None,
            include_home=include_home,
            home_dir=home_dir,
            extra_env_paths=extra_env_paths,
        )
        self.limits = load_limits(self.state_dir, home_dir=home_dir)
        self.monid = MonidClient(self.creds.get("MONID_API_KEY", ""), http_fn=http_fn, sleep_fn=sleep_fn)
        self.apollo = ApolloOfficialClient(self.creds.get("APOLLO_API_KEY", ""), http_fn=http_fn)
        self.hunter = HunterClient(self.creds.get("HUNTER_API_KEY", ""), http_fn=http_fn)
        self.mx_fn = mx_fn or verify_mx_dns

    def people_search(
        self,
        *,
        domain: str = "",
        company: str = "",
        titles: list[str] | None = None,
        location: str = "",
        limit: int = 8,
        include_linkedin_fallback: bool = True,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """L1 zero-cost decision-maker search: Apollo exact-domain via Monid ($0) + LinkedIn search ($0)."""
        dom = normalize_domain(domain)
        comp = str(company or "").strip()
        if not dom and not comp:
            return {"ok": False, "error": "Provide at least domain or company"}

        target_titles = [str(t).strip() for t in (titles or []) if str(t).strip()]
        cache_params = {"domain": dom, "company": comp.lower(), "titles": sorted(t.lower() for t in target_titles), "location": location.lower(), "limit": int(limit)}
        ck = make_cache_key("people_search", "waterfall", "l1", cache_params)
        if not bypass_cache:
            cached = self.storage.cache_get(ck)
            if cached:
                self.storage.record_usage(provider="cache", endpoint="people_search", target=dom or comp, cache_hit=True)
                return {**cached, "cache_hit": True}

        attempts: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []

        # L1A: Apollo /mixed_people/api_search via Monid ($0 exact domain — zero false-positive company collision!)
        if dom and self.monid.api_key:
            qp: dict[str, Any] = {"q_organization_domains_list[]": [dom], "per_page": min(25, max(5, int(limit) * 2))}
            if target_titles:
                qp["person_titles[]"] = target_titles[:15]
            res = self.monid.run_endpoint("apollo", "/mixed_people/api_search", {"queryParams": qp}, allow_paid=False, tag=f"ps-{dom[:24]}")
            self.storage.record_usage(
                provider="monid:apollo",
                endpoint="/mixed_people/api_search",
                target=dom,
                status="ok" if res["ok"] else "error",
                http_status=res.get("http_status", 0),
                usd_cost=0.0,
            )
            out = res.get("output") if isinstance(res.get("output"), dict) else {}
            people = out.get("people") or []
            # If title filter returned 0, retry domain-wide without title filter ($0) so small SMB owners aren't missed
            if res["ok"] and not people and target_titles:
                qp_broad = {"q_organization_domains_list[]": [dom], "per_page": min(25, max(5, int(limit) * 2))}
                res2 = self.monid.run_endpoint("apollo", "/mixed_people/api_search", {"queryParams": qp_broad}, allow_paid=False, tag=f"psb-{dom[:22]}")
                self.storage.record_usage(
                    provider="monid:apollo",
                    endpoint="/mixed_people/api_search",
                    target=dom,
                    status="ok" if res2["ok"] else "error",
                    http_status=res2.get("http_status", 0),
                    usd_cost=0.0,
                )
                if res2["ok"] and isinstance(res2.get("output"), dict):
                    people = res2["output"].get("people") or []
                    out = res2["output"]
            attempts.append({"source": "monid:apollo/mixed_people/api_search", "ok": res["ok"], "hits": len(people), "usd_cost": 0.0})
            for p in people:
                if not isinstance(p, dict):
                    continue
                title = str(p.get("title") or "").strip()
                fname = str(p.get("first_name") or "").strip()
                lname_mask = str(p.get("last_name_obfuscated") or p.get("last_name") or "").strip()
                org_name = str(((p.get("organization") or {}).get("name")) or comp).strip()
                candidates.append(
                    {
                        "source": "apollo_free_preview",
                        "apollo_person_id": str(p.get("id") or ""),
                        "name": f"{fname} {lname_mask}".strip(),
                        "first_name": fname,
                        "last_name_obfuscated": lname_mask,
                        "title": title,
                        "company": org_name,
                        "domain": dom,
                        "linkedin_url": "",
                        "has_email_in_apollo": bool(p.get("has_email")),
                        "relevance_score": score_title_relevance(title, target_titles),
                    }
                )

        # L1B: Monid sft /free/linkedin/search ($0, 30/day) to get full names & personal /in/ LinkedIn URLs
        usage = self.storage.get_spend_and_counts()
        li_cap = int(self.limits.get("monid_free_linkedin_daily_cap", 30))
        if include_linkedin_fallback and comp and self.monid.api_key and usage["monid_free_linkedin_day"] < li_cap:
            body_li: dict[str, Any] = {"company": comp, "limit": min(10, max(3, int(limit)))}
            if location:
                body_li["location"] = location
            res_li = self.monid.run_endpoint("sft", "/free/linkedin/search", {"body": body_li}, allow_paid=False, tag=f"li-{comp[:20]}")
            self.storage.record_usage(
                provider="monid:sft",
                endpoint="/free/linkedin/search",
                target=comp,
                status="ok" if res_li["ok"] else "error",
                http_status=res_li.get("http_status", 0),
                usd_cost=0.0,
            )
            li_out = res_li.get("output")
            li_items: list[Any] = []
            if isinstance(li_out, dict):
                li_items = li_out.get("data") or li_out.get("results") or li_out.get("people") or li_out.get("items") or []
            elif isinstance(li_out, list):
                li_items = li_out
            attempts.append({"source": "monid:sft/free/linkedin/search", "ok": res_li["ok"], "hits": len(li_items), "usd_cost": 0.0})
            comp_tokens = [w for w in re.findall(r"[a-z0-9]{3,}", comp.lower()) if w not in ("ltd", "limited", "inc", "llc", "gmbh", "bv", "pty", "the")]
            for it in li_items:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name") or it.get("fullName") or f"{it.get('firstName','')} {it.get('lastName','')}".strip()).strip()
                headline = str(it.get("headline") or it.get("title") or it.get("position") or "").strip()
                url = str(it.get("url") or it.get("linkedinUrl") or it.get("profileUrl") or "").strip()
                # Company-match guard to avoid homonym collisions (e.g. "Campbell Laser" -> US eye clinic)
                hl_low = headline.lower()
                matched_company = True if not comp_tokens else any(tok in hl_low for tok in comp_tokens[:2])
                if not matched_company:
                    continue
                parts = name.split()
                candidates.append(
                    {
                        "source": "linkedin_free_search",
                        "apollo_person_id": "",
                        "name": name,
                        "first_name": parts[0] if parts else "",
                        "last_name": parts[-1] if len(parts) >= 2 else "",
                        "title": headline,
                        "company": comp,
                        "domain": dom,
                        "linkedin_url": url,
                        "has_email_in_apollo": False,
                        "relevance_score": score_title_relevance(headline, target_titles),
                    }
                )

        # Merge & deduplicate by first_name + title/linkedin, preferring higher relevance
        candidates.sort(key=lambda c: (c.get("relevance_score", 0), 1 if c.get("linkedin_url") else 0, 1 if c.get("has_email_in_apollo") else 0), reverse=True)
        result = {
            "ok": True,
            "domain": dom,
            "company": comp,
            "cache_hit": False,
            "usd_cost": 0.0,
            "candidates": candidates[: max(1, int(limit))],
            "attempts": attempts,
        }
        if candidates or any(a.get("ok") for a in attempts):
            self.storage.cache_put(
                cache_key=ck,
                namespace="people_search",
                provider="waterfall",
                endpoint="l1",
                payload=result,
                ttl_days=int(self.limits.get("cache_ttl_people_days", 30)),
            )
        return result

    def email_enrich(
        self,
        *,
        domain: str = "",
        first_name: str = "",
        last_name: str = "",
        linkedin_url: str = "",
        apollo_person_id: str = "",
        allow_paid: bool = False,
        verify_mx: bool = True,
        verify_hunter: bool = False,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Zero-cost-first email waterfall: Cache -> Monid Free ($0) -> Hunter Free ($0) -> Paid Apollo ($0.026 if allow_paid)."""
        dom = normalize_domain(domain)
        fn = str(first_name or "").strip()
        ln = str(last_name or "").strip()
        li = str(linkedin_url or "").strip()
        apid = str(apollo_person_id or "").strip()
        if not li and not apid and not (dom and fn and ln):
            return {"ok": False, "error": "Provide linkedin_url, apollo_person_id, or (domain + first_name + last_name)"}

        cache_params = {"dom": dom, "fn": fn.lower(), "ln": ln.lower(), "li": li.lower(), "apid": apid}
        ck = make_cache_key("email_enrich", "waterfall", "v1", cache_params)
        if not bypass_cache:
            cached = self.storage.cache_get(ck)
            if cached and cached.get("email"):
                self.storage.record_usage(provider="cache", endpoint="email_enrich", target=dom or li or apid, cache_hit=True)
                return {**cached, "cache_hit": True}

        attempts: list[dict[str, Any]] = []
        found_email = ""
        verified = False
        source_used = ""
        total_usd = 0.0
        extra_profile: dict[str, Any] = {}

        usage = self.storage.get_spend_and_counts()

        # Tier 2: Monid sft /free/people/enrich ($0, 30/day, 3/min)
        free_cap = int(self.limits.get("monid_free_people_enrich_daily_cap", 30))
        if self.monid.api_key and (li or (dom and fn and ln)) and usage["monid_free_people_day"] < free_cap:
            body_e: dict[str, Any] = {"url": li} if li else {"firstName": fn, "lastName": ln, "companyDomain": dom}
            res_f = self.monid.run_endpoint(
                "sft",
                "/free/people/enrich",
                {"body": body_e},
                allow_paid=False,
                tag=f"enr-{(dom or fn)[:20]}",
                timeout=int(self.limits.get("monid_free_people_enrich_timeout_sec", 95)),
            )
            self.storage.record_usage(
                provider="monid:sft",
                endpoint="/free/people/enrich",
                target=dom or li,
                status="ok" if res_f["ok"] else "error",
                http_status=res_f.get("provider_http") or res_f.get("http_status", 0),
                usd_cost=0.0,
            )
            out = res_f.get("output") if isinstance(res_f.get("output"), dict) else {}
            em = str(out.get("email") or "").strip().lower()
            ver = bool(out.get("verified"))
            attempts.append({"source": "monid:sft/free/people/enrich", "ok": res_f["ok"], "email": em, "verified": ver, "usd_cost": 0.0, "error": res_f.get("error")})
            if em:
                found_email = em
                verified = ver
                source_used = "monid_free_people_enrich"

        # Tier 3: Official Hunter.io email-finder ($0 monthly free pool, 50/mo cap) if still missing or unverified
        hunter_cap = float(self.limits.get("hunter_monthly_credit_cap", 50.0))
        if (not found_email) and self.hunter.api_key and dom and fn and ln and usage["hunter_month_credits"] < hunter_cap:
            res_h = self.hunter.email_finder(dom, fn, ln)
            self.storage.record_usage(
                provider="hunter",
                endpoint="email-finder",
                target=f"{fn} {ln}@{dom}",
                status="ok" if res_h["ok"] else "miss",
                http_status=res_h.get("http_status", 0),
                credits_used=float(res_h.get("credits_used") or 0.0),
            )
            attempts.append({"source": "hunter:email-finder", "ok": res_h["ok"], "email": res_h.get("email", ""), "score": res_h.get("score", 0), "credits_used": res_h.get("credits_used", 0.0)})
            if res_h.get("email"):
                found_email = str(res_h["email"]).lower()
                verified = str((res_h.get("verification") or {}).get("status") or "").lower() == "valid" or int(res_h.get("score") or 0) >= 85
                source_used = "hunter_official_free"

        # Tier 4: Monid apollo /people/match ($0.026, ONLY if allow_paid=True AND within daily/monthly caps!)
        if (not found_email or not verified) and allow_paid and self.monid.api_key:
            usage_now = self.storage.get_spend_and_counts()
            day_cap = float(self.limits.get("monid_daily_usd_cap", 0.30))
            mon_cap = float(self.limits.get("monid_monthly_usd_cap", 3.00))
            run_max = float(self.limits.get("monid_single_run_max_usd", 0.03))
            if usage_now["monid_day_usd"] + run_max > day_cap:
                attempts.append({"source": "monid:apollo/people/match", "ok": False, "blocked": f"daily_cap_reached ({usage_now['monid_day_usd']}/{day_cap} USD)"})
            elif usage_now["monid_month_usd"] + run_max > mon_cap:
                attempts.append({"source": "monid:apollo/people/match", "ok": False, "blocked": f"monthly_cap_reached ({usage_now['monid_month_usd']}/{mon_cap} USD)"})
            else:
                qp: dict[str, Any] = {}
                if apid:
                    qp["id"] = apid
                else:
                    if li:
                        qp["linkedin_url"] = li
                    if fn:
                        qp["first_name"] = fn
                    if ln:
                        qp["last_name"] = ln
                    if dom:
                        qp["domain"] = dom
                res_a = self.monid.run_endpoint(
                    "apollo",
                    "/people/match",
                    {"queryParams": qp},
                    allow_paid=True,
                    max_cost=run_max,
                    tag=f"ap-{(dom or apid)[:18]}",
                )
                usd = float(res_a.get("usd_cost") or 0.0)
                total_usd += usd
                self.storage.record_usage(
                    provider="monid:apollo",
                    endpoint="/people/match",
                    target=dom or apid or li,
                    status="ok" if res_a["ok"] else "error",
                    http_status=res_a.get("provider_http") or res_a.get("http_status", 0),
                    usd_cost=usd,
                )
                person = (res_a.get("output") or {}).get("person") if isinstance(res_a.get("output"), dict) else {}
                person = person if isinstance(person, dict) else {}
                em_a = str(person.get("email") or "").strip().lower()
                st_a = str(person.get("email_status") or "").strip().lower()
                attempts.append({"source": "monid:apollo/people/match", "ok": res_a["ok"], "email": em_a, "email_status": st_a, "usd_cost": usd, "error": res_a.get("error")})
                if em_a:
                    found_email = em_a
                    verified = st_a == "verified"
                    source_used = "monid_apollo_paid"
                    extra_profile = {
                        "name": person.get("name") or "",
                        "title": person.get("title") or "",
                        "linkedin_url": person.get("linkedin_url") or li,
                    }

        mx_info: dict[str, Any] | None = None
        if found_email and verify_mx:
            mx_info = self.mx_fn(found_email)

        hunter_verify_info: dict[str, Any] | None = None
        if found_email and not verified and verify_hunter and self.hunter.api_key:
            usage_now = self.storage.get_spend_and_counts()
            if usage_now["hunter_month_credits"] + 0.5 <= hunter_cap:
                hv = self.hunter.email_verifier(found_email)
                self.storage.record_usage(
                    provider="hunter",
                    endpoint="email-verifier",
                    target=found_email,
                    status="ok" if hv["ok"] else "error",
                    http_status=hv.get("http_status", 0),
                    credits_used=float(hv.get("credits_used") or 0.0),
                )
                hunter_verify_info = hv
                if hv.get("status") == "valid" or hv.get("result") == "deliverable":
                    verified = True

        verification_level = "none"
        if found_email:
            if verified and (mx_info is None or mx_info.get("has_mx")):
                verification_level = "verified_direct"
            elif mx_info and mx_info.get("has_mx"):
                verification_level = "unverified_mx_ok"
            else:
                verification_level = "unverified_no_mx"

        result = {
            "ok": bool(found_email),
            "email": found_email,
            "verified": verified,
            "verification_level": verification_level,
            "source_used": source_used,
            "usd_cost": round(total_usd, 6),
            "cache_hit": False,
            "mx": mx_info,
            "hunter_verify": hunter_verify_info,
            "profile": extra_profile,
            "attempts": attempts,
        }
        if found_email:
            self.storage.cache_put(
                cache_key=ck,
                namespace="email_enrich",
                provider=source_used or "waterfall",
                endpoint="v1",
                payload=result,
                ttl_days=int(self.limits.get("cache_ttl_email_days", 30)),
            )
        return result

    def company_enrich(self, *, domain: str, bypass_cache: bool = False) -> dict[str, Any]:
        """Enrich company firmographics via official Apollo Free API (consumes 1 Apollo credit, cached 30d)."""
        dom = normalize_domain(domain)
        if not dom:
            return {"ok": False, "error": "domain is required"}
        ck = make_cache_key("company_enrich", "apollo", "/organizations/enrich", {"domain": dom})
        if not bypass_cache:
            cached = self.storage.cache_get(ck)
            if cached:
                self.storage.record_usage(provider="cache", endpoint="company_enrich", target=dom, cache_hit=True)
                return {**cached, "cache_hit": True}

        usage = self.storage.get_spend_and_counts()
        cap = float(self.limits.get("apollo_monthly_credit_cap", 75.0))
        if usage["apollo_month_credits"] >= cap:
            return {"ok": False, "blocked": f"apollo_monthly_cap_reached ({usage['apollo_month_credits']}/{cap})"}

        res = self.apollo.organization_enrich(dom)
        self.storage.record_usage(
            provider="apollo",
            endpoint="/organizations/enrich",
            target=dom,
            status="ok" if res["ok"] else "error",
            http_status=res.get("http_status", 0),
            credits_used=float(res.get("credits_used") or 0.0),
        )
        out = {**res, "cache_hit": False}
        if res.get("ok"):
            self.storage.cache_put(
                cache_key=ck,
                namespace="company_enrich",
                provider="apollo",
                endpoint="/organizations/enrich",
                payload=out,
                ttl_days=int(self.limits.get("cache_ttl_people_days", 30)),
            )
        return out

    def social_intel(
        self,
        *,
        platform: str,
        action: str = "search",
        query: str = "",
        url: str = "",
        handle: str = "",
        subreddit: str = "",
        posted_within: str = "this-year",
        limit: int = 8,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Zero-cost whitelisted social intel via Monid sft/free/* (200/day free pool, maxCost=0 hard-locked)."""
        plat = str(platform or "").strip().lower()
        act = str(action or "search").strip().lower()
        ep = SOCIAL_ROUTE_MAP.get((plat, act))
        if not ep:
            supported = [f"{p}:{a}" for (p, a) in sorted(SOCIAL_ROUTE_MAP)]
            return {"ok": False, "error": f"Unsupported social action {plat}:{act}. Supported: {', '.join(supported)}"}

        body: dict[str, Any] = {}
        if query:
            body["query"] = query
        if url:
            body["url"] = url
        if handle:
            body["username" if plat == "tiktok" else "handle"] = handle
        if subreddit:
            body["subreddit"] = subreddit
        if act == "search" and plat == "reddit" and posted_within:
            body["postedWithin"] = posted_within
        if act in ("search", "subreddit", "comments", "videos"):
            body["limit"] = min(20, max(1, int(limit)))

        ck = make_cache_key("social_intel", "monid:sft", ep, body)
        if not bypass_cache:
            cached = self.storage.cache_get(ck)
            if cached:
                self.storage.record_usage(provider="cache", endpoint=ep, target=query or url or handle, cache_hit=True)
                return {**cached, "cache_hit": True}

        usage = self.storage.get_spend_and_counts()
        soc_cap = int(self.limits.get("monid_free_social_daily_cap", 200))
        if usage["monid_free_social_day"] >= soc_cap:
            return {"ok": False, "blocked": f"monid_free_social_daily_cap_reached ({usage['monid_free_social_day']}/{soc_cap})"}

        res = self.monid.run_endpoint("sft", ep, {"body": body}, allow_paid=False, tag=f"soc-{plat}-{act}")
        self.storage.record_usage(
            provider="monid:sft",
            endpoint=ep,
            target=query or url or handle or subreddit,
            status="ok" if res["ok"] else "error",
            http_status=res.get("provider_http") or res.get("http_status", 0),
            usd_cost=0.0,
        )
        out = {
            "ok": res["ok"],
            "platform": plat,
            "action": act,
            "endpoint": ep,
            "usd_cost": 0.0,
            "cache_hit": False,
            "output": res.get("output"),
            "error": res.get("error"),
        }
        if res["ok"]:
            self.storage.cache_put(
                cache_key=ck,
                namespace="social_intel",
                provider="monid:sft",
                endpoint=ep,
                payload=out,
                ttl_days=int(self.limits.get("cache_ttl_social_days", 3)),
            )
        return out

    def quota_status(self, *, live: bool = True) -> dict[str, Any]:
        """Report local ledger spend/counts plus live balances from Monid, Apollo Official, and Hunter."""
        local = self.storage.get_spend_and_counts()
        providers: dict[str, Any] = {
            "monid": {"configured": bool(self.monid.api_key), "key_masked": mask_secret(self.monid.api_key)},
            "apollo_official": {"configured": bool(self.apollo.api_key), "key_masked": mask_secret(self.apollo.api_key)},
            "hunter": {"configured": bool(self.hunter.api_key), "key_masked": mask_secret(self.hunter.api_key)},
        }
        alerts: list[str] = []
        if live:
            if self.monid.api_key:
                wb = self.monid.wallet_balance()
                providers["monid"]["live"] = wb
                if wb.get("ok") and wb.get("balance_usd") is not None and float(wb["balance_usd"]) < 0.20:
                    alerts.append(f"Monid wallet balance low: ${wb['balance_usd']}")
                elif not wb.get("ok"):
                    alerts.append(f"Monid balance check failed: {wb.get('error')}")
            if self.apollo.api_key:
                ac = self.apollo.credit_usage_stats()
                providers["apollo_official"]["live"] = ac
                if not ac.get("ok"):
                    alerts.append(f"Apollo official API check failed: {ac.get('error')}")
            if self.hunter.api_key:
                ha = self.hunter.account_info()
                providers["hunter"]["live"] = ha
                if not ha.get("ok"):
                    alerts.append(f"Hunter API check failed: {ha.get('error')}")
        return {
            "ok": True,
            "state_dir": str(self.state_dir),
            "local_ledger": local,
            "limits": self.limits,
            "providers": providers,
            "alerts": alerts,
        }
