"""CLI orchestration tests for transient Colab session recovery."""

from __future__ import annotations

from types import SimpleNamespace

from src.voxcpm2_book import cli
from src.voxcpm2_book.client import TransientClientError


class FakeClient:
    base_url = "https://example.test"

    def __init__(self) -> None:
        self.closed = 0

    async def wait_ready(self, timeout):
        del timeout
        return {"model_loaded": True}

    async def aclose(self):
        self.closed += 1


async def test_run_render_restarts_once_after_transient_failure(monkeypatch):
    clients: list[FakeClient] = []
    opened = 0
    closed_sessions: list[object] = []
    rendered = 0

    def fake_open(args):
        nonlocal opened
        del args
        opened += 1
        client = FakeClient()
        clients.append(client)
        return SimpleNamespace(name="session"), client

    async def fake_render(**kwargs):
        nonlocal rendered
        rendered += 1
        if rendered == 1:
            raise TransientClientError("tunnel closed")
        return SimpleNamespace(
            output_path="/tmp/book.m4b",
            chapters=1,
            chunks=2,
        )

    monkeypatch.setattr(cli, "_job_from_args", lambda args, create: SimpleNamespace())
    monkeypatch.setattr(cli, "_ensure_plan", lambda args, job: _async_plan())
    monkeypatch.setattr(cli, "_load_voice_map", lambda names, voices_dir: {"narrator": object()})
    monkeypatch.setattr(cli, "_open_client", fake_open)
    monkeypatch.setattr(cli, "_render_config", lambda args, job: object())
    monkeypatch.setattr(cli, "render", fake_render)
    monkeypatch.setattr(
        cli.colab_mod, "close", lambda session, stop_session: closed_sessions.append(session)
    )

    args = SimpleNamespace(
        job="job",
        endpoint_file="",
        keep_session=False,
        cast="",
        narrator="narrator",
        female="",
        male="",
        child="",
        voices_dir="voices",
        language="es",
        wait_timeout=1,
    )
    assert await cli._run_render(args) == 0
    assert opened == 2
    assert rendered == 2
    assert len(closed_sessions) == 2
    assert all(client.closed == 1 for client in clients)


async def _async_plan():
    return object()
