"""Zero-token query feature extraction, canonicalization, and URL validity checking."""
from __future__ import annotations

from dataclasses import dataclass
import re
import urllib.parse

_SITE_OP_RE = re.compile(r"\bsite:([^\s\)\"']+)", re.I)
_FILETYPE_OP_RE = re.compile(r"\b(?:filetype|ext):([a-z0-9]{2,8})\b", re.I)
_BOOL_OR_RE = re.compile(r"\bOR\b")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CN_SUPPLY_RE = re.compile(r"(?:1688\.com|源头工厂|厂家直销|批发|代加工|阿里巴巴)", re.I)

VALID_INTENTS = frozenset({"general", "google_serp", "lookalike", "company_verify", "zh_supply", "it_docs", "science", "news"})
VALID_PROFILES = frozenset({"fast", "balanced", "deep"})


@dataclass(frozen=True)
class QueryFeatures:
    raw: str
    normalized: str
    intent: str
    intent_warning: str
    market: str
    site_targets: tuple[str, ...]
    filetypes: tuple[str, ...]
    has_complex_boolean: bool
    has_cjk: bool
    is_cn_supply: bool

    @property
    def is_dork(self) -> bool:
        return bool(self.site_targets or self.filetypes or self.has_complex_boolean)


def normalize_search_query(query: str) -> str:
    """Canonicalize whitespace so semantically identical queries share cache hits."""
    return re.sub(r"\s+", " ", str(query or "").strip())


def analyze_query(query: str, *, intent: str = "general", market: str = "") -> QueryFeatures:
    """Extract deterministic 0-token query capabilities & operator constraints."""
    raw = str(query or "").strip()
    norm = normalize_search_query(raw)
    raw_intent = str(intent or "general").strip().lower()
    warning = ""
    effective_intent = raw_intent
    if raw_intent not in VALID_INTENTS:
        warning = f"unknown_intent:{raw_intent}->general"
        effective_intent = "general"

    sites = tuple(dict.fromkeys(m.group(1).strip().lower().rstrip("/") for m in _SITE_OP_RE.finditer(norm) if m.group(1).strip()))
    ftypes = tuple(dict.fromkeys(m.group(1).strip().lower() for m in _FILETYPE_OP_RE.finditer(norm) if m.group(1).strip()))
    or_count = len(_BOOL_OR_RE.findall(norm))
    has_parens = "(" in norm and ")" in norm
    has_complex_bool = (or_count >= 2) or (or_count >= 1 and has_parens)
    has_cjk = bool(_CJK_RE.search(norm))
    is_cn_supply = bool(_CN_SUPPLY_RE.search(norm)) or any("1688.com" in s for s in sites)
    safe_market = str(market or "").strip().upper()
    if safe_market == "ANY":
        safe_market = ""

    return QueryFeatures(
        raw=raw,
        normalized=norm,
        intent=effective_intent,
        intent_warning=warning,
        market=safe_market,
        site_targets=sites,
        filetypes=ftypes,
        has_complex_boolean=has_complex_bool,
        has_cjk=has_cjk,
        is_cn_supply=is_cn_supply,
    )


def is_valid_result_url(url: str) -> bool:
    """Reject empty-host, broken Google obfuscated redirects (http:///url?opi=...), or non-HTTP links."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or "." not in host:
        return False
    if host.startswith(".") or host.endswith(".") or " " in host:
        return False
    return True
