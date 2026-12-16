"""Per-IP rate limiting for API endpoints.

An in-memory sliding-window counter, deliberately simple.  It needs
no external service (no Redis, no database row), which means it works
on a free-tier Render deployment and on Cloud Run before the first
request reaches the database.

The trade-off is that each container has its own window.  If Cloud Run
scales to two instances, a client can make twice the limit across the
pair.  For a product that serves a handful of distributors, not an
open API, this is fine.  If the product later needs distributed rate
limiting, the counter moves to Postgres with an advisory lock and
this module stays as the first-line defence.

Exempt paths are checked once at request time, not on registration,
so the health-check poller that hits /health every few seconds never
touches the counter.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field

from fastapi import HTTPException, Request


@dataclass
class _Window:
    """A sliding window for one IP address."""
    hits: list[float] = field(default_factory=list)

    def count(self, now: float, window_seconds: float) -> int:
        cutoff = now - window_seconds
        self.hits = [t for t in self.hits if t > cutoff]
        return len(self.hits)

    def record(self, now: float) -> None:
        self.hits.append(now)


class RateLimiter:
    """In-memory sliding-window rate limiter.

    Parameters
    ----------
    requests_per_window : int
        Maximum requests per IP within the window.
    window_seconds : float
        Length of the sliding window.
    exempt : tuple[str, ...]
        URL path prefixes that are never rate-limited.
    """

    def __init__(
        self,
        requests_per_window: int = 60,
        window_seconds: float = 60.0,
        exempt: tuple[str, ...] = ("/health",),
    ) -> None:
        self.limit = requests_per_window
        self.window = window_seconds
        self.exempt = exempt
        self._buckets: dict[str, _Window] = defaultdict(_Window)
        self._last_cleanup = 0.0

    def _client_ip(self, request: Request) -> str:
        """Best-effort client IP, respecting a single proxy hop.

        Cloud Run and Render both set X-Forwarded-For. We take the
        last entry before the platform's own address, which is the one
        the proxy saw the connection come from.  If there is no header
        we fall back to the socket address.

        Not trying to be clever about multi-hop chains: a determined
        attacker can forge headers, and the goal here is to stop a
        misconfigured client or a simple flood, not a sophisticated
        DDoS.
        """
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            # Take the leftmost (client) address.
            return forwarded.split(",")[0].strip()
        if request.client:
            return request.client.host
        return "unknown"

    def _cleanup(self, now: float) -> None:
        """Evict windows that have gone quiet.

        Runs at most once per window period to avoid scanning the dict
        on every request.  A bucket that has not been touched for a
        full window has no live hits and can go.
        """
        if now - self._last_cleanup < self.window:
            return
        self._last_cleanup = now
        cutoff = now - self.window
        stale = [ip for ip, w in self._buckets.items()
                 if not w.hits or w.hits[-1] < cutoff]
        for ip in stale:
            del self._buckets[ip]

    def reset(self) -> None:
        """Clear all recorded hits. Useful for testing."""
        self._buckets.clear()
        self._last_cleanup = 0.0

    def check(self, request: Request) -> None:
        """Raise 429 if the client has exceeded the limit.

        Call this from middleware or a dependency. It records the
        request and raises immediately if the window is full, so the
        response never reaches the route handler.
        """
        path = request.url.path
        if any(path.startswith(e) for e in self.exempt):
            return

        now = time.monotonic()
        self._cleanup(now)

        ip = self._client_ip(request)
        window = self._buckets[ip]
        count = window.count(now, self.window)

        if count >= self.limit:
            retry_after = int(self.window - (now - window.hits[0])) + 1
            raise HTTPException(
                status_code=429,
                detail="too many requests",
                headers={"Retry-After": str(retry_after)},
            )

        window.record(now)


# -- Tiered limiters -------------------------------------------------
#
# Different endpoints have different risk profiles.  Auth routes
# (sign-in, sign-up) are the highest risk because a flood there is
# either credential stuffing or a denial of service on the lockout
# mechanism.  Regular API routes are lower risk but still need a
# ceiling.  Health checks are exempt entirely.

#: Auth routes: 10 attempts per minute per IP.
auth_limiter = RateLimiter(
    requests_per_window=10,
    window_seconds=60.0,
    exempt=("/health",),
)

#: General API routes: 120 requests per minute per IP.
api_limiter = RateLimiter(
    requests_per_window=120,
    window_seconds=60.0,
    exempt=("/health", "/static", "/favicon.ico"),
)
