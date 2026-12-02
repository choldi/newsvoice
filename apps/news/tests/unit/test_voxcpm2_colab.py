"""Colab subprocess orchestration tests without a real runtime."""

from __future__ import annotations

import json
import subprocess

from src.voxcpm2_book import colab


class FakeProcess:
    def poll(self):
        return None

    def terminate(self):
        return None

    def wait(self, timeout=None):
        del timeout
        return 0

    def kill(self):
        return None


def test_session_payload_has_token_and_gpu_settings():
    payload = colab._session_payload(
        base_dir="/content/voxcpm2",
        token="token",
        model_id="openbmb/VoxCPM2",
        device="cuda:0",
        optimize=False,
        fake=True,
    )
    assert payload["token"] == "token"
    assert payload["device"] == "cuda:0"
    assert payload["fake"] is True


def test_up_runs_cli_sequence_and_reads_endpoint(tmp_path, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(colab, "colab_binary", lambda: "colab")
    monkeypatch.setattr(colab.secrets, "token_urlsafe", lambda _length: "token")

    def fake_run(args, *, timeout=300.0, check=True, stdin=None):
        del timeout, check, stdin
        calls.append(args)
        if args[0] == "download":
            target = tmp_path / "endpoint.json"
            target.write_text(
                json.dumps(
                    {
                        "base_url": "https://example.trycloudflare.com",
                        "token": "token",
                        "endpoint_id": "endpoint",
                    }
                ),
                encoding="utf-8",
            )
            assert str(target) == args[-1]
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(colab, "_run_command", fake_run)
    monkeypatch.setattr(colab.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())

    session = colab.up(name="test-session", session_dir=tmp_path, startup_timeout=5)
    try:
        assert session.endpoint["base_url"] == "https://example.trycloudflare.com"
        assert session.endpoint["token"] == "token"
        assert session.endpoint_path.is_file()
        assert (tmp_path / "session.json").is_file()
    finally:
        colab.close(session, stop_session=True)

    commands = [args[0] for args in calls]
    assert commands[:4] == ["new", "exec", "install", "upload"]
    assert "download" in commands
    assert calls[-1] == ["stop", "-s", "test-session"]
