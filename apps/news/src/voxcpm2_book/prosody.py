"""FFmpeg-based speed and pitch post-processing for VoxCPM2 chunks."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
from pathlib import Path

from src.core.audio import CANONICAL_FORMAT, AudioError, wav_format


class ProsodyError(RuntimeError):
    """FFmpeg is missing or a prosody filter failed."""


def ffmpeg_path() -> str | None:
    """Return the ffmpeg executable path, if installed."""
    return shutil.which("ffmpeg")


def ffmpeg_filters() -> set[str]:
    """Return the names of the filters available in the local ffmpeg build."""
    binary = ffmpeg_path()
    if binary is None:
        return set()
    try:
        result = subprocess.run(
            [binary, "-hide_banner", "-filters"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    names: set[str] = set()
    for line in result.stdout.splitlines()[4:]:
        parts = line.split()
        if len(parts) >= 2:
            names.add(parts[1])
    return names


def doctor() -> dict[str, object]:
    """Report whether the prosody dependencies are available."""
    binary = ffmpeg_path()
    filters = ffmpeg_filters() if binary else set()
    return {
        "ffmpeg": binary or "",
        "atempo": "atempo" in filters,
        "rubberband": "rubberband" in filters,
    }


async def _run_ffmpeg(args: list[str], data: bytes, timeout: int = 300) -> bytes:
    binary = ffmpeg_path()
    if binary is None:
        raise ProsodyError("ffmpeg not found")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "in.wav"
        target = Path(tmp) / "out.wav"
        source.write_bytes(data)
        command = [
            binary,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            *args,
            str(target),
        ]
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise ProsodyError("ffmpeg not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise ProsodyError("ffmpeg timed out") from exc
        if result.returncode != 0:
            detail = (result.stderr or "").strip()
            raise ProsodyError(f"ffmpeg failed: {detail}")
        if not target.exists() or target.stat().st_size == 0:
            raise ProsodyError("ffmpeg produced no output")
        return target.read_bytes()


async def to_canonical_wav(audio: bytes) -> bytes:
    """Resample an engine payload to the project's 24 kHz mono WAV format."""
    try:
        if wav_format(audio) == CANONICAL_FORMAT:
            return audio
    except AudioError:
        pass
    return await _run_ffmpeg(
        [
            "-ac",
            str(CANONICAL_FORMAT.channels),
            "-ar",
            str(CANONICAL_FORMAT.framerate),
            "-c:a",
            "pcm_s16le",
        ],
        audio,
    )


async def apply_atempo(audio: bytes, speed: float) -> bytes:
    """Change narration speed while preserving pitch.

    Args:
        audio: WAV payload.
        speed: Speaking-rate multiplier in ``[0.5, 2.0]``.

    Returns:
        Filtered WAV bytes.

    Raises:
        ProsodyError: When the filter is unavailable or ffmpeg fails.
    """
    if abs(speed - 1.0) < 1e-6:
        return audio
    if not 0.5 <= speed <= 2.0:
        raise ProsodyError(f"speed out of range: {speed}")
    return await _run_ffmpeg(["-filter:a", f"atempo={speed:.6g}"], audio)


async def apply_pitch(audio: bytes, semitones: float, formant_preserve: bool = True) -> bytes:
    """Shift pitch with rubberband.

    Args:
        audio: WAV payload.
        semitones: Pitch shift in semitones.
        formant_preserve: Keep formants when True; shift them when False.

    Returns:
        Filtered WAV bytes.

    Raises:
        ProsodyError: When the filter is unavailable or ffmpeg fails.
    """
    if abs(semitones) < 1e-6:
        return audio
    if abs(semitones) > 12.0:
        raise ProsodyError(f"pitch out of range: {semitones}")
    formant = "preserved" if formant_preserve else "shifted"
    return await _run_ffmpeg(
        ["-filter:a", f"rubberband=pitch={semitones:.6g}:formant={formant}"],
        audio,
    )


async def postprocess(
    audio: bytes,
    *,
    speed: float = 1.0,
    pitch_semitones: float = 0.0,
    formant_preserve: bool = True,
) -> bytes:
    """Apply speed, pitch and canonical-format conversion in order."""
    processed = await apply_atempo(audio, speed)
    processed = await apply_pitch(processed, pitch_semitones, formant_preserve)
    return await to_canonical_wav(processed)
