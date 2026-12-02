"""Self-contained FastAPI server uploaded to the ephemeral Colab GPU."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import unicodedata
import wave
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

logger = logging.getLogger("voxcpm2_book.server")

DEFAULT_BASE_DIR = Path(os.environ.get("VOXCPM2_COLAB_DIR", "/content/voxcpm2"))
DEFAULT_MODEL = "openbmb/VoxCPM2"
MAX_REF_BYTES = 25 * 1024 * 1024
AUDIO_SUFFIXES = {
    ".wav",
    ".mp3",
    ".flac",
    ".m4a",
    ".mp4",
    ".webm",
    ".ogg",
    ".opus",
    ".aac",
    ".aiff",
}


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def normalize_voice_name(value: str) -> str:
    """Normalize a voice name to a safe server identifier."""
    ascii_value = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    normalized = re.sub(r"[^a-z0-9]+", "-", ascii_value.lower()).strip("-")[:64].strip("-")
    if not normalized:
        raise ValueError("voice name is required")
    return normalized


@dataclass(frozen=True)
class ServerSettings:
    """Runtime settings read from session.json or the environment."""

    base_dir: Path = DEFAULT_BASE_DIR
    host: str = "127.0.0.1"
    port: int = 8000
    model_id: str = DEFAULT_MODEL
    device: str = "cuda:0"
    optimize: bool = False
    fake: bool = False
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    max_text_chars: int = 4000

    @classmethod
    def from_mapping(cls, data: dict[str, Any] | None = None) -> ServerSettings:
        """Build settings from JSON, keeping safe defaults."""
        values = dict(data or {})
        device = str(values.get("device") or os.environ.get("VOXCPM2_DEVICE") or "cuda:0")
        token = str(values.get("token") or os.environ.get("VOXCPM2_TOKEN") or "")
        if not token:
            token = secrets.token_urlsafe(32)
        base_dir = Path(
            values.get("base_dir") or os.environ.get("VOXCPM2_COLAB_DIR") or DEFAULT_BASE_DIR
        )
        try:
            port = int(values.get("port") or os.environ.get("VOXCPM2_PORT") or 8000)
        except (TypeError, ValueError):
            port = 8000
        return cls(
            base_dir=base_dir,
            host=str(values.get("host") or "127.0.0.1"),
            port=port,
            model_id=str(values.get("model_id") or DEFAULT_MODEL),
            device=device,
            optimize=_truthy(values.get("optimize", False)),
            fake=_truthy(values.get("fake", os.environ.get("VOXCPM2_FAKE", "0"))),
            token=token,
            max_text_chars=int(values.get("max_text_chars") or 4000),
        )

    @classmethod
    def from_file(cls, path: str | Path) -> ServerSettings:
        """Read settings from session.json."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("session.json must contain an object")
        return cls.from_mapping(data)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "wb") as handle_obj:
            handle_obj.write(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / float(handle.getframerate() or 1)


class VoiceStore:
    """Reference voices persisted under <base_dir>/voices."""

    def __init__(self, base_dir: str | Path) -> None:
        self.root = Path(base_dir) / "voices"
        self.root.mkdir(parents=True, exist_ok=True)

    def _voice_dir(self, voice_id: str) -> Path:
        safe = normalize_voice_name(voice_id)
        return self.root / safe

    def _read_meta(self, voice_id: str) -> dict[str, Any] | None:
        try:
            data = json.loads((self._voice_dir(voice_id) / "meta.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, OSError):
            return None
        return data if isinstance(data, dict) else None

    def get(self, voice_id: str) -> dict[str, Any] | None:
        """Return a voice's metadata and absolute reference path."""
        meta = self._read_meta(voice_id)
        if not meta:
            return None
        ref_path = self._voice_dir(voice_id) / "ref.wav"
        if not ref_path.is_file():
            return None
        enriched = dict(meta)
        enriched["ref_path"] = str(ref_path)
        return enriched

    def list(self) -> list[dict[str, Any]]:
        """Return all valid voice metadata entries."""
        voices: list[dict[str, Any]] = []
        for meta_path in sorted(self.root.glob("*/meta.json")):
            meta = self._read_meta(meta_path.parent.name)
            if meta and (meta_path.parent / "ref.wav").is_file():
                voices.append(meta)
        return sorted(voices, key=lambda item: str(item.get("name") or ""))

    def _normalise_audio(self, data: bytes, suffix: str, target: Path) -> None:
        suffix = suffix.lower()
        if suffix not in AUDIO_SUFFIXES:
            suffix = ".bin"
        ffmpeg = shutil.which("ffmpeg")
        with tempfile.TemporaryDirectory(prefix="voxcpm2-ref-", dir=str(self.root)) as tmp:
            raw = Path(tmp) / f"input{suffix}"
            raw.write_bytes(data)
            if ffmpeg:
                result = subprocess.run(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        str(raw),
                        "-ac",
                        "1",
                        "-ar",
                        "24000",
                        "-c:a",
                        "pcm_s16le",
                        str(target),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if result.returncode != 0:
                    detail = (result.stderr or "").strip()
                    raise ValueError(f"ffmpeg rejected reference audio: {detail}")
                return
            if suffix != ".wav":
                raise ValueError("ffmpeg is required for non-WAV reference audio")
            target.write_bytes(data)
            try:
                _wav_duration(target)
            except (wave.Error, EOFError) as exc:
                raise ValueError(f"invalid WAV reference audio: {exc}") from exc

    def register(
        self,
        *,
        name: str,
        ref_text: str,
        data: bytes,
        suffix: str,
        kind: str,
    ) -> dict[str, Any]:
        """Register or replace a reference voice and return its metadata."""
        if not data:
            raise ValueError("reference audio is empty")
        if len(data) > MAX_REF_BYTES:
            raise ValueError(f"reference audio exceeds {MAX_REF_BYTES} bytes")
        transcript = (ref_text or "").strip()
        if not transcript:
            raise ValueError("reference transcript is required")
        if len(transcript) > 4000:
            raise ValueError("reference transcript is too long")
        voice_id = normalize_voice_name(name)
        voice_dir = self._voice_dir(voice_id)
        voice_dir.mkdir(parents=True, exist_ok=True)
        target = voice_dir / "ref.wav"
        self._normalise_audio(data, suffix, target)
        fingerprint = hashlib.sha256(
            target.read_bytes() + b"\x1f" + transcript.encode("utf-8")
        ).hexdigest()
        with wave.open(str(target), "rb") as handle:
            sample_rate = handle.getframerate()
            duration = handle.getnframes() / float(sample_rate or 1)
        meta: dict[str, Any] = {
            "voice_id": voice_id,
            "name": voice_id,
            "kind": (kind or "narrator").strip() or "narrator",
            "ref_text": transcript,
            "fingerprint": fingerprint,
            "duration_s": round(duration, 3),
            "sample_rate": sample_rate,
            "created_at": _utc_now(),
        }
        _atomic_write(
            voice_dir / "meta.json",
            (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode(),
        )
        return meta


class FakeEngine:
    """Deterministic silent WAV generator used by tests and fake mode."""

    loaded = True
    sample_rate = 24000
    device = "fake"

    def load(self) -> None:
        """No-op for the fake engine."""
        return None

    def info(self) -> dict[str, Any]:
        """Return fake runtime information."""
        return {"device": "fake", "gpu": "fake", "vram_free_mb": 0}

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        ref_path: str,
        ref_text: str,
        cfg_value: float,
        inference_timesteps: int,
        num_candidates: int,
        language: str | None,
        seed: int | None,
        normalize: bool,
    ) -> bytes:
        """Generate a short quiet tone so HTTP and chunk tests stay offline."""
        del voice_id, ref_path, ref_text, cfg_value, inference_timesteps, language, seed, normalize
        duration = min(2.0, max(0.2, len(text) * 0.012))
        frames = int(self.sample_rate * duration)
        amplitude = 1200 if num_candidates > 0 else 0
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(self.sample_rate)
            samples = bytearray()
            for index in range(frames):
                value = int(amplitude * math.sin(2 * math.pi * 220 * index / self.sample_rate))
                samples.extend(int(value).to_bytes(2, "little", signed=True))
            handle.writeframes(bytes(samples))
        return buffer.getvalue()


class VoxCPM2Engine:
    """Lazy VoxCPM2 engine pinned to one CUDA device."""

    def __init__(self, settings: ServerSettings) -> None:
        self.settings = settings
        self.loaded = False
        self.sample_rate = 24000
        self.device = settings.device
        self._model: Any = None

    def load(self) -> None:
        """Load the model on the requested GPU."""
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA is required for VoxCPM2 book rendering")
        torch.cuda.set_device(torch.device(self.settings.device))
        from voxcpm import VoxCPM

        self._model = VoxCPM.from_pretrained(
            self.settings.model_id,
            load_denoiser=False,
            device=self.settings.device,
            optimize=self.settings.optimize,
        )
        self.sample_rate = int(getattr(self._model.tts_model, "sample_rate", 24000))
        self.loaded = True
        logger.info(
            "voxcpm2_loaded model=%s device=%s",
            self.settings.model_id,
            self.settings.device,
        )

    def info(self) -> dict[str, Any]:
        """Return GPU and model information for /health."""
        payload: dict[str, Any] = {
            "device": self.settings.device,
            "gpu": "",
            "vram_free_mb": 0,
            "model_id": self.settings.model_id,
            "sample_rate": self.sample_rate,
        }
        if self.settings.fake:
            payload["gpu"] = "fake"
            return payload
        try:
            import torch

            index = torch.device(self.settings.device).index or 0
            payload["gpu"] = torch.cuda.get_device_name(index)
            free, total = torch.cuda.mem_get_info(index)
            payload["vram_free_mb"] = int(free // (1024 * 1024))
            payload["vram_total_mb"] = int(total // (1024 * 1024))
        except Exception as exc:
            payload["gpu_error"] = str(exc)
        return payload

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        ref_path: str,
        ref_text: str,
        cfg_value: float,
        inference_timesteps: int,
        num_candidates: int,
        language: str | None,
        seed: int | None,
        normalize: bool,
    ) -> bytes:
        """Run VoxCPM2 and return a 16-bit WAV payload."""
        del voice_id, language
        import numpy as np
        import soundfile as sf
        import torch

        if self._model is None:
            raise RuntimeError("model is not loaded")
        candidates: list[Any] = []
        with torch.inference_mode():
            for index in range(max(1, num_candidates)):
                candidate_seed = seed + index if seed is not None else None
                candidates.append(
                    self._model.generate(
                        text=text,
                        prompt_wav_path=ref_path,
                        prompt_text=ref_text,
                        cfg_value=cfg_value,
                        inference_timesteps=inference_timesteps,
                        normalize=normalize,
                        seed=candidate_seed,
                        retry_badcase=True,
                    )
                )
        best = max(candidates, key=lambda wav: float(np.sqrt(np.mean(np.square(wav)))))
        buffer = io.BytesIO()
        sf.write(buffer, best, self.sample_rate, format="WAV", subtype="PCM_16")
        return buffer.getvalue()


class TTSRequest(BaseModel):
    """JSON body for POST /tts."""

    text: str = Field(min_length=1)
    voice_id: str = Field(min_length=1)
    cfg_value: float = Field(default=2.0, ge=0.0, le=10.0)
    inference_timesteps: int = Field(default=10, ge=1, le=50)
    num_candidates: int = Field(default=1, ge=1, le=4)
    language: str | None = None
    seed: int | None = None
    normalize: bool = False


def _extract_token(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def create_app(
    settings: ServerSettings | None = None,
    engine: Any | None = None,
) -> FastAPI:
    """Build the FastAPI application."""
    resolved = settings or ServerSettings.from_mapping()
    store = VoiceStore(resolved.base_dir)
    runtime = engine or (FakeEngine() if resolved.fake else VoxCPM2Engine(resolved))
    state: dict[str, Any] = {"load_error": "", "load_task": None}

    async def _load_model() -> None:
        try:
            await asyncio.to_thread(runtime.load)
        except Exception as exc:
            state["load_error"] = str(exc)
            logger.exception("voxcpm2_load_failed")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not getattr(runtime, "loaded", False):
            state["load_task"] = asyncio.create_task(_load_model())
        yield

    app = FastAPI(title="VoxCPM2 Book Server", version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.store = store
    app.state.engine = runtime
    app.state.tts_lock = asyncio.Lock()

    async def require_token(request: Request) -> None:
        candidate = _extract_token(request)
        if not candidate or not secrets.compare_digest(candidate, resolved.token):
            raise HTTPException(
                status_code=401,
                detail="invalid or missing session token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.get("/health/live")
    async def health_live() -> dict[str, Any]:
        return {"status": "live", "fake": resolved.fake, "time": _utc_now()}

    @app.get("/health", dependencies=[Depends(require_token)])
    async def health() -> dict[str, Any]:
        loaded = bool(getattr(runtime, "loaded", False))
        if not loaded:
            detail = state["load_error"] or "model is loading"
            raise HTTPException(status_code=503, detail=detail)
        return {
            "status": "ok",
            "model_loaded": True,
            "model_id": resolved.model_id,
            "fake": resolved.fake,
            "sample_rate": int(getattr(runtime, "sample_rate", 24000)),
            "runtime": runtime.info(),
            "time": _utc_now(),
        }

    @app.post("/voices/clone", dependencies=[Depends(require_token)])
    async def clone_voice(
        name: str = Form(...),
        ref_text: str = Form(...),
        kind: str = Form("narrator"),
        ref_audio: UploadFile = File(...),
    ) -> JSONResponse:
        data = await ref_audio.read(MAX_REF_BYTES + 1)
        if len(data) > MAX_REF_BYTES:
            raise HTTPException(status_code=413, detail="reference audio is too large")
        suffix = Path(ref_audio.filename or "ref.wav").suffix
        try:
            meta = await asyncio.to_thread(
                store.register,
                name=name,
                ref_text=ref_text,
                data=data,
                suffix=suffix,
                kind=kind,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(meta)

    @app.get("/voices", dependencies=[Depends(require_token)])
    async def list_voices() -> dict[str, Any]:
        return {"voices": store.list()}

    @app.post("/tts", dependencies=[Depends(require_token)])
    async def tts(payload: TTSRequest) -> Response:
        if not bool(getattr(runtime, "loaded", False)):
            detail = state["load_error"] or "model is loading"
            raise HTTPException(status_code=503, detail=detail)
        text = payload.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        if len(text) > resolved.max_text_chars:
            raise HTTPException(
                status_code=413,
                detail=f"text exceeds {resolved.max_text_chars} characters",
            )
        voice = store.get(payload.voice_id)
        if voice is None:
            raise HTTPException(status_code=404, detail=f"unknown voice: {payload.voice_id}")
        async with app.state.tts_lock:
            try:
                audio = await asyncio.to_thread(
                    runtime.synthesize,
                    text=text,
                    voice_id=str(voice["voice_id"]),
                    ref_path=str(voice["ref_path"]),
                    ref_text=str(voice["ref_text"]),
                    cfg_value=payload.cfg_value,
                    inference_timesteps=payload.inference_timesteps,
                    num_candidates=max(1, payload.num_candidates),
                    language=payload.language,
                    seed=payload.seed,
                    normalize=payload.normalize,
                )
            except Exception as exc:
                logger.exception("voxcpm2_tts_failed")
                raise HTTPException(status_code=500, detail=f"TTS failed: {exc}") from exc
        headers = {
            "X-VoxCPM2-Voice": str(voice["voice_id"]),
            "X-VoxCPM2-Sample-Rate": str(getattr(runtime, "sample_rate", 24000)),
            "X-VoxCPM2-Model": resolved.model_id,
        }
        return Response(content=audio, media_type="audio/wav", headers=headers)

    return app


def main() -> None:
    """Run the server directly from a session.json or environment variables."""
    import uvicorn

    session = Path(os.environ.get("VOXCPM2_SESSION", DEFAULT_BASE_DIR / "session.json"))
    settings = (
        ServerSettings.from_file(session) if session.is_file() else ServerSettings.from_mapping()
    )
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
