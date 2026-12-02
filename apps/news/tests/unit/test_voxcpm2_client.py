"""HTTP contract, auth and retry tests for the VoxCPM2 client."""

from __future__ import annotations

import json

import httpx
import pytest

from src.voxcpm2_book.client import (
    AuthError,
    ClientError,
    VoxCPM2Client,
    load_endpoint,
)


def test_load_endpoint_validates_files(tmp_path):
    missing = tmp_path / "missing.json"
    with pytest.raises(ClientError):
        load_endpoint(missing)

    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ClientError):
        load_endpoint(bad)

    incomplete = tmp_path / "incomplete.json"
    incomplete.write_text(json.dumps({"base_url": "https://x"}), encoding="utf-8")
    with pytest.raises(ClientError):
        load_endpoint(incomplete)

    good = tmp_path / "good.json"
    good.write_text(
        json.dumps({"base_url": "https://x", "token": "t", "endpoint_id": "id"}),
        encoding="utf-8",
    )
    assert load_endpoint(good)["token"] == "t"


async def test_health_and_tts_send_auth_and_parse_audio():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"model_loaded": True})
        return httpx.Response(200, content=b"RIFFdata", headers={"content-type": "audio/wav"})

    transport = httpx.MockTransport(handler)
    client = VoxCPM2Client(
        "https://example.test",
        "secret",
        transport=transport,
        max_retries=0,
    )
    try:
        assert (await client.health())["model_loaded"] is True
        audio = await client.tts("Hola", "narrator")
        assert audio == b"RIFFdata"
    finally:
        await client.aclose()

    assert requests[0].headers["authorization"] == "Bearer secret"
    assert requests[1].headers["x-api-key"] == "secret"
    assert json.loads(requests[1].content)["text"] == "Hola"


async def test_auth_errors_are_not_retried():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, text="nope")

    client = VoxCPM2Client(
        "https://example.test",
        "bad",
        transport=httpx.MockTransport(handler),
        max_retries=4,
    )
    try:
        with pytest.raises(AuthError):
            await client.health()
    finally:
        await client.aclose()
    assert calls == 1


async def test_transient_500_is_retried():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(500, text="oops")
        return httpx.Response(200, json={"model_loaded": True})

    client = VoxCPM2Client(
        "https://example.test",
        "secret",
        transport=httpx.MockTransport(handler),
        max_retries=2,
        retry_backoff=0,
    )
    try:
        assert (await client.health())["model_loaded"] is True
    finally:
        await client.aclose()
    assert calls == 2


async def test_wait_ready_polls_until_model_is_loaded():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, text="loading")
        return httpx.Response(200, json={"model_loaded": True})

    client = VoxCPM2Client(
        "https://example.test",
        "secret",
        transport=httpx.MockTransport(handler),
        max_retries=0,
        retry_backoff=0,
    )
    try:
        assert (await client.wait_ready(timeout=5, interval=0.01))["model_loaded"] is True
    finally:
        await client.aclose()
    assert calls >= 2


async def test_clone_voice_sends_multipart_and_returns_metadata(tmp_path):
    ref = tmp_path / "ref.wav"
    ref.write_bytes(b"fake")

    def handler(request: httpx.Request) -> httpx.Response:
        assert b'name="name"' in request.content
        assert b'name="ref_text"' in request.content
        return httpx.Response(
            200,
            json={"voice_id": "narrator", "fingerprint": "abc"},
        )

    client = VoxCPM2Client(
        "https://example.test",
        "secret",
        transport=httpx.MockTransport(handler),
        max_retries=0,
    )
    try:
        meta = await client.clone_voice(
            name="narrator",
            ref_text="Hola",
            ref_path=ref,
        )
    finally:
        await client.aclose()
    assert meta["voice_id"] == "narrator"


async def test_wait_ready_raises_auth_error_without_waiting():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, text="nope")

    client = VoxCPM2Client(
        "https://example.test",
        "bad",
        transport=httpx.MockTransport(handler),
        max_retries=0,
    )
    try:
        with pytest.raises(AuthError):
            await client.wait_ready(timeout=5, interval=0.01)
    finally:
        await client.aclose()
    assert calls == 1
