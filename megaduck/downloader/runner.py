"""Chunked, resumable, AES-CTR-decrypting Mega download runner.

Design:
  * The scheduler plans fixed-size chunks (config.chunk_size).
  * Each chunk fetches a Range from the CDN URL, decrypts via AES-CTR with
    the per-file nonce + per-chunk counter offset, and writes at the right
    file offset using pwrite-style ``os.pwrite``.
  * Chunks track progress via a per-slot ``Meter``; the scheduler aggregates
    these to drive adaptive concurrency and stall detection.
  * On stall, the scheduler asks the VPN controller to rotate region, then
    re-issues the chunk (new connection from new exit IP).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
from Crypto.Cipher import AES
from Crypto.Util import Counter

from ..bandwidth import GlobalMeter
from ..concurrency import AdaptiveConcurrency
from ..config import settings
from ..db import DB
from ..vpn.pia import pia
from .mega import (
    MegaFile,
    _b64_to_bytes,
    compute_file_mac,
    fetch_file,
    fetch_folder_file,
    parse_url,
)

log = logging.getLogger(__name__)


@dataclass
class ChunkPlan:
    chunk_id: int
    offset: int
    length: int
    done: bool


def _ctr_for(aes_key: bytes, iv8: bytes, byte_offset: int) -> AES:
    # AES-CTR with 8-byte nonce (iv8) + 8-byte counter, BE. counter starts at
    # offset // 16 for a stream starting at file byte 0.
    block_idx = byte_offset // 16
    ctr = Counter.new(64, prefix=iv8, initial_value=block_idx, little_endian=False)
    return AES.new(aes_key, AES.MODE_CTR, counter=ctr)


class DownloadRunner:
    def __init__(self, db: DB, meter: GlobalMeter, conc: AdaptiveConcurrency):
        self.db = db
        self.meter = meter
        self.conc = conc
        self._tasks: dict[int, asyncio.Task] = {}
        self._cancel_flags: dict[int, asyncio.Event] = {}
        # dl_ids whose task should be auto-restarted by the done-callback
        # rather than persisted as 'paused' / 'error'. Set by the stall
        # watcher after a successful VPN rotation so we get a fresh httpx
        # client + workers (the prior ones may be wedged on dead TCP).
        self._restart_requested: set[int] = set()

    def is_active(self, dl_id: int) -> bool:
        t = self._tasks.get(dl_id)
        return bool(t and not t.done())

    def cancel(self, dl_id: int) -> None:
        """Soft-cancel + hard-cancel the task.

        Setting the event lets cooperative checkpoints (between chunks, in
        the worker loop) exit cleanly. Calling ``task.cancel()`` is required
        when a worker is wedged inside ``aiter_bytes`` on a dead TCP socket
        — the soft event never gets a chance to run. Without this Resume
        does nothing because ``is_active`` keeps returning True.
        """
        evt = self._cancel_flags.get(dl_id)
        if evt:
            evt.set()
        t = self._tasks.get(dl_id)
        if t and not t.done():
            t.cancel()

    async def stop_and_wait(self, dl_id: int) -> None:
        """Cancel a running task and wait for it to fully terminate."""
        self.cancel(dl_id)
        t = self._tasks.get(dl_id)
        if t and not t.done():
            try:
                await t
            except BaseException:  # noqa: BLE001
                pass

    async def start(self, dl_id: int) -> None:
        if self.is_active(dl_id):
            return
        evt = asyncio.Event()
        self._cancel_flags[dl_id] = evt
        task = asyncio.create_task(self._run(dl_id, evt))
        self._tasks[dl_id] = task

        def _on_done(t: asyncio.Task, _dl_id: int = dl_id) -> None:
            # Auto-restart path: stall watcher requested a fresh task after a
            # VPN rotation. Schedule a new ``start`` so the user doesn't have
            # to click Resume.
            if _dl_id in self._restart_requested:
                self._restart_requested.discard(_dl_id)
                log.info("Download %s: auto-restarting after VPN rotation", _dl_id)
                asyncio.create_task(self._restart_after_rotation(_dl_id))
                return
            try:
                exc = t.exception()
            except asyncio.CancelledError:
                log.info("Download task %s cancelled", _dl_id)
                return
            if exc is not None:
                log.error("Download task %s died: %r", _dl_id, exc, exc_info=exc)
            else:
                log.info("Download task %s finished cleanly", _dl_id)

        task.add_done_callback(_on_done)

    async def _restart_after_rotation(self, dl_id: int) -> None:
        # Yield once so the task slot in ``self._tasks`` is observed as done
        # before we try to start a new one (``is_active`` else returns True
        # and ``start`` would no-op).
        await asyncio.sleep(0)
        # Small grace for the fresh VPN tunnel to settle before we hit the CDN.
        await asyncio.sleep(1.0)
        await self.start(dl_id)

    async def _resolve(self, url: str, meta: dict | None = None) -> MegaFile:
        # Fast path: if this row was created by expanding a folder, the per-file
        # 32-byte Mega key was cached in meta. Use it to call `fetch_folder_file`
        # directly and skip the (expensive, rate-limited) folder listing.
        if meta:
            cached = meta.get("folder_file_key_b64")
            if cached:
                p = parse_url(url)
                if p.kind == "folder_file" and p.node_handle:
                    return await fetch_folder_file(
                        p.primary_id, p.node_handle, _b64_to_bytes(cached)
                    )
        return await fetch_file(url)

    async def _plan(self, dl_id: int, mf: MegaFile, dest: Path) -> list[ChunkPlan]:
        existing = await self.db.get_chunks(dl_id)
        if existing:
            return [ChunkPlan(r["id"], r["offset"], r["length"], bool(r["done"])) for r in existing]
        chunks: list[tuple[int, int]] = []
        off = 0
        while off < mf.size:
            length = min(settings.chunk_size, mf.size - off)
            chunks.append((off, length))
            off += length
        await self.db.replace_chunks(dl_id, chunks)
        rows = await self.db.get_chunks(dl_id)
        return [ChunkPlan(r["id"], r["offset"], r["length"], False) for r in rows]

    async def _run(self, dl_id: int, cancel_evt: asyncio.Event) -> None:
        rec = await self.db.get_download(dl_id)
        if not rec:
            return
        url = rec["url"]
        meta: dict = {}
        raw_meta = rec.get("meta_json")
        if raw_meta:
            try:
                import json as _json
                meta = _json.loads(raw_meta) or {}
            except Exception:  # noqa: BLE001
                meta = {}
        await self.db.update_download(dl_id, status="active", error=None)
        try:
            mf = await self._resolve(url, meta=meta)
            dest = settings.download_dir / mf.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Preallocate file so chunks can pwrite safely
            fd = os.open(dest, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                os.ftruncate(fd, mf.size)
            except OSError:
                pass
            await self.db.update_download(
                dl_id,
                name=mf.name,
                size=mf.size,
                dest_path=str(dest),
            )
            plan = await self._plan(dl_id, mf, dest)
            host = urlparse(mf.url).hostname or "mega-cdn"

            pending: asyncio.Queue[ChunkPlan] = asyncio.Queue()
            for c in plan:
                if not c.done:
                    pending.put_nowait(c)

            done_chunks = sum(c.length for c in plan if c.done)
            await self.db.update_download(dl_id, bytes_done=done_chunks)

            stall_watcher = asyncio.create_task(self._stall_watcher(dl_id))
            try:
                if pending.empty():
                    # Nothing to fetch — skip the httpx client entirely.
                    pass
                else:
                    async with httpx.AsyncClient(
                        timeout=httpx.Timeout(
                            settings.http_timeout_s,
                            connect=15.0,
                            # Aggressive per-read timeout so a stream that
                            # silently dies (e.g. its VPN tunnel just went
                            # away) raises ReadTimeout quickly instead of
                            # hanging the worker indefinitely.
                            read=30.0,
                        ),
                        http2=True,
                    ) as client:
                        workers = [
                            asyncio.create_task(
                                self._worker(dl_id, mf, fd, host, pending, client, cancel_evt)
                            )
                            for _ in range(settings.max_global_concurrency)
                        ]
                        probe_task = asyncio.create_task(self._probe_loop(cancel_evt))
                        await pending.join()
                        for w in workers:
                            w.cancel()
                        probe_task.cancel()
                        await asyncio.gather(*workers, probe_task, return_exceptions=True)
            finally:
                stall_watcher.cancel()
                try:
                    await stall_watcher
                except BaseException:
                    pass
                os.close(fd)

            if cancel_evt.is_set():
                await self.db.update_download(dl_id, status="paused")
            else:
                if settings.verify_mac:
                    # Reset progress so the bar visibly ticks up while we
                    # stream-MAC the file. The verify thread updates an int
                    # in the closure, and a small async loop persists it.
                    await self.db.update_download(
                        dl_id, status="verifying", bytes_done=0
                    )
                    verify_pos = [0]
                    verify_done_evt = asyncio.Event()

                    def _mac_progress(pos: int) -> None:
                        verify_pos[0] = pos

                    async def _verify_loop() -> None:
                        try:
                            while not verify_done_evt.is_set():
                                await asyncio.sleep(0.5)
                                await self.db.update_download(
                                    dl_id, bytes_done=verify_pos[0]
                                )
                        except asyncio.CancelledError:
                            pass

                    vt = asyncio.create_task(_verify_loop())
                    try:
                        mac = await asyncio.to_thread(
                            compute_file_mac,
                            dest,
                            mf.aes_key,
                            mf.iv8,
                            _mac_progress,
                        )
                    except Exception as e:  # noqa: BLE001
                        log.exception("MAC verification crashed for %s", dl_id)
                        verify_done_evt.set()
                        vt.cancel()
                        await self.db.update_download(
                            dl_id, status="error", error=f"mac verify: {e}"
                        )
                        return
                    finally:
                        verify_done_evt.set()
                        await asyncio.gather(vt, return_exceptions=True)
                        # Persist final verify byte count
                        await self.db.update_download(
                            dl_id, bytes_done=verify_pos[0]
                        )
                    if mac != mf.meta_mac:
                        await self.db.update_download(
                            dl_id,
                            status="error",
                            error=(
                                f"integrity check failed: computed={mac[0]:08x}{mac[1]:08x}"
                                f" expected={mf.meta_mac[0]:08x}{mf.meta_mac[1]:08x}"
                            ),
                        )
                        return
                await self.db.update_download(dl_id, status="done", bytes_done=mf.size)
        except Exception as e:  # noqa: BLE001
            log.exception("Download %s failed", dl_id)
            await self.db.update_download(dl_id, status="error", error=str(e)[:500])
        finally:
            self._cancel_flags.pop(dl_id, None)

    async def _probe_loop(self, cancel_evt: asyncio.Event) -> None:
        while not cancel_evt.is_set():
            await asyncio.sleep(2.0)
            self.meter.sample()
            try:
                await self.conc.probe()
            except Exception:  # noqa: BLE001
                log.exception("probe error")

    async def _stall_watcher(self, dl_id: int) -> None:
        """If a quorum of active chunks are starved, request a VPN rotation."""
        while True:
            await asyncio.sleep(settings.stall_window_s / 2)
            meters = self.meter.meters()
            active = [m for k, m in meters.items() if k.startswith(f"dl{dl_id}/")]
            if not active:
                continue
            stalled = [
                m for m in active
                if m.idle_for() > settings.stall_window_s
                or m.bps() < settings.stall_min_bps
            ]
            if not stalled:
                continue
            frac = len(stalled) / len(active)
            if frac >= settings.stall_fraction_to_rotate:
                total_bps = self.meter.total_bps()
                force = total_bps < settings.force_rotate_total_bps
                log.warning(
                    "Download %s: %d/%d chunks stalled (%.0f%%), total=%.0f B/s%s — requesting VPN rotation",
                    dl_id, len(stalled), len(active), frac * 100,
                    total_bps, " [FORCE]" if force else "",
                )
                result = await pia.rotate(
                    reason=f"download-{dl_id}-stall" + ("-dead" if force else ""),
                    cumulative_bytes=self.meter.cumulative_bytes,
                    min_bytes=settings.min_bytes_between_rotations,
                    force=force,
                )
                if result.get("rotated"):
                    # Connections via the old tunnel are dead; tear the task
                    # down and let ``_on_done`` auto-restart with a fresh
                    # httpx client + worker pool.
                    log.info("Download %s: VPN rotated to %s; recycling task",
                             dl_id, result.get("region"))
                    self._restart_requested.add(dl_id)
                    self.cancel(dl_id)
                    return
                else:
                    log.info(
                        "Rotation skipped for %s: %s",
                        dl_id,
                        result.get("reason") or result.get("error"),
                    )

    async def _worker(
        self,
        dl_id: int,
        mf: MegaFile,
        fd: int,
        host: str,
        pending: asyncio.Queue[ChunkPlan],
        client: httpx.AsyncClient,
        cancel_evt: asyncio.Event,
    ) -> None:
        while not cancel_evt.is_set():
            try:
                chunk = pending.get_nowait()
            except asyncio.QueueEmpty:
                return
            slot = await self.conc.acquire(host)
            meter_key = f"dl{dl_id}/{chunk.chunk_id}"
            meter = self.meter.register(meter_key)
            try:
                await self._fetch_chunk(dl_id, mf, fd, chunk, client, meter, cancel_evt)
                pending.task_done()
            except Exception as e:  # noqa: BLE001
                log.warning("chunk %s failed: %s; requeueing", chunk.chunk_id, e)
                # Re-queue this chunk; if cancelled, drop out
                if not cancel_evt.is_set():
                    await pending.put(chunk)
                pending.task_done()
                await asyncio.sleep(1.0)
            finally:
                self.meter.unregister(meter_key)
                await slot.release()

    async def _fetch_chunk(
        self,
        dl_id: int,
        mf: MegaFile,
        fd: int,
        chunk: ChunkPlan,
        client: httpx.AsyncClient,
        meter,
        cancel_evt: asyncio.Event,
    ) -> None:
        cipher = _ctr_for(mf.aes_key, mf.iv8, chunk.offset)
        end = chunk.offset + chunk.length - 1
        headers = {"Range": f"bytes={chunk.offset}-{end}"}
        write_off = chunk.offset
        bytes_in_chunk = 0
        async with client.stream("GET", mf.url, headers=headers) as resp:
            resp.raise_for_status()
            async for raw in resp.aiter_bytes(chunk_size=256 * 1024):
                if cancel_evt.is_set():
                    raise asyncio.CancelledError()
                if not raw:
                    continue
                dec = cipher.decrypt(raw)
                os.pwrite(fd, dec, write_off)
                write_off += len(dec)
                bytes_in_chunk += len(dec)
                meter.add(len(dec))
                self.meter.add_bytes(len(dec))
        if bytes_in_chunk != chunk.length:
            raise IOError(
                f"short chunk {chunk.chunk_id}: got {bytes_in_chunk} of {chunk.length}"
            )
        await self.db.mark_chunk_done(chunk.chunk_id)
        # Best-effort: update aggregate progress
        rec = await self.db.get_download(dl_id)
        if rec:
            await self.db.update_download(
                dl_id, bytes_done=(rec["bytes_done"] or 0) + chunk.length
            )


class contextlib_suppress:
    def __init__(self, *exc):
        self.exc = exc or (Exception,)

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        return et is not None and issubclass(et, self.exc)

    async def __aenter__(self):
        return self

    async def __aexit__(self, et, ev, tb):
        return et is not None and issubclass(et, self.exc)
