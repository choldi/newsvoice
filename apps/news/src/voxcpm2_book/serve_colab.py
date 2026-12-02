"""Colab-side launcher for the VoxCPM2 server and Cloudflare Quick Tunnel."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any

DEFAULT_BASE_DIR = Path(os.environ.get("VOXCPM2_COLAB_DIR", "/content/voxcpm2"))
CLOUDFLARED_URL = (
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
)
_TUNNEL_RE = re.compile(r"https://[-a-z0-9]+\.trycloudflare\.com", re.IGNORECASE)


def _load_server_module(base_dir: Path) -> ModuleType:
    path = base_dir / "server.py"
    spec = importlib.util.spec_from_file_location("voxcpm2_colab_server", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load server module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_cloudflared(base_dir: Path) -> Path:
    found = shutil.which("cloudflared")
    if found:
        return Path(found)
    target = base_dir / "cloudflared"
    if target.is_file() and os.access(target, os.X_OK):
        return target
    base_dir.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".download")
    with urllib.request.urlopen(CLOUDFLARED_URL, timeout=120) as response:
        with partial.open("wb") as handle:
            shutil.copyfileobj(response, handle)
    os.chmod(partial, 0o755)
    os.replace(partial, target)
    return target


def _wait_live(port: int, timeout: float = 120.0) -> bool:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/health/live"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1.0)
    return False


def _start_tunnel(
    binary: Path, port: int, log_path: Path
) -> tuple[subprocess.Popen[str], threading.Event, dict[str, str]]:
    process = subprocess.Popen(
        [str(binary), "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    found = threading.Event()
    box: dict[str, str] = {}

    def reader() -> None:
        with log_path.open("a", encoding="utf-8") as log:
            if process.stdout is None:
                return
            for line in process.stdout:
                log.write(line)
                log.flush()
                if "url" not in box:
                    match = _TUNNEL_RE.search(line)
                    if match:
                        box["url"] = match.group(0)
                        found.set()

    threading.Thread(target=reader, daemon=True, name="cloudflared-log").start()
    return process, found, box


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    """Run uvicorn, publish endpoint.json and keep the Colab kernel alive."""
    parser = argparse.ArgumentParser(description="Serve VoxCPM2 inside Colab")
    parser.add_argument("--session-name", default=os.environ.get("VOXCPM2_SESSION_NAME", "voxcpm2"))
    parser.add_argument("--base-dir", default=str(DEFAULT_BASE_DIR))
    parser.add_argument("--no-tunnel", action="store_true")
    parser.add_argument("--heartbeat-seconds", type=int, default=60)
    args = parser.parse_args(argv)

    base_dir = Path(args.base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    session_path = base_dir / "session.json"
    server_module = _load_server_module(base_dir)
    if session_path.is_file():
        settings = server_module.ServerSettings.from_file(session_path)
    else:
        settings = server_module.ServerSettings.from_mapping({"base_dir": str(base_dir)})

    import uvicorn

    app = server_module.create_app(settings)
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(config)
    stopping = threading.Event()

    def request_stop(_signum: int, _frame: object) -> None:
        stopping.set()

    try:
        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
    except ValueError:
        pass

    server_thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    server_thread.start()
    if not _wait_live(settings.port):
        print(json.dumps({"event": "error", "detail": "uvicorn did not become live"}), flush=True)
        return 1

    tunnel_process: subprocess.Popen[str] | None = None
    tunnel_url = ""
    if not args.no_tunnel:
        try:
            binary = _install_cloudflared(base_dir)
            tunnel_process, found, box = _start_tunnel(
                binary, settings.port, base_dir / "cloudflared.log"
            )
            if not found.wait(timeout=90):
                raise RuntimeError("cloudflared did not print a trycloudflare URL")
            tunnel_url = box["url"]
        except Exception as exc:
            print(json.dumps({"event": "error", "detail": f"tunnel failed: {exc}"}), flush=True)
            server.should_exit = True
            return 1

    public_base = tunnel_url or f"http://127.0.0.1:{settings.port}"
    endpoint_id = hashlib.sha256(
        f"{args.session_name}:{settings.token}:{time.time_ns()}".encode()
    ).hexdigest()[:16]
    endpoint = {
        "base_url": public_base,
        "local_url": f"http://127.0.0.1:{settings.port}",
        "token": settings.token,
        "session_name": args.session_name,
        "model_id": settings.model_id,
        "fake": settings.fake,
        "endpoint_id": endpoint_id,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _atomic_json(base_dir / "endpoint.json", endpoint)
    print(
        json.dumps(
            {
                "event": "ready",
                "endpoint_id": endpoint_id,
                "base_url": public_base,
                "session_file": str(base_dir / "endpoint.json"),
            }
        ),
        flush=True,
    )

    try:
        while not stopping.wait(max(5, args.heartbeat_seconds)):
            if not server_thread.is_alive():
                print(json.dumps({"event": "error", "detail": "uvicorn stopped"}), flush=True)
                break
            if tunnel_process is not None and tunnel_process.poll() is not None:
                print(json.dumps({"event": "error", "detail": "cloudflared stopped"}), flush=True)
                break
            print(
                json.dumps(
                    {
                        "event": "heartbeat",
                        "endpoint_id": endpoint_id,
                        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                ),
                flush=True,
            )
    finally:
        server.should_exit = True
        if tunnel_process is not None:
            tunnel_process.terminate()
            try:
                tunnel_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                tunnel_process.kill()
        server_thread.join(timeout=15)
    return 0


if __name__ == "__main__":
    sys.exit(main())
