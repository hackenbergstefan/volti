import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from .library import Library
from .tracking import Tracker

MAX_SCORE_BYTES = 8 * 1024 * 1024
log = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI):
    data_dir = os.environ.get("VOLTI_DATA", os.environ.get("SCROLLY_DATA", "/data"))
    app.state.library = Library(Path(data_dir) / "library.sqlite")
    yield


app = FastAPI(title="volti", lifespan=lifespan)


@app.get("/api/scores")
def scores(request: Request):
    return request.app.state.library.list()


@app.post("/api/scores", status_code=201)
async def upload(request: Request, filename: str):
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


@app.get("/api/scores/{score_id}")
def score(request: Request, score_id: str):
    xml = request.app.state.library.xml(score_id)
    if xml is None:
        raise HTTPException(404, "Partitur nicht gefunden.")
    return Response(xml, media_type="application/xml", headers={"Content-Disposition": "attachment"})


@app.websocket("/ws/live/{score_id}")
async def follow(ws: WebSocket, score_id: str, rate: int):
    await ws.accept()
    try:
        if not 16000 <= rate <= 96000:
            raise ValueError("Die Abtastrate des Mikrofons wird nicht unterstützt.")
        xml = await asyncio.to_thread(ws.app.state.library.xml, score_id)
        if xml is None:
            raise ValueError("Partitur nicht gefunden.")
        tracker = await asyncio.to_thread(Tracker, xml, rate)
        await ws.send_json({"ready": True, "hop": tracker.hop})
        last = None
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            if not isinstance(message.get("bytes"), bytes):
                raise ValueError("Es werden binäre Mikrofonframes erwartet.")
            state = await asyncio.to_thread(tracker.push, message["bytes"])
            if state != last:
                await ws.send_json(state)
                last = state
    except WebSocketDisconnect:
        return
    except Exception as exc:
        log.exception("Live-Tracking für %s fehlgeschlagen", score_id)
        detail = str(exc) if isinstance(exc, ValueError) else "Das Live-Tracking ist fehlgeschlagen. Details im Serverprotokoll."
        try:
            await ws.send_json({"error": detail})
            await ws.close(code=1011)
        except WebSocketDisconnect:
            return


app.mount("/", StaticFiles(directory="static", html=True), name="frontend")
