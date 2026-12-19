"""Idempotency-Key support for unsafe, side-effectful POSTs.

A client may send ``Idempotency-Key: <uuid>`` on ``POST /containers`` and
``POST /runs``; a retry with the same key (same key owner) returns the cached
response instead of creating a second resource. Backed by Django's cache (Redis
in prod, locmem in tests), TTL is short — this guards retries, not long-term
dedup.
"""

from __future__ import annotations

from django.core.cache import cache

from .errors import APIError

_TTL_SECONDS = 120


def _cache_key(api_key, namespace: str, idem_key: str) -> str:
    owner = getattr(api_key, "pk", "anon")
    return f"platform_idem:{owner}:{namespace}:{idem_key}"


def lookup(request, namespace: str):
    """Return ``(cache_key, cached_or_None)``. ``cache_key`` is None if no header."""
    idem_key = request.headers.get("Idempotency-Key")
    if not idem_key:
        return None, None
    ck = _cache_key(getattr(request, "auth", None), namespace, idem_key)
    value = cache.get(ck)
    if value and value.get("pending"):
        raise APIError("conflict", "Request in progress or awaiting confirmation")
    return ck, value


def claim(key: str | None, timeout: int = 300) -> None:
    """Reserve only a validated request. A lost reply must not cause an immediate replay."""
    if key and not cache.add(key, {"pending": True}, timeout):
        raise APIError("conflict", "Request already submitted")


def release(key: str | None) -> None:
    if key:
        cache.delete(key)


def store(cache_key: str | None, status_code: int, data) -> None:
    if cache_key is None:
        return
    cache.set(cache_key, {"status": status_code, "data": data}, _TTL_SECONDS)
