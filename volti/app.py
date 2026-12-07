"""FastAPI application serving the volti score library, live WebSocket tracker, and UI.

Microphone audio is processed strictly in memory along the WebSocket stream and
never persisted to disk.
"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from .library import Library, ScoreSummary
from .rendering import MAX_ZOOM, MIN_ZOOM, RenderedScore
from .tracking import Tracker, TrackingState, prepare_score, warmup_tracker

MAX_SCORE_BYTES = 8 * 1024 * 1024
log = logging.getLogger("uvicorn.error")


async def _run_warmup() -> None:
    """Warm up librosa/Numba in the background without failing app startup on error."""
    try:
        await asyncio.to_thread(warmup_tracker)
    except Exception:
        log.exception("Hintergrund-Warmup fehlgeschlagen")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Open the SQLite library in VOLTI_DATA (falling back to legacy SCROLLY_DATA)."""
    data_dir = os.environ.get("VOLTI_DATA", os.environ.get("SCROLLY_DATA", "/data"))
    app.state.library = Library(Path(data_dir) / "library.sqlite")
    warmup_task = asyncio.create_task(_run_warmup())
    try:
        yield
    finally:
        warmup_task.cancel()


app = FastAPI(title="volti", lifespan=lifespan)


@app.get("/api/scores")
def scores(request: Request) -> list[ScoreSummary]:
    """List metadata for all stored MusicXML scores."""
    return request.app.state.library.list()


@app.post("/api/scores", status_code=201)
async def upload(request: Request, filename: str) -> dict[str, str]:
    """Stream, validate, render, and store an uploaded MusicXML score."""
    if not filename.lower().endswith((".musicxml", ".xml")) or len(filename) > 255:
        raise HTTPException(400, "Bitte eine .musicxml- oder .xml-Datei auswählen.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_SCORE_BYTES:
            raise HTTPException(413, "Maximale Dateigröße: 8 MiB.")
        data.extend(chunk)
    try:
        score_id = await asyncio.to_thread(request.app.state.library.add, filename, bytes(data))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"id": score_id}


@app.get("/api/scores/{score_id}/preview")
def score_preview(request: Request, score_id: str) -> Response:
    """Serve the stored first-measure SVG preview for a score."""
    image = request.app.state.library.preview(score_id)
    if image is None:
        raise HTTPException(404, "Vorschaubild nicht gefunden.")
    return Response(
        image,
        media_type="image/svg+xml",
        headers={"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/scores/{score_id}/rendered")
def rendered_score(request: Request, score_id: str, zoom: int = 100) -> RenderedScore:
    """Serve cached pages and measure labels for a rendered score."""
    if not MIN_ZOOM <= zoom <= MAX_ZOOM:
        raise HTTPException(400, "Die Notengröße wird nicht unterstützt.")
    rendered = request.app.state.library.rendered(score_id, zoom)
    if rendered is None:
        raise HTTPException(404, "Das Notenbild wurde noch nicht gerendert.")
    return rendered


@app.delete("/api/scores/{score_id}", status_code=204)
def delete_score(request: Request, score_id: str) -> Response:
    """Delete an uploaded score without allowing removal of the bundled score."""
    if not request.app.state.library.delete(score_id):
        raise HTTPException(404, "Partitur nicht gefunden.")
    return Response(status_code=204)


@app.get("/api/scores/{score_id}")
def score(request: Request, score_id: str) -> Response:
    """Serve the stored MusicXML payload for a single score."""
    xml = request.app.state.library.xml(score_id)
    if xml is None:
        raise HTTPException(404, "Partitur nicht gefunden.")
    # Force attachment disposition so browsers never execute uploaded XML as an active page.
    return Response(xml, media_type="application/xml", headers={"Content-Disposition": "attachment"})


@app.post("/api/scores/{score_id}/prepare", status_code=204)
async def prepare(request: Request, score_id: str, rate: int) -> Response:
    """Pre-compute and cache tracking reference features for a score at ``rate``."""
    if not 16000 <= rate <= 96000:
        raise HTTPException(400, "Die Abtastrate des Mikrofons wird nicht unterstützt.")
    xml = await asyncio.to_thread(request.app.state.library.xml, score_id)
    if xml is None:
        raise HTTPException(404, "Partitur nicht gefunden.")
    try:
        await asyncio.to_thread(prepare_score, xml, rate)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(status_code=204)


@app.websocket("/ws/live/{score_id}")
async def follow(ws: WebSocket, score_id: str, rate: int, start: int = 0) -> None:
    """Stream binary microphone PCM frames and emit measure/BPM tracking updates.

    Accepts an optional 0-based ``start`` measure query parameter and JSON text
    control messages of the form ``{"seek": <measure_index>}`` to reposition
    the follower mid-session.
    """
    await ws.accept()
    try:
        if not 16000 <= rate <= 96000:
            raise ValueError("Die Abtastrate des Mikrofons wird nicht unterstützt.")
        if start < 0:
            raise ValueError("Ungültige Startposition.")
        xml = await asyncio.to_thread(ws.app.state.library.xml, score_id)
        if xml is None:
            raise ValueError("Partitur nicht gefunden.")
        tracker = await asyncio.to_thread(Tracker, xml, rate, start)
        await ws.send_json({"ready": True, "hop": tracker.hop, "measure": tracker.index})
        last: TrackingState | None = {"measure": tracker.index, "bpm": tracker.bpm}
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            if isinstance(message.get("text"), str):
                try:
                    payload = json.loads(message["text"])
                except json.JSONDecodeError as exc:
                    raise ValueError("Ungültige Steuernachricht.") from exc
                seek = payload.get("seek") if isinstance(payload, dict) else None
                if not isinstance(seek, int) or isinstance(seek, bool):
                    raise ValueError("Ungültige Taktposition.")
                state = await asyncio.to_thread(tracker.seek, seek)
                await ws.send_json(state)
                last = state
                continue
            if not isinstance(message.get("bytes"), bytes):
                raise ValueError("Es werden binäre Mikrofonframes erwartet.")
            state = await asyncio.to_thread(tracker.push, message["bytes"])
            # Emit updates only when measure or BPM changes to keep the socket quiet.
            if state != last:
                await ws.send_json(state)
                last = state
    except WebSocketDisconnect:
        return
    except Exception as exc:
        log.exception("Live-Tracking für %s fehlgeschlagen", score_id)
        # ValueError carries localized user-facing German guidance; hide internal details otherwise.
        detail = str(exc) if isinstance(exc, ValueError) else "Das Live-Tracking ist fehlgeschlagen. Details im Serverprotokoll."
        try:
            await ws.send_json({"error": detail})
            await ws.close(code=1011)
        except WebSocketDisconnect:
            return


app.mount("/", StaticFiles(directory="static", html=True), name="frontend")
