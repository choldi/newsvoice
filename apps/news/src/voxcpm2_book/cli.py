"""Command-line entry point for VoxCPM2 book rendering."""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

from src.voxcpm2_book import __version__
from src.voxcpm2_book import colab as colab_mod
from src.voxcpm2_book.client import ClientError, TransientClientError, VoxCPM2Client
from src.voxcpm2_book.documents import DocumentLoadError, load_source_document
from src.voxcpm2_book.plan import (
    BookPlan,
    load_cached_plan,
    plan_book,
    plan_request_hash,
    save_cached_plan,
)
from src.voxcpm2_book.prosody import ProsodyError
from src.voxcpm2_book.prosody import doctor as prosody_doctor
from src.voxcpm2_book.renderer import (
    JobStore,
    RenderConfig,
    RenderError,
    RenderResult,
    render,
)
from src.voxcpm2_book.voices import VoiceRef, VoiceRegistryError, add_voice, list_voices, load_voice

DEFAULT_JOBS_DIR = Path("data/voxcpm2_books")
DEFAULT_VOICES_DIR = Path("data/voxcpm2_voices")


class CLIError(RuntimeError):
    """A user-facing command error."""


def _progress(message: str) -> None:
    print(f"  {message}", flush=True)


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _cast_names(args: argparse.Namespace) -> list[str]:
    names = _split_csv(getattr(args, "cast", ""))
    if not names:
        names = [args.narrator]
        for attr in ("female", "male", "child"):
            value = getattr(args, attr, "")
            if value:
                names.append(str(value))
    if args.narrator not in names:
        names.insert(0, args.narrator)
    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            unique.append(name)
    return unique


def _load_voice_map(names: list[str], voices_dir: str) -> dict[str, VoiceRef]:
    voices: dict[str, VoiceRef] = {}
    for name in names:
        ref = load_voice(voices_dir, name)
        voices[ref.name] = ref
    return voices


def _job_from_args(args: argparse.Namespace, *, create: bool) -> JobStore:
    job_arg = getattr(args, "job", "")
    if job_arg:
        return JobStore.load(job_arg)
    source_arg = getattr(args, "source", "")
    if not source_arg:
        raise CLIError("provide a source document or --job")
    if not create:
        raise CLIError("--job is required for this command")
    source = load_source_document(
        source_arg,
        max_chars=args.max_chars,
        language=args.language,
        title=args.title,
        author=args.author,
    )
    return JobStore.create(source=source, jobs_root=args.jobs_dir, max_chars=args.chapter_chars)


async def _ensure_plan(args: argparse.Namespace, job: JobStore) -> BookPlan:
    existing = job.plan()
    if existing is not None and not getattr(args, "replan", False):
        return existing
    chapters = job.chapters()
    cast = _cast_names(args)
    use_llm = not getattr(args, "no_llm", False)
    replan = bool(getattr(args, "replan", False))
    key = plan_request_hash(
        chapters,
        book_title=job.title,
        language=job.language or args.language,
        cast=cast,
        narrator=args.narrator,
        window_chars=6000,
        temperature=0.2,
    )
    cache_path = Path(args.jobs_dir).expanduser() / ".plans" / f"{key}.json"
    if use_llm and not replan:
        cached = load_cached_plan(cache_path, key=key)
        if cached is not None:
            job.save_plan(cached)
            return cached
    plan = await plan_book(
        chapters,
        book_title=job.title,
        language=job.language or args.language,
        cast=cast,
        narrator=args.narrator,
        use_llm=use_llm,
    )
    job.save_plan(plan)
    if use_llm and not plan.warnings:
        try:
            save_cached_plan(cache_path, key=key, plan=plan)
        except OSError as exc:
            print(f"warning: could not save plan cache: {exc}", file=sys.stderr)
    for warning in plan.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return plan


def _render_config(args: argparse.Namespace, job: JobStore) -> RenderConfig:
    return RenderConfig(
        chunk_chars=args.chunk_chars,
        cfg_value=args.cfg,
        inference_timesteps=args.timesteps,
        num_candidates=args.candidates,
        concurrency=max(1, args.concurrency),
        loudnorm=not args.no_loudnorm,
        language=job.language or args.language,
        cover_path=str(Path(args.cover).expanduser()) if args.cover else "",
        max_chapter_chars=args.chapter_chars,
    )


def _doctor() -> int:
    checks: list[tuple[str, bool, str]] = []
    colab = shutil.which("colab")
    checks.append(("colab", colab is not None, colab or "install google-colab-cli"))
    prosody = prosody_doctor()
    checks.append(("ffmpeg", bool(prosody["ffmpeg"]), str(prosody["ffmpeg"] or "install ffmpeg")))
    checks.append(("ffmpeg atempo", bool(prosody["atempo"]), "needed for speed changes"))
    checks.append(("ffmpeg rubberband", bool(prosody["rubberband"]), "needed for pitch changes"))
    pandoc = shutil.which("pandoc")
    checks.append(("pandoc", pandoc is not None, pandoc or "optional: DOCX conversion"))
    ebook = shutil.which("ebook-convert")
    checks.append(("calibre", ebook is not None, ebook or "optional: MOBI/AZW3 conversion"))
    try:
        from src.core.config import get_settings

        settings = get_settings()
        model = getattr(settings, "llm_model", "")
        api_base = getattr(settings, "llm_api_base", "")
        api_key = bool(getattr(settings, "llm_api_key", ""))
        checks.append(("llm", bool(model), f"{model or 'not configured'} {api_base} key={api_key}"))
    except Exception as exc:
        checks.append(("llm", False, str(exc)))
    for name, ok, detail in checks:
        print(f"{'OK ' if ok else 'MISS'} {name}: {detail}")
    required_ok = all(ok for name, ok, _ in checks if name in {"colab", "ffmpeg", "llm"})
    return 0 if required_ok else 1


def _cmd_colab_up(args: argparse.Namespace) -> int:
    session = colab_mod.up(
        name=args.name,
        gpu=args.gpu,
        session_dir=args.session_dir,
        remote_base_dir=args.remote_dir,
        model_id=args.model,
        device=args.device,
        optimize=args.optimize,
        fake=args.fake,
        startup_timeout=args.startup_timeout,
    )
    endpoint = session.endpoint
    print(f"session: {session.name}")
    print(f"base_url: {endpoint.get('base_url')}")
    print(f"endpoint: {session.endpoint_path}")
    print(f"log: {session.log_path}")
    return 0


def _cmd_colab_status(args: argparse.Namespace) -> int:
    print(colab_mod.status(args.name))
    return 0


def _cmd_colab_down(args: argparse.Namespace) -> int:
    print(colab_mod.down(args.name))
    return 0


def _cmd_tui(args: argparse.Namespace) -> int:
    del args
    from src.voxcpm2_book.tui import main as tui_main

    return tui_main()


def _cmd_voices_add(args: argparse.Namespace) -> int:
    if bool(args.text) == bool(args.text_file):
        raise CLIError("provide exactly one of --text or --text-file")
    transcript = args.text
    if args.text_file:
        transcript = Path(args.text_file).expanduser().read_text(encoding="utf-8")
    voice = add_voice(args.voices_dir, args.name, args.audio, transcript, args.kind)
    print(f"{voice.name}\t{voice.ref_path}")
    return 0


def _cmd_voices_list(args: argparse.Namespace) -> int:
    for voice in list_voices(args.voices_dir):
        print(f"{voice.name}\t{voice.kind}\t{voice.ref_path}")
    return 0


async def _cmd_plan(args: argparse.Namespace) -> int:
    job = _job_from_args(args, create=True)
    plan = await _ensure_plan(args, job)
    print(f"job: {job.directory}")
    print(f"plan: {job.plan_path}")
    print(f"chapters: {len(plan.chapters)}")
    print(f"llm: {plan.llm}")
    if plan.warnings:
        print(f"warnings: {len(plan.warnings)}")
    return 0


def _open_client(
    args: argparse.Namespace,
) -> tuple[colab_mod.ColabSession | None, VoxCPM2Client]:
    if args.endpoint_file:
        return None, VoxCPM2Client.from_endpoint_file(
            args.endpoint_file,
            timeout=args.request_timeout,
        )
    session = colab_mod.up(
        name=args.session_name,
        gpu=args.gpu,
        session_dir=args.session_dir,
        remote_base_dir=args.remote_dir,
        model_id=args.model,
        device=args.device,
        optimize=args.optimize,
        fake=args.fake,
        startup_timeout=args.startup_timeout,
    )
    client = VoxCPM2Client(
        str(session.endpoint["base_url"]),
        str(session.endpoint["token"]),
        timeout=args.request_timeout,
        endpoint_id=str(session.endpoint.get("endpoint_id") or ""),
    )
    return session, client


async def run_render(
    args: argparse.Namespace,
    *,
    progress: Callable[[str], None] | None = None,
    quiet: bool = False,
) -> RenderResult:
    """Render one job with the shared CLI setup and retry policy.

    Args:
        args: Parsed render/resume arguments.
        progress: Optional human-readable progress callback.
        quiet: Suppress stdout chatter when driven by the TUI.

    Returns:
        The completed render result.

    Raises:
        CLIError: When voices or retry attempts are invalid.
        ClientError: When the Colab session cannot be used.
        RenderError: When rendering or muxing fails.
    """
    job = _job_from_args(args, create=not bool(args.job))
    plan = await _ensure_plan(args, job)
    names = _cast_names(args)
    try:
        voices = _load_voice_map(names, args.voices_dir)
    except VoiceRegistryError as exc:
        raise CLIError(str(exc)) from exc

    callback = progress or _progress
    attempts = 2 if not args.endpoint_file and not args.keep_session else 1
    for attempt in range(1, attempts + 1):
        session: colab_mod.ColabSession | None = None
        client: VoxCPM2Client | None = None
        try:
            session, client = _open_client(args)
            if not quiet:
                print(f"endpoint: {client.base_url}")
                print("waiting for model...")
            await client.wait_ready(timeout=args.wait_timeout)
            return await render(
                client=client,
                job=job,
                voices=voices,
                plan=plan,
                config=_render_config(args, job),
                progress=callback,
            )
        except TransientClientError as exc:
            if attempt >= attempts:
                raise
            print(
                f"warning: Colab session failed ({exc}); restarting once",
                file=sys.stderr,
            )
        finally:
            if client is not None:
                await client.aclose()
            if session is not None:
                colab_mod.close(session, stop_session=not args.keep_session)
    raise CLIError("render attempts exhausted")


async def _run_render(args: argparse.Namespace) -> int:
    result = await run_render(args)
    print(f"m4b: {result.output_path}")
    print(f"chapters: {result.chapters}")
    print(f"new chunks: {result.chunks}")
    return 0


def _add_source_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("source", nargs="?", help="EPUB/PDF/TXT/MD/DOCX/MOBI/AZW3 source")
    parser.add_argument("--job", default="", help="existing job directory")
    parser.add_argument("--jobs-dir", default=str(DEFAULT_JOBS_DIR))
    parser.add_argument("--voices-dir", default=str(DEFAULT_VOICES_DIR))
    parser.add_argument("--title", default="")
    parser.add_argument("--author", default="")
    parser.add_argument("--language", default="es")
    parser.add_argument("--max-chars", type=int, default=2_000_000, help="source text cap")
    parser.add_argument("--chapter-chars", type=int, default=8000, help="max chars per M4B chapter")
    parser.add_argument("--cast", default="", help="comma-separated voice names for the LLM")
    parser.add_argument("--narrator", default="narrator")
    parser.add_argument("--female", default="")
    parser.add_argument("--male", default="")
    parser.add_argument("--child", default="")
    parser.add_argument("--no-llm", action="store_true", help="skip the LLM prosody plan")
    parser.add_argument("--replan", action="store_true", help="replace an existing plan")


def _add_engine_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--endpoint-file", default="", help="reuse a downloaded endpoint.json")
    parser.add_argument("--session-name", default="voxcpm2")
    parser.add_argument("--session-dir", default=None)
    parser.add_argument("--remote-dir", default=colab_mod.REMOTE_BASE_DIR)
    parser.add_argument("--gpu", default="T4")
    parser.add_argument("--model", default="openbmb/VoxCPM2")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--optimize", action="store_true")
    parser.add_argument("--fake", action="store_true", help="run the fake engine in Colab")
    parser.add_argument("--keep-session", action="store_true", help="do not stop Colab on exit")
    parser.add_argument("--startup-timeout", type=float, default=900.0)
    parser.add_argument("--wait-timeout", type=float, default=900.0)
    parser.add_argument("--request-timeout", type=float, default=600.0)
    parser.add_argument("--chunk-chars", type=int, default=1200)
    parser.add_argument("--cfg", type=float, default=2.0)
    parser.add_argument("--timesteps", type=int, default=10)
    parser.add_argument("--candidates", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--cover", default="")
    parser.add_argument("--no-loudnorm", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser."""
    parser = argparse.ArgumentParser(prog="voxcpm2-book", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check local prerequisites")
    sub.add_parser("tui", help="interactive audiobook renderer").set_defaults(func=_cmd_tui)

    colab_parser = sub.add_parser("colab", help="manage the official Colab session")
    colab_sub = colab_parser.add_subparsers(dest="colab_command", required=True)
    up_parser = colab_sub.add_parser("up", help="create a session and start the server")
    up_parser.add_argument("--name", default="voxcpm2")
    up_parser.add_argument("--gpu", default="T4")
    up_parser.add_argument("--session-dir", default=None)
    up_parser.add_argument("--remote-dir", default=colab_mod.REMOTE_BASE_DIR)
    up_parser.add_argument("--model", default="openbmb/VoxCPM2")
    up_parser.add_argument("--device", default="cuda:0")
    up_parser.add_argument("--optimize", action="store_true")
    up_parser.add_argument("--fake", action="store_true")
    up_parser.add_argument("--startup-timeout", type=float, default=900.0)
    up_parser.set_defaults(func=_cmd_colab_up)
    status_parser = colab_sub.add_parser("status")
    status_parser.add_argument("--name", default="voxcpm2")
    status_parser.set_defaults(func=_cmd_colab_status)
    down_parser = colab_sub.add_parser("down")
    down_parser.add_argument("--name", default="voxcpm2")
    down_parser.set_defaults(func=_cmd_colab_down)

    voices_parser = sub.add_parser("voices", help="manage reference voices")
    voices_sub = voices_parser.add_subparsers(dest="voices_command", required=True)
    add_parser = voices_sub.add_parser("add")
    add_parser.add_argument("name")
    add_parser.add_argument("audio")
    add_parser.add_argument("--text", default="")
    add_parser.add_argument("--text-file", default="")
    add_parser.add_argument("--kind", default="narrator")
    add_parser.add_argument("--voices-dir", default=str(DEFAULT_VOICES_DIR))
    add_parser.set_defaults(func=_cmd_voices_add)
    list_parser = voices_sub.add_parser("list")
    list_parser.add_argument("--voices-dir", default=str(DEFAULT_VOICES_DIR))
    list_parser.set_defaults(func=_cmd_voices_list)

    plan_parser = sub.add_parser("plan", help="analyze a book and save its plan")
    _add_source_args(plan_parser)
    plan_parser.set_defaults(func=_cmd_plan)

    render_parser = sub.add_parser("render", help="render a book to M4B")
    _add_source_args(render_parser)
    _add_engine_args(render_parser)
    render_parser.set_defaults(func=_run_render)

    resume_parser = sub.add_parser("resume", help="resume an existing job directory")
    resume_parser.add_argument("--job", required=True)
    resume_parser.add_argument("--jobs-dir", default=str(DEFAULT_JOBS_DIR))
    resume_parser.add_argument("--voices-dir", default=str(DEFAULT_VOICES_DIR))
    resume_parser.add_argument("--language", default="es")
    resume_parser.add_argument("--cast", default="")
    resume_parser.add_argument("--narrator", default="narrator")
    resume_parser.add_argument("--female", default="")
    resume_parser.add_argument("--male", default="")
    resume_parser.add_argument("--child", default="")
    resume_parser.add_argument("--no-llm", action="store_true")
    resume_parser.add_argument("--replan", action="store_true")
    _add_engine_args(resume_parser)
    resume_parser.set_defaults(func=_run_render)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return its process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            return _doctor()
        if args.command == "colab":
            return int(args.func(args))
        if args.command == "voices":
            return int(args.func(args))
        result = args.func(args)
        if asyncio.iscoroutine(result):
            return int(asyncio.run(result))
        return int(result)
    except (
        CLIError,
        ClientError,
        DocumentLoadError,
        ProsodyError,
        RenderError,
        VoiceRegistryError,
        colab_mod.ColabError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
