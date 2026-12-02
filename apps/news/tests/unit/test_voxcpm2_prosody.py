"""FFmpeg prosody post-processing tests."""

from __future__ import annotations

import io
import wave

import pytest

from src.core.audio import CANONICAL_FORMAT, wav_format
from src.voxcpm2_book import prosody


def wav_bytes(rate: int = 24000, seconds: float = 0.25) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x01\x00" * int(rate * seconds))
    return buffer.getvalue()


pytestmark = pytest.mark.skipif(
    prosody.ffmpeg_path() is None,
    reason="ffmpeg is required for prosody tests",
)


def test_doctor_reports_ffmpeg_filters():
    report = prosody.doctor()
    assert report["ffmpeg"]
    assert report["atempo"] is True


async def test_postprocess_is_noop_for_neutral_canonical_audio():
    audio = wav_bytes()
    processed = await prosody.postprocess(audio, speed=1.0, pitch_semitones=0.0)
    assert processed == audio


async def test_to_canonical_wav_resamples_to_24khz_mono():
    processed = await prosody.to_canonical_wav(wav_bytes(rate=16000))
    assert wav_format(processed) == CANONICAL_FORMAT


async def test_atempo_changes_duration():
    audio = wav_bytes(seconds=0.5)
    processed = await prosody.apply_atempo(audio, 1.1)
    with wave.open(io.BytesIO(audio), "rb") as original:
        original_frames = original.getnframes()
    with wave.open(io.BytesIO(processed), "rb") as changed:
        changed_frames = changed.getnframes()
    assert changed_frames < original_frames


async def test_out_of_range_filters_are_rejected():
    with pytest.raises(prosody.ProsodyError):
        await prosody.apply_atempo(wav_bytes(), 4.0)
    with pytest.raises(prosody.ProsodyError):
        await prosody.apply_pitch(wav_bytes(), 20.0)
