"""Errors, one class per thing the caller can act on, built from the API's
error envelope: {"error": {"code", "message", "docs_url", "request_id",
"plan", "resets_at", "upgrade_url", "block_reason_code"}}."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


class SkewtapeError(Exception):
    """An error from the API or from this client. str(err) is the API's own
    sentence; the fields carry what the envelope said."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        docs_url: str | None = None,
        request_id: str | None = None,
        plan: str | None = None,
        resets_at: str | None = None,
        upgrade_url: str | None = None,
        block_reason_code: str | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.docs_url = docs_url
        self.request_id = request_id
        self.plan = plan
        self.resets_at = resets_at
        self.upgrade_url = upgrade_url
        self.block_reason_code = block_reason_code
        self.retry_after = retry_after

    def __str__(self) -> str:
        parts = [self.message]
        if self.code:
            parts.append(f"[{self.code}]")
        if self.request_id:
            parts.append(f"(request {self.request_id})")
        return " ".join(parts)


class ConfigurationError(SkewtapeError):
    """The client cannot be built: no API key, or a bad argument."""


class InvalidRequestError(SkewtapeError):
    """400 invalid_request: a parameter the API refuses."""


class AuthenticationError(SkewtapeError):
    """401 unauthorized: no valid API key; or 429 lookup_rate_limited: too
    many invalid keys from this address, never retried, since the fix is the
    key."""


class ForbiddenPlanError(SkewtapeError):
    """403 forbidden_plan: the request needs another plan; .plan names it."""


class BlockedError(SkewtapeError):
    """403 blocked: the data policy withholds this venue's data for the
    request; .block_reason_code says why."""


class NotFoundError(SkewtapeError):
    """404 not_found."""


class RateLimitError(SkewtapeError):
    """429 rate_limited after the retries; .retry_after is the server's
    Retry-After in seconds when it sent one."""


class QuotaExceededError(SkewtapeError):
    """429 quota_exceeded: the plan's monthly quota; .resets_at says when."""


class ServerError(SkewtapeError):
    """5xx: the API failed; retry later, quoting .request_id to support."""


_BY_CODE: dict[str, type[SkewtapeError]] = {
    "invalid_request": InvalidRequestError,
    "unauthorized": AuthenticationError,
    "lookup_rate_limited": AuthenticationError,
    "forbidden_plan": ForbiddenPlanError,
    "blocked": BlockedError,
    "not_found": NotFoundError,
    "rate_limited": RateLimitError,
    "quota_exceeded": QuotaExceededError,
}


def retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """The Retry-After header as seconds, when it is a number."""
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return None


def error_from_response(status: int, headers: Mapping[str, str], content: bytes) -> SkewtapeError:
    """The error for a non-2xx response: the envelope's code chooses the class,
    the status decides when the body is not an envelope."""
    body: dict[str, Any] = {}
    try:
        parsed = json.loads(content or b"{}")
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            body = parsed["error"]
    except ValueError:
        body = {}
    code = body.get("code") if isinstance(body.get("code"), str) else None
    message = body.get("message") if isinstance(body.get("message"), str) else None
    if not message:
        message = f"HTTP {status}" + (f" {code}" if code else "")
    cls: type[SkewtapeError] | None = _BY_CODE.get(code or "")
    if cls is None:
        if status == 400:
            cls = InvalidRequestError
        elif status == 401:
            cls = AuthenticationError
        elif status == 404:
            cls = NotFoundError
        elif status == 429:
            cls = RateLimitError
        elif status >= 500:
            cls = ServerError
        else:
            cls = SkewtapeError
    return cls(
        message,
        status=status,
        code=code,
        docs_url=body.get("docs_url"),
        request_id=body.get("request_id") or headers.get("X-Request-Id") or headers.get("x-request-id"),
        plan=body.get("plan"),
        resets_at=body.get("resets_at"),
        upgrade_url=body.get("upgrade_url"),
        block_reason_code=body.get("block_reason_code"),
        retry_after=retry_after_seconds(headers),
    )
