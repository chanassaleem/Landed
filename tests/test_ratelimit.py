"""Rate limiter: sliding-window counter, tiered by endpoint."""

import time
from unittest.mock import patch

import pytest

from web.ratelimit import RateLimiter


class FakeClient:
    def __init__(self, host: str = "10.0.0.1"):
        self.host = host


class FakeRequest:
    """Just enough of a Request for the limiter to work."""

    def __init__(self, path: str = "/api/state", ip: str = "10.0.0.1",
                 forwarded_for: str | None = None):
        self.url = type("U", (), {"path": path})()
        self.client = FakeClient(ip)
        self._headers: dict[str, str] = {}
        if forwarded_for:
            self._headers["x-forwarded-for"] = forwarded_for

    @property
    def headers(self):
        return self._headers


class TestSlidingWindow:

    def test_allows_up_to_limit(self):
        limiter = RateLimiter(requests_per_window=5, window_seconds=60.0)
        req = FakeRequest()
        for _ in range(5):
            limiter.check(req)  # should not raise

    def test_blocks_over_limit(self):
        from fastapi import HTTPException

        limiter = RateLimiter(requests_per_window=3, window_seconds=60.0)
        req = FakeRequest()
        for _ in range(3):
            limiter.check(req)
        with pytest.raises(HTTPException) as exc_info:
            limiter.check(req)
        assert exc_info.value.status_code == 429
        assert "Retry-After" in exc_info.value.headers

    def test_window_expires(self):
        limiter = RateLimiter(requests_per_window=2, window_seconds=1.0)
        req = FakeRequest()

        t0 = time.monotonic()
        with patch("time.monotonic", return_value=t0):
            limiter.check(req)
            limiter.check(req)

        # Advance past the window.
        with patch("time.monotonic", return_value=t0 + 1.5):
            limiter.check(req)  # should not raise

    def test_separate_ips(self):
        limiter = RateLimiter(requests_per_window=1, window_seconds=60.0)
        limiter.check(FakeRequest(ip="10.0.0.1"))
        limiter.check(FakeRequest(ip="10.0.0.2"))  # different IP, fine

    def test_exempt_paths(self):
        limiter = RateLimiter(requests_per_window=1, window_seconds=60.0,
                              exempt=("/health",))
        # First real request uses the one slot.
        limiter.check(FakeRequest(path="/api/state"))
        # Health is exempt, so it never counts.
        for _ in range(100):
            limiter.check(FakeRequest(path="/health"))
            limiter.check(FakeRequest(path="/health/supabase"))

    def test_x_forwarded_for(self):
        from fastapi import HTTPException

        limiter = RateLimiter(requests_per_window=1, window_seconds=60.0)
        # Both come from the same forwarded IP, different socket IPs.
        limiter.check(FakeRequest(ip="127.0.0.1",
                                  forwarded_for="203.0.113.5"))
        with pytest.raises(HTTPException):
            limiter.check(FakeRequest(ip="127.0.0.2",
                                      forwarded_for="203.0.113.5"))

    def test_cleanup_evicts_stale(self):
        limiter = RateLimiter(requests_per_window=100, window_seconds=1.0)
        req = FakeRequest()

        t0 = time.monotonic()
        with patch("time.monotonic", return_value=t0):
            limiter.check(req)
            assert len(limiter._buckets) == 1

        # Force cleanup after window expires.
        with patch("time.monotonic", return_value=t0 + 2.0):
            limiter._cleanup(t0 + 2.0)
            assert len(limiter._buckets) == 0
