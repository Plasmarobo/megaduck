"""Adaptive concurrency controller.

Implements an AIMD-style probe:
  * Periodically try to add one slot (additive increase).
  * If recent avg throughput failed to improve by ``improvement_threshold``
    OR per-slot throughput dropped below ``min_slot_bps``, multiplicatively
    decrease and freeze probing for a cool-off.
  * Per-host caps are tracked separately and adjusted by the same rule when a
    host shows ≥2 simultaneously starved slots.

The controller does not perform I/O — it just exposes ``acquire``/``release``
gates that the scheduler awaits.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .bandwidth import GlobalMeter
from .config import settings


@dataclass
class HostState:
    limit: int
    active: int = 0
    starved_streak: int = 0
    last_probe_at: float = 0.0
    sem: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.sem = asyncio.Semaphore(self.limit)


class AdaptiveConcurrency:
    def __init__(self, meter: GlobalMeter):
        self.meter = meter
        self.global_limit = settings.initial_global_concurrency
        self.global_active = 0
        self._global_sem = asyncio.Semaphore(self.global_limit)
        self._hosts: dict[str, HostState] = {}
        self._lock = asyncio.Lock()
        self._last_global_probe = 0.0
        self._last_global_bps = 0.0
        self._cooloff_until = 0.0

    def host_state(self, host: str) -> HostState:
        st = self._hosts.get(host)
        if st is None:
            st = HostState(limit=settings.initial_per_host_concurrency)
            self._hosts[host] = st
        return st

    async def acquire(self, host: str):
        await self._global_sem.acquire()
        st = self.host_state(host)
        await st.sem.acquire()
        self.global_active += 1
        st.active += 1
        return _Slot(self, st)

    async def _release(self, st: HostState) -> None:
        self.global_active -= 1
        st.active -= 1
        st.sem.release()
        self._global_sem.release()

    async def _resize_global(self, new_limit: int) -> None:
        new_limit = max(1, min(settings.max_global_concurrency, new_limit))
        delta = new_limit - self.global_limit
        if delta == 0:
            return
        if delta > 0:
            for _ in range(delta):
                self._global_sem.release()
        else:
            # Acquire excess permits in background to shrink
            async def _shrink(n: int) -> None:
                for _ in range(n):
                    await self._global_sem.acquire()

            asyncio.create_task(_shrink(-delta))
        self.global_limit = new_limit

    async def _resize_host(self, st: HostState, new_limit: int) -> None:
        new_limit = max(1, min(settings.max_per_host_concurrency, new_limit))
        delta = new_limit - st.limit
        if delta == 0:
            return
        if delta > 0:
            for _ in range(delta):
                st.sem.release()
        else:
            async def _shrink(n: int) -> None:
                for _ in range(n):
                    await st.sem.acquire()

            asyncio.create_task(_shrink(-delta))
        st.limit = new_limit

    async def probe(self) -> None:
        """Called periodically by the scheduler to adjust limits."""
        now = time.monotonic()
        if now < self._cooloff_until:
            return
        if now - self._last_global_probe < settings.probe_interval_s:
            return
        self._last_global_probe = now

        current = self.meter.recent_avg(settings.probe_interval_s)
        prev = self._last_global_bps
        self._last_global_bps = current

        # Per-slot starvation check
        meters = self.meter.meters()
        active = [m for m in meters.values() if m.bps() > 0]
        starved = [m for m in active if m.bps() < settings.min_slot_throughput_bps]
        starved_frac = (len(starved) / len(active)) if active else 0.0

        if prev > 0 and current < prev * (1.0 + settings.probe_improvement_threshold) and self.global_active >= self.global_limit - 1:
            # No gains from previous expansion — shrink one.
            if starved_frac > 0.4 or current < prev * 0.95:
                await self._resize_global(self.global_limit - 1)
                self._cooloff_until = now + settings.probe_interval_s * 2
                return

        # Additive increase: only if we are saturated (all slots in use) and
        # no widespread starvation.
        if self.global_active >= self.global_limit and starved_frac < 0.25:
            await self._resize_global(self.global_limit + 1)

        # Per-host adaptation
        for host, st in list(self._hosts.items()):
            host_meters = [m for k, m in meters.items() if k.startswith(f"{host}/")]
            if not host_meters:
                continue
            host_bps = sum(m.bps() for m in host_meters)
            host_starved = sum(1 for m in host_meters if m.bps() < settings.min_slot_throughput_bps)
            if host_starved >= 2:
                st.starved_streak += 1
                if st.starved_streak >= 2:
                    await self._resize_host(st, st.limit - 1)
                    st.starved_streak = 0
            else:
                st.starved_streak = 0
                if st.active >= st.limit and host_bps > 0:
                    await self._resize_host(st, st.limit + 1)


class _Slot:
    __slots__ = ("_ctrl", "_st", "_released")

    def __init__(self, ctrl: AdaptiveConcurrency, st: HostState):
        self._ctrl = ctrl
        self._st = st
        self._released = False

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._ctrl._release(self._st)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.release()
