from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from .bandwidth import GlobalMeter
from .concurrency import AdaptiveConcurrency
from .config import settings
from .db import DB
from .downloader.mega import fetch_folder, fetch_folder_raw, folder_file_url, parse_url, _bytes_to_b64
from .downloader.runner import DownloadRunner
from .vpn.pia import pia

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "web" / "templates"))


class AddBody(BaseModel):
    url: str


class BatchBody(BaseModel):
    urls: list[str]


def create_app() -> FastAPI:
    app = FastAPI(title="megaduck")

    db = DB(settings.state_dir / "megaduck.sqlite3")
    meter = GlobalMeter()
    conc = AdaptiveConcurrency(meter)
    runner = DownloadRunner(db, meter, conc)

    app.state.db = db
    app.state.meter = meter
    app.state.conc = conc
    app.state.runner = runner

    app.mount("/static", StaticFiles(directory=str(BASE / "web" / "static")), name="static")

    @app.on_event("startup")
    async def _startup() -> None:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        settings.download_dir.mkdir(parents=True, exist_ok=True)
        await db.init()
        # Resume any downloads that were active when we shut down
        for rec in await db.list_downloads():
            if rec["status"] == "active":
                await runner.start(rec["id"])

    async def _add_one(url: str) -> dict:
        """Queue one URL. Folder URLs are expanded into one row per child file.
        Returns {'ids': [...]} for folder expansion, {'id': N} for single files."""
        parsed = parse_url(url)
        if parsed.kind == "folder":
            entries = await fetch_folder(url)
            if not entries:
                raise ValueError("Folder contains no files")
            ids: list[int] = []
            for entry in entries:
                child = folder_file_url(parsed.primary_id, parsed.key_b64, entry.handle)
                dl_id = await db.add_download(
                    child,
                    meta={
                        "name": entry.name,
                        "size": entry.size,
                        "from_folder": parsed.primary_id,
                        # Cache the resolved 32-byte file key so the runner can
                        # call `fetch_folder_file` directly without re-fetching
                        # the whole folder listing (which gets us rate-limited
                        # with API error -3 on multi-file folders).
                        "folder_file_key_b64": _bytes_to_b64(entry.key_raw),
                    },
                )
                await db.update_download(dl_id, name=entry.name, size=entry.size)
                await runner.start(dl_id)
                ids.append(dl_id)
            return {"ids": ids}
        dl_id = await db.add_download(url)
        await runner.start(dl_id)
        return {"id": dl_id}

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return templates.TemplateResponse(request, "index.html", {"settings": settings})

    @app.get("/api/downloads")
    async def list_downloads():
        rows = await db.list_downloads()
        return rows

    @app.post("/api/downloads")
    async def add_download(body: AddBody):
        try:
            result = await _add_one(body.url)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, str(e))
        if "ids" in result:
            return {"ids": result["ids"], "count": len(result["ids"])}
        return result

    @app.post("/api/downloads/batch")
    async def add_batch(body: BatchBody):
        """Queue many URLs at once. Each is processed independently; per-URL
        errors are returned in the response so a single bad link doesn't kill
        the batch."""
        results: list[dict] = []
        total_queued = 0
        for raw in body.urls:
            url = raw.strip()
            if not url:
                continue
            try:
                r = await _add_one(url)
            except Exception as e:  # noqa: BLE001
                results.append({"url": url, "ok": False, "error": str(e)})
                continue
            count = len(r["ids"]) if "ids" in r else 1
            total_queued += count
            results.append({"url": url, "ok": True, "queued": count, **r})
        return {"queued": total_queued, "results": results}


    @app.post("/api/downloads/{dl_id}/pause")
    async def pause(dl_id: int):
        runner.cancel(dl_id)
        await db.update_download(dl_id, status="paused")
        return {"ok": True}

    @app.post("/api/downloads/{dl_id}/resume")
    async def resume(dl_id: int):
        await runner.start(dl_id)
        return {"ok": True}

    @app.delete("/api/downloads/{dl_id}")
    async def delete(dl_id: int):
        runner.cancel(dl_id)
        await db.delete_download(dl_id)
        return {"ok": True}

    @app.get("/api/status")
    async def status():
        meters = meter.meters()
        return {
            "total_bps": meter.total_bps(),
            "peak_bps": meter.peak_bps,
            "active_slots": len(meters),
            "global_limit": conc.global_limit,
            "global_active": conc.global_active,
            "per_host": {
                h: {"limit": s.limit, "active": s.active}
                for h, s in conc._hosts.items()
            },
            "vpn": {
                "region": pia.current_region,
                "available": pia.available(),
                "rotating": pia.rotating,
            },
        }

    @app.post("/api/vpn/rotate")
    async def rotate_vpn():
        result = await pia.rotate(reason="manual")
        return result

    @app.get("/api/debug/folder")
    async def debug_folder(url: str):
        """Return raw Mega API response + parsed entries for a folder URL."""
        try:
            raw = await fetch_folder_raw(url)
            entries = await fetch_folder(url)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{type(e).__name__}: {e}")
        return {
            "raw": raw,
            "entries": [
                {"handle": e.handle, "name": e.name, "size": e.size, "parent": e.parent}
                for e in entries
            ],
            "entry_count": len(entries),
        }

    @app.websocket("/ws/status")
    async def ws_status(ws: WebSocket):
        await ws.accept()
        try:
            while True:
                rows = await db.list_downloads()
                # Per-download bps: sum chunk meters whose key is dl{id}/...
                per_dl_bps: dict[int, float] = {}
                for k, m in meter.meters().items():
                    if not k.startswith("dl"):
                        continue
                    try:
                        dl_id = int(k.split("/", 1)[0][2:])
                    except ValueError:
                        continue
                    per_dl_bps[dl_id] = per_dl_bps.get(dl_id, 0.0) + m.bps()
                for r in rows:
                    r["bps"] = per_dl_bps.get(r["id"], 0.0)
                payload = {
                    "downloads": rows,
                    "total_bps": meter.total_bps(),
                    "peak_bps": meter.peak_bps,
                    "global_limit": conc.global_limit,
                    "global_active": conc.global_active,
                    "vpn": {
                        "region": pia.current_region,
                        "available": pia.available(),
                        "rotating": pia.rotating,
                    },
                }
                await ws.send_json(payload)
                await asyncio.sleep(1.0)
        except WebSocketDisconnect:
            return

    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "megaduck.app:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
