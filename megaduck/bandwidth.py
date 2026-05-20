"""Throughput meters and stall detection.

A ``Meter`` is an exponentially-weighted byte-rate estimator. A ``GlobalMeter``
aggregates many per-chunk meters and exposes total throughput.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from threading import Lock


@dataclass
class Meter:
    window_s: float = 5.0
    _samples: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=4096))
    _lock: Lock = field(default_factory=Lock)
    last_progress_at: float = field(default_factory=time.monotonic)
    total_bytes: int = 0

    def add(self, n: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._samples.append((now, n))
            self.total_bytes += n
            if n > 0:
                self.last_progress_at = now

    def bps(self) -> float:
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            total = sum(n for _, n in self._samples)
        return total / self.window_s if self.window_s > 0 else 0.0

    def idle_for(self) -> float:
        return time.monotonic() - self.last_progress_at


class GlobalMeter:
    """Aggregates per-slot meters. Lock-free read of registered meters."""

    def __init__(self) -> None:
        self._meters: dict[str, Meter] = {}
        self._lock = Lock()
        # Rolling history of (timestamp, bps) for adaptive probing decisions
        self.history: deque[tuple[float, float]] = deque(maxlen=4096)
        # Peak observed throughput (proxy for link capacity)
        self.peak_bps: float = 0.0
        # Lifetime byte counter — survives per-chunk meter unregistration so
        # rotation policy can throttle on cumulative volume.
        self.cumulative_bytes: int = 0

    def add_bytes(self, n: int) -> None:
        """Record n bytes of useful download progress to the lifetime counter."""
        if n > 0:
            self.cumulative_bytes += n

    def register(self, key: str) -> Meter:
        m = Meter()
        with self._lock:
            self._meters[key] = m
        return m

    def unregister(self, key: str) -> None:
        with self._lock:
            self._meters.pop(key, None)

    def meters(self) -> dict[str, Meter]:
        with self._lock:
            return dict(self._meters)

    def total_bps(self) -> float:
        return sum(m.bps() for m in self.meters().values())

    def sample(self) -> float:
        bps = self.total_bps()
        self.history.append((time.monotonic(), bps))
        if bps > self.peak_bps:
            self.peak_bps = bps
        return bps

    def recent_avg(self, seconds: float) -> float:
        now = time.monotonic()
        cutoff = now - seconds
        pts = [b for t, b in self.history if t >= cutoff]
        return sum(pts) / len(pts) if pts else 0.0
