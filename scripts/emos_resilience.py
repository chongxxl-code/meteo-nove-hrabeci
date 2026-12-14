"""Bounded read-only EMOS retries. Public errors never contain provider payloads."""
from __future__ import annotations

import json
import math
import random
import socket
import time
import urllib.error
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


class EmosError(RuntimeError):
    def __init__(self, category, *, retryable=False, retry_after=None):
        self.category = category
        self.retryable = retryable
        self.retry_after = retry_after
        super().__init__(category)


AUTH_CODES = {"USER_SESSION_INVALID", "USER_SESSION_EXPIRED", "SESSION_INVALID",
              "SESSION_EXPIRED", "USER_NOT_LOGIN", "PERMISSION_DENIED",
              "USER_PASSWD_ERROR", "USER_PASSWORD_ERROR", "SIGN_INVALID"}
TRANSIENT_CODES = {"SYSTEM_ERROR", "SYSTEM_BUSY", "SERVER_ERROR", "TOO_MANY_REQUESTS"}


def checked(response):
    if not isinstance(response, dict) or type(response.get("success")) is not bool:
        raise EmosError("invalid_response")
    if response["success"]:
        return response
    code = str(response.get("errorCode") or response.get("code") or "").upper()
    if code == "USER_SESSION_LIMIT":
        raise EmosError("session_limit")
    if code in AUTH_CODES or any(x in code for x in ("AUTH", "TOKEN_EXPIRED", "LOGIN", "PASSWORD", "PASSWD")):
        raise EmosError("authorization")
    if code in TRANSIENT_CODES:
        raise EmosError("provider_transient", retryable=True)
    # Unknown errors are terminal for this attempt; never publish free-form messages.
    raise EmosError("provider_rejected")


def retry_after_seconds(value, now=None):
    if not value:
        return None
    try:
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except (ValueError, TypeError):
        try:
            stamp = parsedate_to_datetime(str(value))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return max(0.0, (stamp - (now or datetime.now(timezone.utc))).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None


def classify_exception(exc):
    if isinstance(exc, EmosError):
        return exc
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return EmosError("authorization")
        if exc.code == 429 or 500 <= exc.code <= 599:
            return EmosError("rate_limited" if exc.code == 429 else "http_server",
                             retryable=True, retry_after=retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None))
        return EmosError("http_rejected")
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return EmosError("timeout", retryable=True)
    if isinstance(exc, urllib.error.URLError):
        return EmosError("timeout" if isinstance(exc.reason, (TimeoutError, socket.timeout)) else "network", retryable=True)
    if isinstance(exc, (ConnectionError, OSError)):
        return EmosError("network", retryable=True)
    if isinstance(exc, (json.JSONDecodeError, UnicodeError, KeyError, TypeError, ValueError, AttributeError)):
        return EmosError("invalid_response")
    return EmosError("internal")


def read_with_retry(operation, *, attempts=3, budget_seconds=90, sleep=None, jitter=None):
    """Only repeat reads. Long Retry-After is deferred to a later poll, never shortened."""
    sleep = sleep or time.sleep
    jitter = jitter or random.uniform
    started = time.monotonic()
    slept = 0.0
    for attempt in range(attempts):
        try:
            return checked(operation())
        except Exception as exc:
            err = classify_exception(exc)
            if not err.retryable or attempt == attempts - 1:
                raise err from None
            delay = max((2 ** attempt) * 2 + jitter(0, 1), err.retry_after or 0)
            # Include elapsed network time as well as requested waits (also testable with mocked sleep).
            if max(time.monotonic() - started, slept) + delay > budget_seconds:
                raise err from None
            sleep(delay)
            slept += delay
    raise EmosError("internal")
