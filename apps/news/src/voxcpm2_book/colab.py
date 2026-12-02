"""Thin orchestration around the official Google Colab CLI."""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from src.voxcpm2_book.client import load_endpoint

PACKAGE_DIR = Path(__file__).resolve().parent
SERVER_FILE = PACKAGE_DIR / "server.py"
BOOTSTRAP_FILE = PACKAGE_DIR / "serve_colab.py"
REQUIREMENTS_FILE = PACKAGE_DIR / "colab_requirements.txt"
REMOTE_BASE_DIR = "/content/voxcpm2"


class ColabError(RuntimeError):
    """The Colab CLI failed or a session could not be reached."""


@dataclass
class ColabSession:
    """One live Colab session plus its local orchestration state."""

    name: str
    endpoint: dict[str, Any]
    token: str
    session_dir: Path
    remote_base_dir: str = REMOTE_BASE_DIR
    process: subprocess.Popen[str] | None = None
    log_handle: IO[str] | None = field(default=None, repr=False)
    owned: bool = True

    @property
    def log_path(self) -> Path:
        return self.session_dir / "colab-exec.log"

    @property
    def endpoint_path(self) -> Path:
        return self.session_dir / "endpoint.json"


def colab_binary() -> str:
    """Return the official Colab CLI executable, if installed."""
    found = shutil.which("colab")
    if found is None:
        raise ColabError("official 'colab' CLI not found; install google-colab-cli")
    return found


def _run_command(
    args: list[str],
    *,
    timeout: float = 300.0,
    check: bool = True,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [colab_binary(), *args]
    try:
        result = subprocess.run(
            command,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ColabError("official 'colab' CLI not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise ColabError(f"colab command timed out: {' '.join(args)}") from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ColabError(f"colab {' '.join(args)} failed: {detail}")
    return result


def _tail(path: Path, lines: int = 40) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


def _session_payload(
    *,
    base_dir: str,
    token: str,
    model_id: str,
    device: str,
    optimize: bool,
    fake: bool,
) -> dict[str, Any]:
    return {
        "host": "127.0.0.1",
        "port": 8000,
        "base_dir": base_dir,
        "model_id": model_id,
        "device": device,
        "optimize": optimize,
        "fake": fake,
        "token": token,
        "max_text_chars": 4000,
    }


def _download_endpoint(session: ColabSession) -> dict[str, Any] | None:
    target = session.endpoint_path
    target.unlink(missing_ok=True)
    result = _run_command(
        [
            "download",
            "-s",
            session.name,
            f"{session.remote_base_dir}/endpoint.json",
            str(target),
        ],
        timeout=90,
        check=False,
    )
    if result.returncode != 0 or not target.is_file():
        return None
    try:
        return load_endpoint(target)
    except Exception:
        return None


def up(
    *,
    name: str = "voxcpm2",
    gpu: str = "T4",
    session_dir: str | Path | None = None,
    remote_base_dir: str = REMOTE_BASE_DIR,
    model_id: str = "openbmb/VoxCPM2",
    device: str = "cuda:0",
    optimize: bool = False,
    fake: bool = False,
    startup_timeout: float = 900.0,
) -> ColabSession:
    """Create a Colab session, install deps, upload files and start the server.

    Args:
        name: Colab session name.
        gpu: GPU accelerator requested from Colab.
        session_dir: Local directory for logs and endpoint.json.
        remote_base_dir: Remote directory holding server.py/session.json.
        model_id: Hugging Face model id.
        device: Torch device string, normally ``cuda:0``.
        optimize: Enable VoxCPM2 torch.compile optimization.
        fake: Run the deterministic fake engine instead of loading the model.
        startup_timeout: Seconds to wait for endpoint.json.

    Returns:
        The live session.

    Raises:
        ColabError: When any CLI step or the tunnel startup fails.
    """
    local_dir = (
        Path(session_dir).expanduser()
        if session_dir is not None
        else Path("data/voxcpm2_colab") / name
    )
    local_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    payload = _session_payload(
        base_dir=remote_base_dir,
        token=token,
        model_id=model_id,
        device=device,
        optimize=optimize,
        fake=fake,
    )
    local_session = local_dir / "session.json"
    local_session.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    _run_command(["new", "-s", name, "--gpu", gpu], timeout=300)
    _run_command(
        ["exec", "-s", name],
        stdin=f"import os; os.makedirs({remote_base_dir!r}, exist_ok=True)\n",
        timeout=120,
    )
    _run_command(
        ["install", "-s", name, "-r", str(REQUIREMENTS_FILE)],
        timeout=1800,
    )
    for local, remote in (
        (SERVER_FILE, f"{remote_base_dir}/server.py"),
        (BOOTSTRAP_FILE, f"{remote_base_dir}/serve_colab.py"),
        (local_session, f"{remote_base_dir}/session.json"),
    ):
        _run_command(["upload", "-s", name, str(local), remote], timeout=300)

    log_path = local_dir / "colab-exec.log"
    log_handle = log_path.open("a", encoding="utf-8")
    process = subprocess.Popen(
        [
            colab_binary(),
            "exec",
            "-s",
            name,
            "-f",
            str(BOOTSTRAP_FILE),
            "--timeout",
            "0",
        ],
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    session = ColabSession(
        name=name,
        endpoint={},
        token=token,
        session_dir=local_dir,
        remote_base_dir=remote_base_dir,
        process=process,
        log_handle=log_handle,
    )

    deadline = time.monotonic() + max(30.0, startup_timeout)
    while time.monotonic() < deadline:
        if process.poll() is not None:
            close(session, stop_session=True)
            raise ColabError(f"colab exec exited early:\n{_tail(log_path)}")
        endpoint = _download_endpoint(session)
        if endpoint:
            if endpoint.get("token") != token:
                close(session, stop_session=True)
                raise ColabError("endpoint token does not match this local session")
            session.endpoint = endpoint
            return session
        time.sleep(2.0)

    close(session, stop_session=True)
    raise ColabError(f"endpoint.json did not appear before timeout:\n{_tail(log_path)}")


def status(name: str = "voxcpm2") -> str:
    """Return the official Colab CLI status text for a session."""
    result = _run_command(["status", "-s", name], timeout=120, check=False)
    return (result.stdout or result.stderr or "").strip()


def close(session: ColabSession, *, stop_session: bool = True) -> None:
    """Stop the local exec process and optionally the remote Colab runtime."""
    process = session.process
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    if session.log_handle is not None:
        session.log_handle.close()
        session.log_handle = None
    if stop_session and session.owned:
        try:
            _run_command(["stop", "-s", session.name], timeout=120, check=False)
        except ColabError:
            pass


def down(name: str = "voxcpm2") -> str:
    """Stop a Colab session without a local process handle."""
    result = _run_command(["stop", "-s", name], timeout=120, check=False)
    return (result.stdout or result.stderr or "").strip()
