"""Whitelisted HTTP provider adapters (Monid, Apollo Official, Hunter.io) and zero-cost MX verification."""
from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

MONID_API_BASE = "https://api.monid.ai"
APOLLO_API_BASE = "https://api.apollo.io"
HUNTER_API_BASE = "https://api.hunter.io/v2"

# Strict endpoint allowlist — prevents arbitrary high-cost endpoint discovery/execution.
MONID_ALLOWED_FREE_ENDPOINTS: dict[tuple[str, str], dict[str, Any]] = {
    ("apollo", "/mixed_people/api_search"): {"category": "people_search", "max_cost": 0.0, "timeout": 35},
    ("hunterio", "/multi-domain-search"): {"category": "people_search", "max_cost": 0.0, "timeout": 35},
    ("sft", "/free/linkedin/search"): {"category": "linkedin", "max_cost": 0.0, "timeout": 40},
    ("sft", "/free/linkedin/enrich"): {"category": "linkedin", "max_cost": 0.0, "timeout": 50},
    ("sft", "/free/people/enrich"): {"category": "people_enrich", "max_cost": 0.0, "timeout": 95, "min_interval_sec": 21.0},
    ("sft", "/free/people/search-by-description"): {"category": "linkedin", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/reddit/search"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/reddit/subreddit-posts"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/reddit/post"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/reddit/comments"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/tiktok/search"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/tiktok/profile"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/tiktok/videos"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/tiktok/comments"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/tiktok/transcript"): {"category": "social", "max_cost": 0.0, "timeout": 50},
    ("sft", "/free/youtube/search"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/youtube/video"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/youtube/comments"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/youtube/transcript"): {"category": "social", "max_cost": 0.0, "timeout": 50},
    ("sft", "/free/youtube/channel"): {"category": "social", "max_cost": 0.0, "timeout": 45},
    ("sft", "/free/x/search"): {"category": "social", "max_cost": 0.0, "timeout": 45},
}

MONID_ALLOWED_PAID_ENDPOINTS: dict[tuple[str, str], dict[str, Any]] = {
    ("apollo", "/people/match"): {"category": "paid_email_enrich", "default_max_cost": 0.03, "timeout": 45, "async_poll": True},
    ("dataforseo", "/google-shopping/product-info"): {"category": "paid_market", "default_max_cost": 0.01, "timeout": 45},
}


HttpFn = Callable[[str, str, dict[str, str], dict[str, Any] | None, int], tuple[int, Any]]


def default_http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    timeout: int = 35,
) -> tuple[int, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = {"User-Agent": "agent-contact-gateway/0.1", **headers}
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    req = Request(url, data=data, method=method.upper(), headers=hdrs)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return int(resp.status), json.loads(raw)
            except Exception:
                return int(resp.status), {"raw": raw}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return int(exc.code), body
    except (URLError, TimeoutError, OSError) as exc:
        return 0, {"error": str(exc)}


def _extract_monid_usd_cost(resp_body: dict[str, Any]) -> float:
    billing = resp_body.get("billing") if isinstance(resp_body, dict) else None
    if not isinstance(billing, dict):
        return 0.0
    rep = billing.get("reportedCost") or {}
    if not isinstance(rep, dict):
        return 0.0
    val = rep.get("value")
    unit = str(rep.get("unit") or "").upper()
    if val is None:
        return 0.0
    try:
        fval = float(val)
    except Exception:
        return 0.0
    if unit == "MICRO_DOLLAR":
        return round(fval / 1_000_000.0, 6)
    return round(fval, 6)


class MonidClient:
    """Whitelisted Monid REST client with maxCost guardrails, async 202 polling, and rate pacing."""

    def __init__(
        self,
        api_key: str,
        *,
        http_fn: HttpFn | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.api_key = str(api_key or "").strip()
        self.http_fn = http_fn or default_http_json
        self.sleep_fn = sleep_fn or time.sleep
        self._last_people_enrich_ts: float = 0.0

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def wallet_balance(self) -> dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "error": "MONID_API_KEY not configured"}
        st, body = self.http_fn("GET", f"{MONID_API_BASE}/v1/wallet/balance", self._headers(), None, 20)
        if st == 200 and isinstance(body, dict):
            bal = (body.get("balance") or {}).get("value")
            held = (body.get("held") or {}).get("value")
            return {"ok": True, "http_status": st, "balance_usd": bal, "held_usd": held, "raw": body}
        return {"ok": False, "http_status": st, "error": body}

    def run_endpoint(
        self,
        provider: str,
        endpoint: str,
        input_payload: dict[str, Any],
        *,
        allow_paid: bool = False,
        max_cost: float | None = None,
        tag: str = "cgate",
        timeout: int | None = None,
        poll_max_wait_sec: int = 25,
    ) -> dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "blocked": "missing_api_key", "error": "MONID_API_KEY not configured"}

        key = (provider.strip(), endpoint.strip())
        if key in MONID_ALLOWED_FREE_ENDPOINTS:
            spec = MONID_ALLOWED_FREE_ENDPOINTS[key]
            effective_max_cost = 0.0
        elif key in MONID_ALLOWED_PAID_ENDPOINTS:
            if not allow_paid:
                return {
                    "ok": False,
                    "blocked": "paid_disabled",
                    "error": f"Paid endpoint {provider}{endpoint} blocked; pass allow_paid=True explicitly.",
                }
            spec = MONID_ALLOWED_PAID_ENDPOINTS[key]
            cap = float(spec.get("default_max_cost", 0.03))
            effective_max_cost = min(float(max_cost), cap) if max_cost is not None else cap
        else:
            return {
                "ok": False,
                "blocked": "not_whitelisted",
                "error": f"Endpoint {provider}{endpoint} is not in agent-contact-gateway allowlist.",
            }

        # Hard safety lock: NEVER allow mobile phone reveal ($0.208 / +8 credits trap)
        if key == ("apollo", "/people/match"):
            qp = dict((input_payload or {}).get("queryParams") or {})
            qp.pop("reveal_phone_number", None)
            qp["reveal_phone_number"] = False
            input_payload = {**(input_payload or {}), "queryParams": qp}

        # Respect 3/min pacing for free people enrich
        min_int = float(spec.get("min_interval_sec") or 0.0)
        if min_int > 0 and self._last_people_enrich_ts > 0:
            elapsed = time.monotonic() - self._last_people_enrich_ts
            if elapsed < min_int:
                self.sleep_fn(min_int - elapsed)

        req_timeout = int(timeout or spec.get("timeout") or 45)
        body = {
            "provider": key[0],
            "endpoint": key[1],
            "maxCost": effective_max_cost,
            "input": input_payload,
            "tag": tag[:64],
        }
        st, data = self.http_fn("POST", f"{MONID_API_BASE}/v1/run", self._headers(), body, req_timeout)
        if min_int > 0:
            self._last_people_enrich_ts = time.monotonic()

        # Async HTTP 202 polling
        if st == 202 and isinstance(data, dict) and data.get("runId"):
            run_id = str(data["runId"])
            waited = 0.0
            interval = 2.0
            while waited < poll_max_wait_sec:
                self.sleep_fn(interval)
                waited += interval
                st_p, polled = self.http_fn("GET", f"{MONID_API_BASE}/v1/runs/{run_id}", self._headers(), None, 20)
                if st_p == 200 and isinstance(polled, dict):
                    r_status = str(polled.get("status") or "").upper()
                    if r_status in ("COMPLETED", "FAILED", "BLOCKED", "STOPPED", "TIMED_OUT"):
                        st = st_p
                        data = polled
                        break

        if not isinstance(data, dict):
            return {"ok": False, "http_status": st, "provider_http": 0, "usd_cost": 0.0, "output": None, "error": str(data)}

        run_status = str(data.get("status") or "").upper()
        p_http = int(((data.get("providerResponse") or {}).get("httpStatus")) or 0)
        usd_cost = _extract_monid_usd_cost(data)
        if effective_max_cost > 0 and usd_cost == 0.0 and st == 200 and run_status == "COMPLETED" and p_http == 200:
            # Estimate conservatively from price field if billing object omitted in poll response
            price_amt = ((data.get("price") or {}).get("amount") or {}).get("value")
            if price_amt is not None:
                try:
                    usd_cost = round(float(price_amt), 6)
                except Exception:
                    pass

        ok = st == 200 and run_status == "COMPLETED" and (p_http == 0 or 200 <= p_http < 300)
        return {
            "ok": ok,
            "http_status": st,
            "run_id": data.get("runId", ""),
            "run_status": run_status,
            "provider_http": p_http,
            "usd_cost": usd_cost,
            "output": data.get("output"),
            "error": None if ok else (data.get("message") or data.get("error") or f"status={run_status}, phttp={p_http}"),
        }


class ApolloOfficialClient:
    """Official Apollo.io REST API client (Free-plan supported telemetry + organization enrichment)."""

    def __init__(self, api_key: str, *, http_fn: HttpFn | None = None) -> None:
        self.api_key = str(api_key or "").strip()
        self.http_fn = http_fn or default_http_json

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
        }

    def credit_usage_stats(self) -> dict[str, Any]:
        """Free (0-credit) real-time check of official Apollo monthly credit balance."""
        if not self.api_key:
            return {"ok": False, "error": "APOLLO_API_KEY not configured"}
        st, body = self.http_fn("POST", f"{APOLLO_API_BASE}/api/v1/usage_stats/credit_usage_stats", self._headers(), {}, 20)
        if st == 200 and isinstance(body, dict):
            stats = body.get("credit_usage_stats") or {}
            lead = stats.get("lead_credit") or {}
            return {
                "ok": True,
                "http_status": st,
                "lead_credit_limit": lead.get("limit"),
                "lead_credit_consumed": lead.get("consumed"),
                "lead_credit_left_over": lead.get("left_over"),
                "raw": stats,
            }
        return {"ok": False, "http_status": st, "error": body}

    def organization_enrich(self, domain: str) -> dict[str, Any]:
        """Enrich company firmographics via official Apollo API (consumes 1 Apollo credit on hit)."""
        if not self.api_key:
            return {"ok": False, "error": "APOLLO_API_KEY not configured"}
        dom = str(domain or "").strip().lower().removeprefix("www.")
        qs = urlencode({"domain": dom})
        st, body = self.http_fn("GET", f"{APOLLO_API_BASE}/api/v1/organizations/enrich?{qs}", self._headers(), None, 25)
        if st == 200 and isinstance(body, dict) and isinstance(body.get("organization"), dict):
            org = body["organization"]
            return {
                "ok": True,
                "http_status": st,
                "credits_used": 1.0,
                "organization": {
                    "id": org.get("id") or "",
                    "name": org.get("name") or "",
                    "domain": org.get("primary_domain") or dom,
                    "website_url": org.get("website_url") or "",
                    "linkedin_url": org.get("linkedin_url") or "",
                    "facebook_url": org.get("facebook_url") or "",
                    "twitter_url": org.get("twitter_url") or "",
                    "phone": org.get("phone") or "",
                    "founded_year": org.get("founded_year"),
                    "estimated_num_employees": org.get("estimated_num_employees"),
                    "industry": org.get("industry") or "",
                    "city": org.get("city") or "",
                    "country": org.get("country") or "",
                },
            }
        return {"ok": False, "http_status": st, "credits_used": 0.0, "error": body}


class HunterClient:
    """Official Hunter.io REST API client (50 free credits/month)."""

    def __init__(self, api_key: str, *, http_fn: HttpFn | None = None) -> None:
        self.api_key = str(api_key or "").strip()
        self.http_fn = http_fn or default_http_json

    def _get(self, endpoint: str, params: dict[str, Any]) -> tuple[int, Any]:
        q = {**params, "api_key": self.api_key}
        url = f"{HUNTER_API_BASE}/{endpoint.lstrip('/')}?{urlencode(q)}"
        return self.http_fn("GET", url, {}, None, 20)

    def account_info(self) -> dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "error": "HUNTER_API_KEY not configured"}
        st, body = self._get("account", {})
        if st == 200 and isinstance(body, dict) and isinstance(body.get("data"), dict):
            d = body["data"]
            reqs = d.get("requests") or {}
            credits = reqs.get("credits") or {}
            return {
                "ok": True,
                "http_status": st,
                "plan_name": d.get("plan_name") or "",
                "reset_date": d.get("reset_date") or "",
                "credits_used": credits.get("used"),
                "credits_available": credits.get("available"),
                "requests": reqs,
            }
        return {"ok": False, "http_status": st, "error": body}

    def email_finder(self, domain: str, first_name: str, last_name: str) -> dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "error": "HUNTER_API_KEY not configured"}
        st, body = self._get(
            "email-finder",
            {"domain": domain.strip().lower(), "first_name": first_name.strip(), "last_name": last_name.strip()},
        )
        if st == 200 and isinstance(body, dict) and isinstance(body.get("data"), dict):
            d = body["data"]
            em = str(d.get("email") or "").strip().lower()
            return {
                "ok": bool(em),
                "http_status": st,
                "email": em,
                "score": int(d.get("score") or 0),
                "position": d.get("position") or "",
                "verification": d.get("verification") or {},
                "credits_used": 1.0 if em else 0.0,
            }
        return {"ok": False, "http_status": st, "credits_used": 0.0, "error": body}

    def email_verifier(self, email: str) -> dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "error": "HUNTER_API_KEY not configured"}
        em = str(email or "").strip().lower()
        st, body = self._get("email-verifier", {"email": em})
        if st == 200 and isinstance(body, dict) and isinstance(body.get("data"), dict):
            d = body["data"]
            return {
                "ok": True,
                "http_status": st,
                "email": em,
                "status": d.get("status") or "",
                "result": d.get("result") or "",
                "score": int(d.get("score") or 0),
                "accept_all": bool(d.get("accept_all")),
                "mx_records": bool(d.get("mx_records")),
                "smtp_check": bool(d.get("smtp_check")),
                "credits_used": 0.5,
            }
        return {"ok": False, "http_status": st, "credits_used": 0.0, "error": body}


def verify_mx_dns(email_or_domain: str, *, timeout: int = 8) -> dict[str, Any]:
    """Zero-cost DNS MX record check via nslookup (cross-platform without extra DNS packages)."""
    raw = str(email_or_domain or "").strip().lower()
    dom = raw.split("@", 1)[1] if "@" in raw else raw
    dom = dom.removeprefix("www.").strip("/")
    if not dom or "." not in dom:
        return {"ok": False, "domain": dom, "has_mx": False, "records": [], "mx_provider": "unknown"}
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(["nslookup", "-type=mx", dom], **kwargs)
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if "mail exchanger" in ln.lower()]
    except Exception as exc:
        return {"ok": False, "domain": dom, "has_mx": False, "records": [], "mx_provider": "unknown", "error": str(exc)}
    blob = " ".join(lines).lower()
    mx_prov = "other"
    if "google.com" in blob or "googlemail.com" in blob:
        mx_prov = "google_workspace"
    elif "outlook.com" in blob or "protection.outlook" in blob:
        mx_prov = "microsoft_365"
    elif "mimecast" in blob:
        mx_prov = "mimecast"
    elif "zoho" in blob:
        mx_prov = "zoho"
    elif not lines:
        mx_prov = "none"
    return {"ok": True, "domain": dom, "has_mx": len(lines) > 0, "records": lines[:5], "mx_provider": mx_prov}
