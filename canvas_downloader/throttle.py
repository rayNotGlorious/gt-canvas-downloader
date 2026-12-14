"""Adaptive concurrency: how many requests of each kind run at once.

Each kind of traffic has its own limiter (Canvas API, file downloads, videos,
Gradescope). Threads take a slot before each request; the number of slots adapts:

* Back off (halve the limit and pause briefly) when the server pushes back:
  HTTP 429/503, Canvas "403 Rate Limit Exceeded", a low X-Rate-Limit-Remaining,
  Retry-After, timeouts and connection resets.
* Grow while responses are clean and work is waiting for a slot:
  - request-bound traffic (API): +1 after `limit` clean responses;
  - bandwidth-bound traffic (files, videos): +1 every few seconds, but only while
    total throughput keeps improving. If adding connections stops helping (your
    connection is saturated), it steps back and holds for a while before probing again.

The thread pools are sized generously; these limiters decide the real concurrency.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional

log = logging.getLogger("canvas_downloader")
_tls = threading.local()


class AdaptiveLimiter:
    WINDOW = 4.0  # seconds between bandwidth probes
    HOLD = 45.0   # seconds to hold after a throughput plateau before probing again

    def __init__(self, name: str, start: int, maximum: int, minimum: int = 1, bulk: bool = False):
        self.name, self.bulk = name, bulk
        self.minimum, self.maximum = minimum, max(minimum, maximum)
        self.limit = float(min(max(start, minimum), self.maximum))
        self.inflight = 0
        self.waiting = 0
        self.cond = threading.Condition()
        self.clean = 0
        self.pause_until = 0.0
        self.last_cut = 0.0
        self.throttle_events = 0
        self.peak = int(self.limit)
        self.ceiling: Optional[float] = None  # limit at which the server last pushed back
        # bandwidth hill-climbing
        self.win_start = time.monotonic()
        self.win_bytes = 0
        self.prev_rate: Optional[float] = None
        self.probing = False  # the last window started with a +1
        self.hold_until = 0.0

    # ------------------------------------------------------------ slots
    @contextmanager
    def slot(self) -> Iterator[None]:
        with self.cond:
            self.waiting += 1
            while self.inflight >= int(self.limit) or time.monotonic() < self.pause_until:
                self.cond.wait(timeout=max(0.05, min(1.0, self.pause_until - time.monotonic())))
            self.waiting -= 1
            self.inflight += 1
        prev = getattr(_tls, "limiter", None), getattr(_tls, "started", 0.0)
        _tls.limiter, _tls.started = self, time.monotonic()
        try:
            yield
        finally:
            _tls.limiter, _tls.started = prev
            with self.cond:
                self.inflight -= 1
                self.cond.notify_all()

    def _busy(self) -> bool:
        """Is concurrency the bottleneck (all slots used and someone waiting)?"""
        return self.waiting > 0 and self.inflight >= int(self.limit)

    def _set(self, value: float, why: str) -> None:
        old = int(self.limit)
        self.limit = float(min(max(value, self.minimum), self.maximum))
        self.peak = max(self.peak, int(self.limit))
        if int(self.limit) != old:
            log.debug("    [parallel] %s: %d → %d (%s)", self.name, old, int(self.limit), why)
            self.cond.notify_all()

    # ---------------------------------------------------------- signals
    def success(self) -> None:
        with self.cond:
            if self.bulk:
                self._tick()
                return
            self.clean += 1
            # +1 per `limit` clean responses (≈ once per round trip); 4x slower near the last ceiling.
            need = int(self.limit) * (4 if self.ceiling and self.limit >= 0.8 * self.ceiling else 1)
            if self.clean >= need and self._busy() and time.monotonic() >= self.hold_until:
                self.clean = 0
                self._set(self.limit + 1, "clean responses")

    def throttled(self, retry_after: Optional[float] = None, why: str = "throttled") -> None:
        """The server asked us to slow down."""
        with self.cond:
            now = time.monotonic()
            self.throttle_events += 1
            self.clean = 0
            self.probing = False
            if retry_after is None:
                retry_after = 2.0
            self.pause_until = max(self.pause_until, now + min(retry_after, 120.0))
            # One cut per burst: requests that were already running when we last cut
            # don't count again (they were sent under the old, too-high limit).
            if getattr(_tls, "started", now) >= self.last_cut:
                self.last_cut = now
                self.ceiling = self.limit
                self._set(self.limit * 0.5, why)
            self.hold_until = max(self.hold_until, now + (20.0 if self.bulk else 0.0))

    def soft(self, why: str = "rate budget low") -> None:
        """Getting close to a limit: stop growing, shrink a little."""
        with self.cond:
            self.clean = 0
            now = time.monotonic()
            if getattr(_tls, "started", now) >= self.last_cut:
                self.last_cut = now
                self.ceiling = self.limit
                self._set(self.limit - 1, why)
            self.hold_until = max(self.hold_until, now + 10.0)

    def error(self) -> None:
        """Timeout / connection reset / 5xx: probably overload, back off gently."""
        with self.cond:
            now = time.monotonic()
            self.clean = 0
            if getattr(_tls, "started", now) >= self.last_cut:
                self.last_cut = now
                self._set(self.limit * 0.75, "errors")
            self.pause_until = max(self.pause_until, now + 1.0)

    def add_bytes(self, n: int) -> None:
        with self.cond:
            self.win_bytes += n
            self._tick()

    def _tick(self) -> None:
        """Bandwidth hill-climb: called with the lock held."""
        now = time.monotonic()
        span = now - self.win_start
        if span < self.WINDOW:
            return
        rate = self.win_bytes / span
        self.win_start, self.win_bytes = now, 0
        if self.probing and self.prev_rate is not None and rate < self.prev_rate * 1.05:
            # The extra connection didn't help: step back and hold.
            self.probing = False
            self.hold_until = now + self.HOLD
            self._set(self.limit - 1, "throughput plateau")
            self.prev_rate = rate
            return
        self.prev_rate = rate if not self.probing else max(rate, self.prev_rate or 0)
        self.probing = False
        if now >= self.hold_until and self._busy():
            self.probing = True
            self._set(self.limit + 1, "probing for more throughput")

    def describe(self) -> str:
        return f"{self.name}×{int(self.limit)}"


# Shared limiters (configured by configure()).
api = AdaptiveLimiter("api", start=6, maximum=24)
files = AdaptiveLimiter("files", start=8, maximum=48, bulk=True)
video = AdaptiveLimiter("videos", start=3, maximum=12, bulk=True)
gradescope = AdaptiveLimiter("gradescope", start=3, maximum=10)
ALL = (api, files, video, gradescope)


def configure(max_files: int, max_videos: int, max_api: int = 24, fixed: bool = False) -> None:
    """Set caps (from the command line). fixed=True disables adapting (limit = cap)."""
    for lim, cap in ((files, max_files), (video, max_videos), (api, max_api)):
        lim.maximum = max(1, cap)
        lim.limit = float(min(lim.limit, lim.maximum))
        if fixed:
            lim.minimum = lim.maximum
            lim.limit = float(lim.maximum)
            lim.peak = lim.maximum


def current() -> Optional[AdaptiveLimiter]:
    return getattr(_tls, "limiter", None)


def note_bytes(n: int) -> None:
    lim = current()
    if lim is not None and lim.bulk:
        lim.add_bytes(n)


def retry_after(headers) -> Optional[float]:
    v = (headers or {}).get("Retry-After")
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None  # (HTTP-date form: use the default pause)


def observe(resp, limiter: Optional[AdaptiveLimiter] = None) -> None:
    """Classify a response and feed the limiter."""
    lim = limiter or current()
    if lim is None or resp is None:
        return
    code = resp.status_code
    if code in (429, 503) or (code == 403 and "rate limit" in (resp.text[:500].lower() if not _streaming(resp) else "")):
        # Canvas sends no Retry-After; its bucket refills within about a second.
        lim.throttled(retry_after(resp.headers) or 1.0, f"HTTP {code}")
        return
    if code >= 500:
        lim.error()
        return
    remaining = resp.headers.get("X-Rate-Limit-Remaining")
    if remaining is not None:
        try:
            r = float(remaining)
        except ValueError:
            r = None
        if r is not None and r < 100:
            lim.throttled(1.0, f"Canvas rate budget {r:.0f}")
            return
        if r is not None and r < 300:
            lim.soft(f"Canvas rate budget {r:.0f}")
            return
    lim.success()


def _streaming(resp) -> bool:
    return not getattr(resp, "_content_consumed", True)


def on_retry(response=None, error=None) -> None:
    """Called by urllib3 for each internal retry (see utils.make_session)."""
    lim = current()
    if lim is None:
        return
    if response is not None and response.status in (429, 503):
        lim.throttled(retry_after(response.headers), f"HTTP {response.status}")
    else:
        lim.error()


def summary() -> str:
    return " ".join(lim.describe() for lim in ALL if lim is not gradescope or lim.inflight or lim.peak > 3)


def report() -> str:
    """One line per limiter that was used: final/peak concurrency and how often the server pushed back."""
    parts = []
    for lim in ALL:
        if lim.peak <= 0:
            continue
        pushed = f", slowed down {lim.throttle_events}×" if lim.throttle_events else ""
        parts.append(f"{lim.name} {int(lim.limit)} (peak {lim.peak}{pushed})")
    return "Parallel connections at the end: " + "; ".join(parts)
