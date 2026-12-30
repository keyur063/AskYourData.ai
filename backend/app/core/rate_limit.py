"""
Lightweight, bounded, thread-safe in-memory rate limiting (P0-8).

Designed for the initial single-instance deployment (no Redis or external
infrastructure).

Single-process limitations:
  - Counters live in Python process memory and are NOT shared across multiple
    worker processes or replicas. Run with a single uvicorn worker until a
    shared store (e.g. Redis) or edge gateway rate limiter is introduced.
  - Counters reset on process restart.

Trusted-proxy IP resolution:
  - By default (`TRUSTED_PROXY_CIDRS` empty), forwarded headers such as
    `X-Forwarded-For` and `X-Real-IP` are NEVER trusted; the direct TCP peer
    IP (`request.client.host`) is always used.
  - Only when `TRUSTED_PROXY_CIDRS` explicitly lists trusted reverse-proxy
    IPs/CIDRs AND the direct peer IP belongs to one of those networks will
    `X-Forwarded-For` be parsed right-to-left (stripping trusted proxy hops).
"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import ipaddress
import math
import threading
import time
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_SWEEP_INTERVAL = 128


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of a single rate-limit evaluation."""

    allowed: bool
    retry_after_seconds: int
    remaining: int
    limit: int


class BoundedInMemoryRateLimiter:
    """Thread-safe sliding-window in-memory rate limiter with bounded memory.

    Memory bounds:
      - Stores at most `max_buckets` active `(scope, subject)` keys in an
        LRU `OrderedDict`.
      - Each bucket stores at most `limit` float monotonic timestamps.
      - Expired timestamps are pruned on every access; expired buckets are
        swept periodically and before any capacity eviction.
    """

    def __init__(
        self,
        *,
        max_buckets: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._explicit_max_buckets = max_buckets
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (deque[timestamps], window_seconds)
        self._buckets: OrderedDict[tuple[str, str], tuple[deque[float], int]] = OrderedDict()
        self._ops_since_sweep = 0

    @property
    def max_buckets(self) -> int:
        if self._explicit_max_buckets is not None:
            return self._explicit_max_buckets
        return max(100, int(settings.rate_limit_max_buckets))

    @property
    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def reset(self) -> None:
        """Clear all rate-limit buckets (for tests)."""
        with self._lock:
            self._buckets.clear()
            self._ops_since_sweep = 0

    def _sweep_expired_locked(self, now: float) -> None:
        expired_keys: list[tuple[str, str]] = []
        for key, (dq, window) in self._buckets.items():
            while dq and (now - dq[0]) >= window:
                dq.popleft()
            if not dq:
                expired_keys.append(key)
        for key in expired_keys:
            del self._buckets[key]
        self._ops_since_sweep = 0

    def _prune_bucket_locked(self, dq: deque[float], now: float, window_seconds: int) -> None:
        while dq and (now - dq[0]) >= window_seconds:
            dq.popleft()

    def is_limited(
        self,
        scope: str,
        subject: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        """Check whether `(scope, subject)` is currently over limit WITHOUT recording a hit."""
        now = self._clock()
        key = (scope, subject)
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                return RateLimitDecision(
                    allowed=True,
                    retry_after_seconds=0,
                    remaining=limit,
                    limit=limit,
                )
            dq, _ = entry
            self._prune_bucket_locked(dq, now, window_seconds)
            if not dq:
                del self._buckets[key]
                return RateLimitDecision(
                    allowed=True,
                    retry_after_seconds=0,
                    remaining=limit,
                    limit=limit,
                )
            if len(dq) >= limit:
                retry_after = max(1, math.ceil(window_seconds - (now - dq[0])))
                return RateLimitDecision(
                    allowed=False,
                    retry_after_seconds=retry_after,
                    remaining=0,
                    limit=limit,
                )
            return RateLimitDecision(
                allowed=True,
                retry_after_seconds=0,
                remaining=max(0, limit - len(dq)),
                limit=limit,
            )

    def check_and_record(
        self,
        scope: str,
        subject: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        """Atomically evaluate and record a hit if within limit."""
        now = self._clock()
        key = (scope, subject)
        cap = self.max_buckets

        with self._lock:
            self._ops_since_sweep += 1
            if self._ops_since_sweep >= _SWEEP_INTERVAL:
                self._sweep_expired_locked(now)

            entry = self._buckets.get(key)
            if entry is not None:
                dq, _ = entry
                self._prune_bucket_locked(dq, now, window_seconds)
                if not dq:
                    del self._buckets[key]
                    entry = None

            if entry is None:
                if len(self._buckets) >= cap:
                    self._sweep_expired_locked(now)
                while len(self._buckets) >= cap:
                    self._buckets.popitem(last=False)
                dq = deque()
                self._buckets[key] = (dq, window_seconds)
            else:
                dq, _ = entry
                self._buckets[key] = (dq, window_seconds)
                self._buckets.move_to_end(key)

            if len(dq) >= limit:
                retry_after = max(1, math.ceil(window_seconds - (now - dq[0])))
                return RateLimitDecision(
                    allowed=False,
                    retry_after_seconds=retry_after,
                    remaining=0,
                    limit=limit,
                )

            dq.append(now)
            return RateLimitDecision(
                allowed=True,
                retry_after_seconds=0,
                remaining=max(0, limit - len(dq)),
                limit=limit,
            )


def _parse_trusted_networks(
    trusted_proxy_cidrs: str | Sequence[str] | None,
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    if not trusted_proxy_cidrs:
        return []
    raw_items = (
        trusted_proxy_cidrs.split(",")
        if isinstance(trusted_proxy_cidrs, str)
        else list(trusted_proxy_cidrs)
    )
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw_items:
        token = item.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_CIDRS entry.")
    return networks


def _parse_ip(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw or not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_trusted_proxy(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
    networks: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    if ip_obj is None or not networks:
        return False
    return any(ip_obj in net for net in networks)


def extract_client_ip(
    request: Request,
    *,
    trusted_proxy_cidrs: str | Sequence[str] | None = None,
) -> str:
    """Resolve the client IP safely without trusting arbitrary forwarded headers.

    When `trusted_proxy_cidrs` is empty (default), returns the direct peer IP
    (`request.client.host`) verbatim and ignores `X-Forwarded-For` / `X-Real-IP`.

    When `trusted_proxy_cidrs` is configured AND the direct peer IP is in a
    trusted proxy CIDR, walks `X-Forwarded-For` right-to-left skipping trusted
    proxy hops and returns the first valid untrusted IP.
    """
    peer_host = request.client.host if request.client and request.client.host else "unknown"
    peer_port = request.client.port if request.client is not None else None
    cidr_spec = (
        settings.trusted_proxy_cidrs
        if trusted_proxy_cidrs is None
        else trusted_proxy_cidrs
    )
    trusted_nets = _parse_trusted_networks(cidr_spec)
    if not trusted_nets:
        # Fail-closed guard: Uvicorn enables ProxyHeadersMiddleware by default
        # (trusted_hosts="127.0.0.1"), which rewrites scope["client"] to
        # (xff_host, 0) before FastAPI runs. Real TCP sockets never use port 0.
        # If an upstream proxy-header middleware rewrote scope["client"] from
        # X-Forwarded-For while TRUSTED_PROXY_CIDRS is empty, collapse to a
        # shared fallback key so rotating X-Forwarded-For cannot bypass limits.
        if isinstance(peer_port, int) and peer_port == 0 and peer_host != "unknown":
            xff_raw = request.headers.get("x-forwarded-for")
            if xff_raw:
                peer_ip_parsed = _parse_ip(peer_host)
                xff_hops = [part.strip() for part in xff_raw.split(",") if part.strip()]
                matched_xff = any(
                    hop == peer_host
                    or (peer_ip_parsed is not None and _parse_ip(hop) == peer_ip_parsed)
                    for hop in xff_hops
                )
                if matched_xff:
                    logger.warning(
                        "Detected upstream proxy-header rewrite of client address "
                        "(port=0) while TRUSTED_PROXY_CIDRS is empty; start Uvicorn "
                        "with --no-proxy-headers so peer IP enforcement is authoritative."
                    )
                    return "proxy-rewritten-client"
        return peer_host

    peer_ip = _parse_ip(peer_host)
    if not _is_trusted_proxy(peer_ip, trusted_nets):
        return peer_host

    xff = request.headers.get("x-forwarded-for")
    if not xff:
        return peer_host

    # Walk right-to-left: the rightmost entry was appended by the trusted proxy
    # closest to our server. Strip consecutive trusted proxy hops to obtain
    # the real client IP while preventing left-side client spoofing.
    hops = [part.strip() for part in xff.split(",") if part.strip()]
    for hop in reversed(hops):
        hop_ip = _parse_ip(hop)
        if hop_ip is None:
            return peer_host
        if not _is_trusted_proxy(hop_ip, trusted_nets):
            return str(hop_ip)

    return peer_host


def _raise_429(retry_after_seconds: int, detail: str) -> None:
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(max(1, int(retry_after_seconds)))},
    )


# Single process-wide rate limiter instance.
rate_limiter = BoundedInMemoryRateLimiter()


def enforce_user_limit(scope: str, user_id: str, limit: int) -> None:
    """Enforce a per-authenticated-user rate limit for the given scope."""
    if not settings.rate_limit_enabled:
        return
    decision = rate_limiter.check_and_record(
        scope,
        user_id,
        limit=limit,
        window_seconds=settings.rate_limit_window_seconds,
    )
    if not decision.allowed:
        logger.warning(
            "Rate limit exceeded scope=%s user_id=%s retry_after=%ds",
            scope, user_id, decision.retry_after_seconds,
        )
        _raise_429(
            decision.retry_after_seconds,
            "Too many requests. Please wait before retrying.",
        )


def check_auth_ip_rate_limit(request: Request) -> str:
    """Check if the client IP is already blocked by pre-auth / invalid-auth rate limiting.

    Returns the resolved client IP for subsequent failure recording.
    Raises HTTP 429 with Retry-After before hitting Supabase Auth if blocked.
    """
    client_ip = extract_client_ip(request)
    if not settings.rate_limit_enabled:
        return client_ip
    decision = rate_limiter.is_limited(
        "auth_fail",
        client_ip,
        limit=settings.rate_limit_auth_failures_per_minute,
        window_seconds=settings.rate_limit_window_seconds,
    )
    if not decision.allowed:
        logger.warning(
            "Auth rate limit exceeded client_ip=%s retry_after=%ds",
            client_ip, decision.retry_after_seconds,
        )
        _raise_429(
            decision.retry_after_seconds,
            "Too many authentication attempts. Please wait before retrying.",
        )
    return client_ip


def record_auth_failure(client_ip: str) -> None:
    """Record a missing or invalid authentication attempt for `client_ip`.

    Raises HTTP 429 with Retry-After if the IP has now exceeded the limit.
    """
    if not settings.rate_limit_enabled:
        return
    decision = rate_limiter.check_and_record(
        "auth_fail",
        client_ip,
        limit=settings.rate_limit_auth_failures_per_minute,
        window_seconds=settings.rate_limit_window_seconds,
    )
    if not decision.allowed:
        logger.warning(
            "Auth rate limit exceeded client_ip=%s retry_after=%ds",
            client_ip, decision.retry_after_seconds,
        )
        _raise_429(
            decision.retry_after_seconds,
            "Too many authentication attempts. Please wait before retrying.",
        )
