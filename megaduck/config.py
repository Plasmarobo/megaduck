from __future__ import annotations

from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MEGADUCK_", env_file=".env", extra="ignore")

    download_dir: Path = Path("/mnt/bulk/downloads/megaduck")
    state_dir: Path = Path("/var/lib/megaduck")
    host: str = "0.0.0.0"
    port: int = 8765

    # Adaptive concurrency
    initial_global_concurrency: int = 8
    max_global_concurrency: int = 64
    initial_per_host_concurrency: int = 8
    max_per_host_concurrency: int = 32
    probe_interval_s: float = 15.0
    probe_improvement_threshold: float = 0.07  # 7% throughput gain → keep new slot
    min_slot_throughput_bps: int = 200_000  # 200 KB/s; below this a slot is "starved"

    # Stall detection / VPN rotation
    stall_window_s: float = 60.0
    stall_min_bps: int = 30_000  # per-chunk; below this for stall_window_s → stalled
    stall_fraction_to_rotate: float = 0.8  # if ≥80% of active chunks stalled → rotate
    vpn_rotation_cooldown_s: float = 300.0  # at least 5 min between rotations
    # Don't rotate until at least this many bytes have been moved since the
    # previous rotation. PIA exits often take a few hundred MB to ramp up;
    # rotating too eagerly thrashes the tunnel without ever reaching saturation.
    min_bytes_between_rotations: int = 5 * 1024 * 1024 * 1024  # 5 GiB
    # If the global throughput drops below this and downloads are stalled, the
    # rotation lockouts (cooldown + min-bytes) are bypassed — we're dead in the
    # water and need a new exit immediately.
    force_rotate_total_bps: int = 10_000  # 10 KB/s

    # Chunking
    chunk_size: int = 16 * 1024 * 1024  # 16 MiB
    http_timeout_s: float = 60.0

    # Integrity
    verify_mac: bool = True

    # PIA
    pia_user: str = ""
    pia_pass: str = ""
    pia_regions: str = "us_atlanta,us_chicago,us_denver,us_houston,us_las_vegas,us_new_york_city,us_seattle,us_silicon_valley,ca_toronto,ca_montreal"
    pia_dns: bool = True

    def regions(self) -> list[str]:
        return [r.strip() for r in self.pia_regions.split(",") if r.strip()]


settings = Settings()
