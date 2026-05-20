"""PIA WireGuard region switcher.

Wraps the official ``pia-foss/manual-connections`` scripts. The wrapper
container is expected to contain ``run_setup.sh`` at /opt/pia/. We invoke it
with environment variables to bring up a new WireGuard region without
restarting the container.

If the scripts are unavailable (e.g. local dev), ``rotate`` becomes a no-op
that just records the rotation event so adaptive logic can keep functioning.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import shutil
import time
from pathlib import Path

from ..config import settings

log = logging.getLogger(__name__)

PIA_SCRIPT_DIR = Path(os.environ.get("PIA_SCRIPT_DIR", "/opt/pia"))


class PIAController:
    def __init__(self) -> None:
        self.current_region: str | None = None
        self.last_rotation: float = 0.0
        self.rotating: bool = False
        # Snapshot of GlobalMeter.cumulative_bytes the last time we rotated;
        # the stall watcher passes the current value so we can refuse to
        # rotate until a minimum volume has flowed since the previous swap.
        self.bytes_at_last_rotation: int = 0
        self._lock = asyncio.Lock()
        self._regions = settings.regions()
        # Round-robin region deck. We pop from this list each rotation and only
        # reshuffle once every region has been used, so we never repeat a
        # region until the full cycle is exhausted.
        self._deck: list[str] = []

    def available(self) -> bool:
        return (PIA_SCRIPT_DIR / "run_setup.sh").exists() and bool(settings.pia_user)

    def _refill_deck(self) -> None:
        deck = [r for r in self._regions if r != self.current_region]
        random.shuffle(deck)
        # If current_region is the only one we know, allow it.
        if not deck:
            deck = list(self._regions)
        self._deck = deck

    def _pick_region(self) -> str:
        if not self._regions:
            return self.current_region or ""
        if not self._deck:
            self._refill_deck()
        return self._deck.pop()

    async def rotate(
        self,
        reason: str = "stall",
        *,
        cumulative_bytes: int | None = None,
        min_bytes: int | None = None,
        force: bool = False,
    ) -> dict:
        async with self._lock:
            now = time.monotonic()
            if not force and now - self.last_rotation < settings.vpn_rotation_cooldown_s:
                return {"rotated": False, "reason": "cooldown"}
            if (
                not force
                and min_bytes is not None
                and cumulative_bytes is not None
                and cumulative_bytes - self.bytes_at_last_rotation < min_bytes
            ):
                return {
                    "rotated": False,
                    "reason": "min-bytes-not-reached",
                    "bytes_since": cumulative_bytes - self.bytes_at_last_rotation,
                    "min_bytes": min_bytes,
                }
            region = self._pick_region()
            log.warning("Rotating PIA region → %s (cause=%s)", region, reason)
            ok = True
            err: str | None = None
            self.rotating = True
            try:
                if self.available():
                    env = {
                        **os.environ,
                        "PIA_USER": settings.pia_user,
                        "PIA_PASS": settings.pia_pass,
                        "PREFERRED_REGION": region,
                        "VPN_PROTOCOL": "wireguard",
                        "DISABLE_IPV6": "no",
                        "PIA_DNS": "true" if settings.pia_dns else "false",
                        "PIA_PF": "false",
                        "AUTOCONNECT": "false",
                        "MAX_LATENCY": "2",
                    }
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            str(PIA_SCRIPT_DIR / "run_setup.sh"),
                            cwd=str(PIA_SCRIPT_DIR),
                            env=env,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        out, errb = await asyncio.wait_for(proc.communicate(), timeout=60)
                        if proc.returncode != 0:
                            ok = False
                            err = errb.decode(errors="replace")[-500:]
                    except Exception as e:  # noqa: BLE001
                        ok = False
                        err = str(e)
                else:
                    log.info("PIA scripts not present; recording rotation only (dev mode)")
            finally:
                self.rotating = False
            self.current_region = region
            self.last_rotation = now
            if cumulative_bytes is not None:
                self.bytes_at_last_rotation = cumulative_bytes
            return {"rotated": ok, "region": region, "error": err}


pia = PIAController()
