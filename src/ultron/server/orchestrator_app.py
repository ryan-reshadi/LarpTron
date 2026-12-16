"""Slim local OpenUltron server: orchestrator API plus the built web UI.

This app is the one the launcher starts. It exposes only the canonical
Work Item / Agent Run / conversation / notification / local-model API and
serves the built frontend from ``src/ultron/server/static`` with SPA fallback.
The old OpenAI-compatible server and its embedded ``/ui`` page are not mounted.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ultron.orchestrator import Orchestrator, get_orchestrator
from ultron.server.mission_routes import create_orchestrator_router
from ultron.server.timezone_middleware import TimezoneMiddleware

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


class SpeakPayload(BaseModel):
    text: str = Field(min_length=1, max_length=1500)
    provider: str | None = Field(default=None, max_length=32)
    voice: str | None = Field(default=None, max_length=128)
    speed: float | None = Field(default=None, ge=0.6, le=1.8)
    pitch: float | None = Field(default=None, ge=-6.0, le=6.0)
    effects: float | None = Field(default=None, ge=0.0, le=1.0)
    reverb: float | None = Field(default=None, ge=0.0, le=1.0)


def _attach_static(app: FastAPI, static_dir: Path) -> None:
    if not (static_dir / "index.html").is_file():
        return
    assets = static_dir / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")
    root = static_dir.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str) -> Response:
        reserved = full_path == "ui" or full_path.startswith("ui/")
        if reserved or full_path.startswith(("api/", "v1/", "health")):
            raise HTTPException(status_code=404, detail="not found")
        target = (static_dir / full_path).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="not found") from exc
        if full_path and target.is_file():
            return FileResponse(target)
        return FileResponse(static_dir / "index.html")


def create_orchestrator_app(
    *,
    orchestrator_factory: Callable[[], Orchestrator] = get_orchestrator,
    start: bool = False,
    static_dir: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="OpenUltron", version="1.0.0")
    app.add_middleware(TimezoneMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(create_orchestrator_router(orchestrator_factory=orchestrator_factory))

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "service": "openultron"}

    @app.get("/api/workspace/default")
    async def default_workspace() -> dict[str, Any]:
        from ultron.orchestrator.workspace import default_project_path

        orchestrator = orchestrator_factory()
        return {
            "project_root": orchestrator.config.project_root,
            "default_project": default_project_path(
                orchestrator.config.project_root
            ),
            "runtime": orchestrator.config.runtime,
        }

    @app.get("/v1/ultron/voice/info")
    def voice_info() -> dict[str, Any]:
        from ultron.speech import local_voice

        return local_voice.voice_info()

    @app.post("/v1/ultron/speak")
    def speak_local(payload: SpeakPayload) -> Response:
        from ultron.speech import local_voice
        from ultron.speech.voice_profile import wav_bytes

        try:
            settings = local_voice.settings_from_request(
                provider=payload.provider,
                voice=payload.voice,
                speed=payload.speed,
                pitch=payload.pitch,
                effects=payload.effects,
                reverb=payload.reverb,
            )
            audio, sr = local_voice.synthesize(payload.text, settings)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except local_voice.VoiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("Local voice synthesis failed")
            raise HTTPException(
                status_code=503, detail=f"Voice synthesis failed: {exc}"
            ) from exc
        return Response(
            wav_bytes(audio, sr),
            media_type="audio/wav",
            headers={
                "Cache-Control": "no-store",
                "X-Voice-Provider": settings.provider,
                "X-Voice-Id": settings.voice,
                "X-Sample-Rate": str(sr),
            },
        )

    @app.post("/v1/speech/transcribe")
    async def transcribe(file: UploadFile = File(...)) -> dict[str, Any]:
        data = await file.read()
        if not data:
            raise HTTPException(status_code=422, detail="the recording is empty")
        name = (file.filename or "recording.webm").lower()
        fmt = "webm"
        for candidate in ("wav", "mp3", "m4a", "ogg", "flac", "webm"):
            if f".{candidate}" in name:
                fmt = candidate
                break
        try:
            result = await run_in_threadpool(
                orchestrator_factory().speech.transcribe, data, format=fmt
            )
        except Exception as exc:  # noqa: BLE001 - surface the local failure
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {
            "text": result["text"],
            "language": result.get("language") or None,
            "confidence": None,
            "duration_seconds": float(result.get("duration_seconds") or 0.0),
            "backend": result.get("backend") or "",
        }

    @app.get("/v1/speech/health")
    def speech_health() -> dict[str, Any]:
        stt = orchestrator_factory().speech.status().get("stt") or {}
        return {
            "available": bool(stt.get("available")),
            "backend": stt.get("backend") or "",
            "reason": stt.get("reason") or "",
        }

    @app.get("/v1/speech/tts/health")
    def tts_health() -> dict[str, Any]:
        try:
            from ultron.speech import local_voice

            info = local_voice.voice_info()
            providers = {
                str(p.get("id")): p for p in info.get("providers", [])
            }
            preferred = str(
                (info.get("default") or {}).get("provider") or "piper"
            )
            chosen = providers.get(preferred)
            if not (chosen and chosen.get("available")):
                chosen = next(
                    (p for p in providers.values() if p.get("available")),
                    chosen or next(iter(providers.values()), None),
                )
            available = bool(chosen and chosen.get("available"))
            backend = str((chosen or {}).get("id") or "")
            return {
                "available": available,
                "backend": backend if available else "",
                "provider": backend if available else "",
                "voice_id": (chosen or {}).get("default_voice", ""),
                "reason": (chosen or {}).get("reason", ""),
                "cloud_allowed": False,
                "cloud": False,
            }
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "reason": str(exc), "cloud": False}

    @app.on_event("startup")
    async def startup() -> None:
        if start:
            orchestrator_factory().start()

    @app.on_event("shutdown")
    async def shutdown() -> None:
        try:
            orchestrator = orchestrator_factory()
        except Exception:  # noqa: BLE001 - never fail shutdown
            return
        try:
            orchestrator.stop(timeout=10.0)
        except Exception:  # noqa: BLE001
            logger.debug("orchestrator stop failed", exc_info=True)

    _attach_static(app, static_dir if static_dir is not None else STATIC_DIR)
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ultron-orchestrator-server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    app = create_orchestrator_app(start=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    try:
        from ultron.orchestrator import reset_orchestrator

        reset_orchestrator()
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
