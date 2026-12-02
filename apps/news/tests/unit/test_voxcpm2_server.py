"""Contract tests for the self-contained VoxCPM2 Colab server."""

from __future__ import annotations

import io
import wave

from fastapi.testclient import TestClient

from src.voxcpm2_book.server import ServerSettings, create_app


def wav_bytes(seconds: float = 0.25, rate: int = 24000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x01\x00" * int(rate * seconds))
    return buffer.getvalue()


def build_client(tmp_path, **overrides):
    settings = ServerSettings.from_mapping(
        {
            "base_dir": str(tmp_path / "colab"),
            "token": "secret-token",
            "fake": True,
            **overrides,
        }
    )
    return TestClient(create_app(settings))


def auth() -> dict[str, str]:
    return {"Authorization": "Bearer secret-token"}


def test_health_live_is_public_and_health_requires_token(tmp_path):
    with build_client(tmp_path) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health").status_code == 401
        response = client.get("/health", headers=auth())
        assert response.status_code == 200
        assert response.json()["model_loaded"] is True
        assert response.json()["fake"] is True


def test_clone_list_and_tts_contract(tmp_path):
    with build_client(tmp_path) as client:
        response = client.post(
            "/voices/clone",
            headers=auth(),
            data={"name": "Narrador Principal", "ref_text": "Hola mundo", "kind": "narrator"},
            files={"ref_audio": ("ref.wav", wav_bytes(), "audio/wav")},
        )
        assert response.status_code == 200
        meta = response.json()
        assert meta["voice_id"] == "narrador-principal"
        assert meta["sample_rate"] == 24000
        assert len(meta["fingerprint"]) == 64

        voices = client.get("/voices", headers=auth()).json()["voices"]
        assert [voice["voice_id"] for voice in voices] == ["narrador-principal"]
        assert "ref_path" not in voices[0]

        tts = client.post(
            "/tts",
            headers=auth(),
            json={"text": "Hola mundo", "voice_id": meta["voice_id"]},
        )
        assert tts.status_code == 200
        assert tts.headers["content-type"].startswith("audio/wav")
        with wave.open(io.BytesIO(tts.content), "rb") as handle:
            assert handle.getframerate() == 24000
            assert handle.getnframes() > 0
        assert tts.headers["x-voxcpm2-voice"] == "narrador-principal"


def test_unknown_voice_and_oversized_text_are_rejected(tmp_path):
    with build_client(tmp_path, max_text_chars=10) as client:
        client.post(
            "/voices/clone",
            headers=auth(),
            data={"name": "narrator", "ref_text": "Hola"},
            files={"ref_audio": ("ref.wav", wav_bytes(), "audio/wav")},
        )
        missing = client.post(
            "/tts",
            headers=auth(),
            json={"text": "Hola", "voice_id": "missing"},
        )
        assert missing.status_code == 404
        oversized = client.post(
            "/tts",
            headers=auth(),
            json={"text": "Este texto es demasiado largo", "voice_id": "narrator"},
        )
        assert oversized.status_code == 413


def test_x_api_key_authentication_works(tmp_path):
    with build_client(tmp_path) as client:
        response = client.get("/health", headers={"X-API-Key": "secret-token"})
        assert response.status_code == 200


def test_clone_rejects_missing_transcript(tmp_path):
    with build_client(tmp_path) as client:
        response = client.post(
            "/voices/clone",
            headers=auth(),
            data={"name": "narrator", "ref_text": "   "},
            files={"ref_audio": ("ref.wav", wav_bytes(), "audio/wav")},
        )
        assert response.status_code == 400
