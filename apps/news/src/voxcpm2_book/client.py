"""HTTP client for the ephemeral VoxCPM2 Colab server."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx


class ClientError(RuntimeError):
    """A VoxCPM2 server request failed."""


class AuthError(ClientError):
    """The server rejected the session token."""


class ServiceUnavailableError(ClientError):
    """The server is up but the model is not ready."""


class TransientClientError(ClientError):
    """A network or 5xx failure that may succeed after a session restart."""


def load_endpoint(path: str | Path) -> dict[str, Any]:
    """Read and validate an endpoint.json downloaded from Colab.

    Raises:
        ClientError: When the file is missing or malformed.
    """
    endpoint_path = Path(path).expanduser()
    try:
        data = json.loads(endpoint_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ClientError(f"endpoint file not found: {endpoint_path}") from exc
    except ValueError as exc:
        raise ClientError(f"invalid endpoint JSON: {endpoint_path}") from exc
    if not isinstance(data, dict):
        raise ClientError("endpoint JSON must be an object")
    for key in ("base_url", "token"):
        if not str(data.get(key) or "").strip():
            raise ClientError(f"endpoint JSON missing {key!r}")
    return data


class VoxCPM2Client:
    """Async client with bounded retries for one Colab session."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 600.0,
        max_retries: int = 4,
        retry_backoff: float = 1.5,
        endpoint_id: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        normalized = base_url.rstrip("/")
        if not normalized.startswith(("http://", "https://")):
            raise ClientError(f"base_url must be http(s): {base_url!r}")
        self.base_url = normalized
        self.token = token
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self.endpoint_id = endpoint_id
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "X-API-Key": token,
                "User-Agent": "voxcpm2-book/0.1",
            },
            timeout=httpx.Timeout(timeout, connect=20.0),
            follow_redirects=True,
            transport=transport,
        )

    @classmethod
    def from_endpoint_file(cls, path: str | Path, **kwargs: Any) -> VoxCPM2Client:
        """Build a client from a downloaded endpoint.json."""
        data = load_endpoint(path)
        return cls(
            str(data["base_url"]),
            str(data["token"]),
            endpoint_id=str(data.get("endpoint_id") or ""),
            **kwargs,
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._http.aclose()

    async def __aenter__(self) -> VoxCPM2Client:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _url(self, path: str) -> str:
        return path if path.startswith("/") else f"/{path}"

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        detail = response.text.strip()[:500]
        if response.status_code in {401, 403}:
            raise AuthError(f"server rejected token (HTTP {response.status_code}): {detail}")
        if response.status_code == 503:
            raise ServiceUnavailableError(f"model not ready: {detail}")
        raise ClientError(f"HTTP {response.status_code}: {detail}")

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._http.request(method, self._url(path), **kwargs)
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_error = exc
            else:
                if response.status_code not in {429, 500, 502, 503, 504}:
                    self._raise_for_status(response)
                    return response
                last_error = TransientClientError(
                    f"HTTP {response.status_code}: {response.text.strip()[:500]}"
                )
            if attempt >= self.max_retries:
                break
            await asyncio.sleep(self.retry_backoff * (2**attempt))
        if isinstance(last_error, ClientError):
            raise last_error
        raise TransientClientError(
            f"request failed after {self.max_retries + 1} attempts: {last_error}"
        )

    async def health(self) -> dict[str, Any]:
        """Return the authenticated health payload."""
        response = await self._request("GET", "/health")
        try:
            data = response.json()
        except ValueError as exc:
            raise ClientError("health response was not JSON") from exc
        if not isinstance(data, dict):
            raise ClientError("health response must be an object")
        return data

    async def wait_ready(self, timeout: float = 900.0, interval: float = 5.0) -> dict[str, Any]:
        """Poll ``/health`` until the model is loaded or the deadline passes."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(1.0, timeout)
        last_error: Exception | None = None
        while loop.time() < deadline:
            try:
                data = await self.health()
            except AuthError:
                raise
            except ServiceUnavailableError as exc:
                last_error = exc
            except ClientError as exc:
                last_error = exc
            else:
                if bool(data.get("model_loaded")):
                    return data
                last_error = ServiceUnavailableError("model still loading")
            await asyncio.sleep(interval)
        raise ServiceUnavailableError(f"model not ready before timeout: {last_error}")

    async def list_voices(self) -> list[dict[str, Any]]:
        """Return the voices currently registered on the server."""
        response = await self._request("GET", "/voices")
        try:
            data = response.json()
        except ValueError as exc:
            raise ClientError("voices response was not JSON") from exc
        voices = data.get("voices") if isinstance(data, dict) else None
        if not isinstance(voices, list):
            raise ClientError("voices response missing list")
        return [voice for voice in voices if isinstance(voice, dict)]

    async def clone_voice(
        self,
        *,
        name: str,
        ref_text: str,
        ref_path: str | Path,
        kind: str = "narrator",
    ) -> dict[str, Any]:
        """Register or replace a reference voice on the server."""
        path = Path(ref_path)
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise ClientError(f"could not read reference audio: {path}") from exc
        files = {"ref_audio": (path.name, payload, "application/octet-stream")}
        data = {"name": name, "ref_text": ref_text, "kind": kind}
        response = await self._request("POST", "/voices/clone", data=data, files=files)
        try:
            body = response.json()
        except ValueError as exc:
            raise ClientError("clone response was not JSON") from exc
        if not isinstance(body, dict) or not str(body.get("voice_id") or ""):
            raise ClientError("clone response missing voice_id")
        return body

    async def tts(
        self,
        text: str,
        voice_id: str,
        *,
        language: str | None = None,
        cfg_value: float = 2.0,
        inference_timesteps: int = 10,
        num_candidates: int = 1,
        seed: int | None = None,
        normalize: bool = False,
    ) -> bytes:
        """Synthesize one chunk and return its WAV bytes."""
        payload = {
            "text": text,
            "voice_id": voice_id,
            "language": language,
            "cfg_value": cfg_value,
            "inference_timesteps": inference_timesteps,
            "num_candidates": num_candidates,
            "seed": seed,
            "normalize": normalize,
        }
        response = await self._request("POST", "/tts", json=payload)
        if not response.content:
            raise ClientError("TTS response was empty")
        content_type = response.headers.get("content-type", "")
        if "audio" not in content_type and "octet-stream" not in content_type:
            raise ClientError(f"unexpected TTS content-type: {content_type or 'missing'}")
        return response.content
