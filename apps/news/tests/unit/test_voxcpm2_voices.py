"""Local reference voice registry tests."""

from __future__ import annotations

import io
import wave

import pytest

from src.voxcpm2_book.voices import (
    VoiceRegistryError,
    add_voice,
    list_voices,
    load_voice,
    normalize_name,
)


def wav_bytes() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24000)
        handle.writeframes(b"\x00\x00" * 2400)
    return buffer.getvalue()


def test_normalize_name_strips_accents_and_symbols():
    assert normalize_name("Narrador Principal") == "narrador-principal"
    assert normalize_name("Niño / Child") == "nino-child"
    with pytest.raises(VoiceRegistryError):
        normalize_name("!!!")


def test_add_load_and_list_voices(tmp_path):
    ref = tmp_path / "ref.wav"
    ref.write_bytes(wav_bytes())
    voice = add_voice(tmp_path / "voices", "Narrador Principal", ref, "Hola mundo")
    assert voice.name == "narrador-principal"
    assert voice.ref_path.exists()
    assert voice.ref_path != ref

    loaded = load_voice(tmp_path / "voices", "Narrador Principal")
    assert loaded == voice
    assert list_voices(tmp_path / "voices") == [voice]


def test_add_voice_requires_transcript_and_known_audio(tmp_path):
    ref = tmp_path / "ref.wav"
    ref.write_bytes(wav_bytes())
    with pytest.raises(VoiceRegistryError):
        add_voice(tmp_path / "voices", "narrator", ref, "  ")

    bad = tmp_path / "ref.exe"
    bad.write_bytes(b"x")
    with pytest.raises(VoiceRegistryError):
        add_voice(tmp_path / "voices", "narrator", bad, "Hola")


def test_load_missing_voice_is_a_registry_error(tmp_path):
    with pytest.raises(VoiceRegistryError):
        load_voice(tmp_path, "missing")
