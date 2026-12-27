"""6-class precision error taxonomy for provider failover and linked circuit breaking."""

from __future__ import annotations

import re
from dataclasses import dataclass

SCHEMA_MISMATCH = "SCHEMA_MISMATCH"
BALANCE_EXHAUSTED = "BALANCE_EXHAUSTED"
AUTH_OR_GROUP = "AUTH_OR_GROUP"
CONTENT_POLICY = "CONTENT_POLICY"
RATE_LIMIT = "RATE_LIMIT"
TRANSIENT = "TRANSIENT"


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, http_status: int | None = None, error_class: str | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.error_class = error_class


@dataclass(frozen=True)
class ErrorPolicy:
    error_class: str
    cooldown_minutes: int
    link_key_group: bool  # If True, mark all channels sharing (relay_id, api_key_env)
    new_status: str | None
    mark_cap_broken: bool
    retry_same_once: bool
    cool_channel: bool


def _extract_http_status(msg: str, explicit: int | None) -> int | None:
    if explicit is not None:
        return explicit
    m = re.search(r"\bHTTP\s+(\d{3})\b", msg)
    return int(m.group(1)) if m else None


def classify_error(exc_or_msg: Exception | str, *, http_status: int | None = None) -> ErrorPolicy:
    if isinstance(exc_or_msg, ProviderError) and exc_or_msg.error_class:
        return policy_for_class(exc_or_msg.error_class)
    msg = str(exc_or_msg)
    low = msg.lower()
    status = _extract_http_status(
        msg,
        http_status if http_status is not None else getattr(exc_or_msg, "http_status", None),
    )

    # 1. Content safety rejection — NEVER cool a healthy channel!
    if any(k in low for k in (
        "content_policy", "safety", "moderation", "nsfw", "prohibited content",
        "blocked by safety", "inappropriate content", "内容安全", "违规内容",
    )):
        return policy_for_class(CONTENT_POLICY)

    # 2. Balance / credit exhaustion (402, 403 insufficient balance, 429 credits exhausted)
    if status == 402 or any(k in low for k in (
        "insufficient_balance", "insufficient account balance", "credits exhausted",
        "quota exceeded", "payment required", "out of credits", "余额不足", "欠费", "额度不足",
    )):
        return policy_for_class(BALANCE_EXHAUSTED)

    # 3. Auth / deleted group (401, 403 group deleted / invalid api key)
    if status == 401 or any(k in low for k in (
        "group_deleted", "invalid api key", "invalid_api_key", "unauthorized",
        "authentication failed", "permission_denied", "token expired",
    )):
        return policy_for_class(AUTH_OR_GROUP)

    # 4. Schema / dialect mismatch (HTTP 400 / invalid_request_error / unsupported field)
    if status == 400 or any(k in low for k in (
        "invalid_request_error", "is not supported", "unknown field", "unrecognized parameter",
        "missing required parameter", "unsupported model", "use reference_image_urls",
    )):
        return policy_for_class(SCHEMA_MISMATCH)

    # 5. Rate limit / RPM / concurrency (429 without credit exhaustion)
    if status == 429 or any(k in low for k in ("rate limit", "too many requests", "rpm limit", "concurrency")):
        return policy_for_class(RATE_LIMIT)

    # 6. Transient network / 5xx / timeout
    return policy_for_class(TRANSIENT)


def policy_for_class(error_class: str) -> ErrorPolicy:
    table: dict[str, ErrorPolicy] = {
        SCHEMA_MISMATCH: ErrorPolicy(
            error_class=SCHEMA_MISMATCH, cooldown_minutes=0, link_key_group=False,
            new_status=None, mark_cap_broken=True, retry_same_once=False, cool_channel=False,
        ),
        BALANCE_EXHAUSTED: ErrorPolicy(
            error_class=BALANCE_EXHAUSTED, cooldown_minutes=720, link_key_group=True,
            new_status="depleted", mark_cap_broken=False, retry_same_once=False, cool_channel=True,
        ),
        AUTH_OR_GROUP: ErrorPolicy(
            error_class=AUTH_OR_GROUP, cooldown_minutes=1440, link_key_group=True,
            new_status="broken", mark_cap_broken=False, retry_same_once=False, cool_channel=True,
        ),
        CONTENT_POLICY: ErrorPolicy(
            error_class=CONTENT_POLICY, cooldown_minutes=0, link_key_group=False,
            new_status=None, mark_cap_broken=False, retry_same_once=False, cool_channel=False,
        ),
        RATE_LIMIT: ErrorPolicy(
            error_class=RATE_LIMIT, cooldown_minutes=3, link_key_group=False,
            new_status=None, mark_cap_broken=False, retry_same_once=False, cool_channel=True,
        ),
        TRANSIENT: ErrorPolicy(
            error_class=TRANSIENT, cooldown_minutes=10, link_key_group=False,
            new_status=None, mark_cap_broken=False, retry_same_once=True, cool_channel=True,
        ),
    }
    return table.get(error_class, table[TRANSIENT])
