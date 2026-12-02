"""Resumable chapter renderer and M4B assembler for VoxCPM2."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from src.api.services.audiobook import (
    apply_loudnorm,
    concat_audio_files,
    mux_m4b,
    probe_duration,
    write_ffmeta,
)
from src.api.services.book_structure import (
    BookBlock,
    BookChapter,
    chapters_from_blocks,
    profile_for,
)
from src.api.services.doc_tts import chunk_speech_text
from src.core.audio import build_wav, concat_wavs, silence_bytes
from src.voxcpm2_book.client import VoxCPM2Client
from src.voxcpm2_book.documents import SourceDocument
from src.voxcpm2_book.plan import BlockPlan, BookPlan
from src.voxcpm2_book.prosody import postprocess
from src.voxcpm2_book.voices import VoiceRef

SCHEMA_VERSION = 1


class RenderError(RuntimeError):
    """A job cannot be created, rendered or muxed."""


def slugify(value: str, fallback: str = "book") -> str:
    """Return a filename-safe slug."""
    ascii_value = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_value).strip("-").lower()
    return slug[:80].strip("-") or fallback


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "wb") as handle_obj:
            handle_obj.write(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _hash_payload(payload: object) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def _serialize_chapters(chapters: list[BookChapter]) -> list[dict[str, object]]:
    return [
        {
            "title": chapter.title,
            "explicit": chapter.explicit,
            "blocks": [block.to_dict() for block in chapter.blocks],
        }
        for chapter in chapters
    ]


def _deserialize_chapters(data: object) -> list[BookChapter]:
    chapters: list[BookChapter] = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        raw_blocks = item.get("blocks")
        blocks = tuple(
            BookBlock.from_dict(block)
            for block in (raw_blocks if isinstance(raw_blocks, list) else [])
            if isinstance(block, dict)
        )
        chapters.append(
            BookChapter(
                title=str(item.get("title") or ""),
                blocks=blocks,
                explicit=bool(item.get("explicit")),
            )
        )
    return chapters


@dataclass
class JobStore:
    """A durable render job: source copy, manifest, plan and caches."""

    directory: Path
    manifest: dict[str, object]

    @property
    def manifest_path(self) -> Path:
        return self.directory / "manifest.json"

    @property
    def plan_path(self) -> Path:
        return self.directory / "plan.json"

    @property
    def chunks_dir(self) -> Path:
        return self.directory / "chunks"

    @property
    def chapters_dir(self) -> Path:
        return self.directory / "chapters"

    @property
    def output_dir(self) -> Path:
        return self.directory / "output"

    @property
    def source_path(self) -> Path:
        source = self.manifest.get("source")
        stored = str(source.get("stored_path") if isinstance(source, dict) else "")
        return self.directory / stored

    @property
    def source_hash(self) -> str:
        source = self.manifest.get("source")
        return str(source.get("sha256") if isinstance(source, dict) else "")

    @property
    def title(self) -> str:
        book = self.manifest.get("book")
        return str(book.get("title") if isinstance(book, dict) else "book")

    @property
    def author(self) -> str:
        book = self.manifest.get("book")
        return str(book.get("author") if isinstance(book, dict) else "")

    @property
    def language(self) -> str:
        book = self.manifest.get("book")
        return str(book.get("language") if isinstance(book, dict) else "es")

    def save(self) -> None:
        """Atomically persist the manifest."""
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.manifest_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self.manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.manifest_path)

    def chapters(self) -> list[BookChapter]:
        """Return the immutable chapter/block structure."""
        return _deserialize_chapters(self.manifest.get("chapters"))

    def plan(self) -> BookPlan | None:
        """Return the saved plan, if any."""
        raw = self.manifest.get("plan")
        if isinstance(raw, dict):
            return BookPlan.from_dict(raw)
        if self.plan_path.is_file():
            try:
                data = json.loads(self.plan_path.read_text(encoding="utf-8"))
            except ValueError:
                return None
            return BookPlan.from_dict(data) if isinstance(data, dict) else None
        return None

    def save_plan(self, plan: BookPlan) -> None:
        """Persist the plan both inside the manifest and as plan.json."""
        self.manifest["plan"] = plan.to_dict()
        _atomic_write(
            self.plan_path,
            (json.dumps(plan.to_dict(), ensure_ascii=False, indent=2) + "\n").encode(),
        )
        self.save()

    def output_path(self) -> Path:
        """Return the final M4B path for this job."""
        output = self.manifest.get("output")
        relative = str(output.get("path") if isinstance(output, dict) else "")
        if relative:
            return self.directory / relative
        return self.output_dir / f"{slugify(self.title)}.m4b"

    @classmethod
    def create(
        cls,
        *,
        source: SourceDocument,
        jobs_root: str | Path,
        max_chars: int = 8000,
    ) -> JobStore:
        """Create or reopen the job for a source file.

        Args:
            source: Extracted source document.
            jobs_root: Directory holding all book jobs.
            max_chars: Maximum characters per M4B chapter.

        Raises:
            RenderError: When the source or existing job is inconsistent.
        """
        source_bytes = source.path.read_bytes()
        source_hash = hashlib.sha256(source_bytes).hexdigest()
        job_slug = slugify(source.title or source.path.stem)
        directory = Path(jobs_root).expanduser() / f"{job_slug}-{source_hash[:10]}"
        directory.mkdir(parents=True, exist_ok=True)
        manifest_path = directory / "manifest.json"
        if manifest_path.is_file():
            job = cls.load(directory)
            if job.source_hash and job.source_hash != source_hash:
                raise RenderError(f"job source hash mismatch in {directory}")
            return job

        chapters = chapters_from_blocks(list(source.blocks), max_chars=max_chars)
        stored_name = source.path.name
        stored_path = directory / "source" / stored_name
        stored_path.parent.mkdir(parents=True, exist_ok=True)
        if source.path.resolve() != stored_path.resolve():
            shutil.copy2(source.path, stored_path)
        manifest: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "job_id": f"{job_slug}-{source_hash[:10]}",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": {
                "original_path": str(source.path),
                "stored_path": f"source/{stored_name}",
                "sha256": source_hash,
                "kind": source.kind,
            },
            "book": {
                "title": source.title,
                "author": source.author,
                "language": source.language,
                "char_count": source.char_count,
            },
            "chapters": _serialize_chapters(chapters),
            "plan": None,
            "voices": {},
            "chapter_files": {},
            "output": None,
        }
        job = cls(directory=directory, manifest=manifest)
        job.save()
        return job

    @classmethod
    def load(cls, directory: str | Path) -> JobStore:
        """Load an existing job directory."""
        path = Path(directory).expanduser()
        manifest_path = path / "manifest.json"
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise RenderError(f"job not found: {path}") from exc
        except ValueError as exc:
            raise RenderError(f"invalid job manifest: {manifest_path}") from exc
        if not isinstance(data, dict):
            raise RenderError("job manifest must be an object")
        if int(data.get("schema_version") or 0) != SCHEMA_VERSION:
            raise RenderError(f"unsupported job schema: {data.get('schema_version')}")
        return cls(directory=path, manifest=data)


@dataclass(frozen=True)
class RenderConfig:
    """Engine and assembly knobs for one render pass."""

    chunk_chars: int = 1200
    cfg_value: float = 2.0
    inference_timesteps: int = 10
    num_candidates: int = 1
    concurrency: int = 1
    loudnorm: bool = True
    language: str = "es"
    cover_path: str = ""
    max_chapter_chars: int = 8000


@dataclass(frozen=True)
class RenderResult:
    """Summary returned after a render/mux pass."""

    job: JobStore
    output_path: Path
    chapters: int
    chunks: int
    plan_hash: str


@dataclass(frozen=True)
class VoiceBinding:
    """One local voice plus its server id and fingerprint."""

    ref: VoiceRef
    remote_id: str
    fingerprint: str


async def prepare_voices(
    client: VoxCPM2Client,
    voices: Mapping[str, VoiceRef],
    *,
    progress: Callable[[str], None] | None = None,
) -> dict[str, VoiceBinding]:
    """Clone every reference voice into the current server session."""
    bindings: dict[str, VoiceBinding] = {}
    for name, ref in voices.items():
        if progress:
            progress(f"cloning voice {name}")
        meta = await client.clone_voice(
            name=name,
            ref_text=ref.ref_text,
            ref_path=ref.ref_path,
            kind=ref.kind,
        )
        bindings[name] = VoiceBinding(
            ref=ref,
            remote_id=str(meta["voice_id"]),
            fingerprint=str(meta.get("fingerprint") or ""),
        )
    return bindings


def _chunk_key(
    *,
    text: str,
    binding: VoiceBinding,
    block_plan: BlockPlan,
    config: RenderConfig,
) -> str:
    return _hash_payload(
        {
            "text": text,
            "voice": binding.fingerprint or binding.remote_id,
            "speed": round(block_plan.speed, 4),
            "pitch": round(block_plan.pitch_semitones, 4),
            "cfg": config.cfg_value,
            "timesteps": config.inference_timesteps,
            "language": config.language,
            "engine": "voxcpm2",
        }
    )


def _chapter_key(
    *,
    job: JobStore,
    plan: BookPlan,
    index: int,
    bindings: Mapping[str, VoiceBinding],
    config: RenderConfig,
) -> str:
    return _hash_payload(
        {
            "source": job.source_hash,
            "plan": plan.plan_hash(),
            "chapter": index,
            "voices": {name: binding.fingerprint for name, binding in bindings.items()},
            "chunk_chars": config.chunk_chars,
            "cfg": config.cfg_value,
            "timesteps": config.inference_timesteps,
            "language": config.language,
        }
    )


def _is_child_voice(binding: VoiceBinding, block_plan: BlockPlan) -> bool:
    haystack = f"{binding.ref.kind} {binding.ref.name} {block_plan.speaker or ''}".lower()
    return any(token in haystack for token in ("child", "kid", "nino", "niño", "infantil"))


def _binding_for(
    block_plan: BlockPlan,
    bindings: Mapping[str, VoiceBinding],
    narrator: str,
) -> VoiceBinding:
    if block_plan.speaker and block_plan.speaker in bindings:
        return bindings[block_plan.speaker]
    if narrator in bindings:
        return bindings[narrator]
    if bindings:
        return next(iter(bindings.values()))
    raise RenderError("no reference voices available")


async def _render_chapter(
    *,
    client: VoxCPM2Client,
    job: JobStore,
    plan: BookPlan,
    chapter: BookChapter,
    index: int,
    total_chapters: int,
    bindings: Mapping[str, VoiceBinding],
    config: RenderConfig,
    progress: Callable[[str], None] | None,
) -> tuple[Path, str, int]:
    key = _chapter_key(
        job=job,
        plan=plan,
        index=index,
        bindings=bindings,
        config=config,
    )
    cached = job.chapters_dir / f"chapter-{index:04d}-{key[:16]}.wav"
    recorded = job.manifest.get("chapter_files")
    if isinstance(recorded, dict):
        entry = recorded.get(str(index))
        if isinstance(entry, dict) and entry.get("key") == key:
            recorded_path = job.directory / str(entry.get("path") or "")
            if recorded_path.is_file():
                return recorded_path, key, 0

    chapter_plan = plan.chapters[index - 1] if index - 1 < len(plan.chapters) else None
    parts: list[tuple[bytes, int]] = []
    chunk_count = 0
    block_offset = 0
    for block in chapter.blocks:
        block_plan = (
            chapter_plan.blocks[block_offset]
            if chapter_plan and block_offset < len(chapter_plan.blocks)
            else BlockPlan()
        )
        block_offset += 1
        binding = _binding_for(block_plan, bindings, plan.narrator)
        profile = profile_for(block.role)
        chunks = chunk_speech_text(block.text, config.chunk_chars)
        for chunk_index, text in enumerate(chunks):
            chunk_key = _chunk_key(
                text=text,
                binding=binding,
                block_plan=block_plan,
                config=config,
            )
            chunk_path = job.chunks_dir / f"{chunk_key}.wav"
            chunk_cached = chunk_path.is_file()
            if progress:
                state = "cached" if chunk_cached else "new"
                progress(
                    f"chapter {index}/{total_chapters}: "
                    f"chunk {chunk_count + 1}/{len(chunks)} "
                    f"({len(text)} chars, {state})"
                )
            if chunk_cached:
                audio = chunk_path.read_bytes()
            else:
                raw = await client.tts(
                    text,
                    binding.remote_id,
                    language=config.language,
                    cfg_value=config.cfg_value,
                    inference_timesteps=config.inference_timesteps,
                    num_candidates=config.num_candidates,
                )
                audio = await postprocess(
                    raw,
                    speed=block_plan.speed,
                    pitch_semitones=block_plan.pitch_semitones,
                    formant_preserve=not _is_child_voice(binding, block_plan),
                )
                _atomic_write(chunk_path, audio)
            is_last = chunk_index == len(chunks) - 1
            pause = (
                block_plan.pause_after_ms
                if is_last and block_plan.pause_after_ms is not None
                else (profile.pause_after_ms if is_last else profile.pause_after_ms)
            )
            parts.append((audio, int(pause)))
            chunk_count += 1

    if not parts:
        raise RenderError(f"chapter {index} has no speech text")
    last_pause = parts[-1][1]
    parts[-1] = (parts[-1][0], 0)
    if last_pause > 0:
        parts.append((build_wav(silence_bytes(last_pause)), 0))
    chapter_audio = concat_wavs(parts)
    _atomic_write(cached, chapter_audio)
    return cached, key, chunk_count


def _validate_m4b_chapters(path: Path, expected: int) -> None:
    binary = shutil.which("ffprobe")
    if binary is None:
        return
    result = subprocess.run(
        [
            binary,
            "-v",
            "error",
            "-show_chapters",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RenderError(f"ffprobe rejected {path}: {(result.stderr or '').strip()}")
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise RenderError(f"ffprobe returned invalid JSON for {path}") from exc
    chapters = data.get("chapters") if isinstance(data, dict) else None
    count = len(chapters) if isinstance(chapters, list) else 0
    if count != expected:
        raise RenderError(f"M4B has {count} chapters, expected {expected}: {path}")


def _mux_output(
    *,
    job: JobStore,
    plan: BookPlan,
    config: RenderConfig,
    chapter_files: list[tuple[int, Path, str]],
) -> Path:
    chapter_paths = [path for _, path, _ in sorted(chapter_files, key=lambda item: item[0])]
    titles = [
        chapter.title or f"Capítulo {index}" for index, chapter in enumerate(plan.chapters, start=1)
    ]
    output_stem = slugify(plan.book_title or job.title)
    output_dir = job.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    output_key = _hash_payload(
        {
            "chapter_keys": [key for _, _, key in sorted(chapter_files)],
            "titles": titles,
            "loudnorm": config.loudnorm,
            "cover": config.cover_path,
            "author": job.author,
            "title": plan.book_title,
        }
    )
    recorded = job.manifest.get("output")
    if isinstance(recorded, dict) and recorded.get("key") == output_key:
        existing = job.directory / str(recorded.get("path") or "")
        if existing.is_file():
            return existing

    merged = output_dir / ".merged.mp3"
    concat_audio_files(chapter_paths, merged, job.directory / "tmp")
    final_audio = merged
    if config.loudnorm:
        normalized = output_dir / ".merged.norm.mp3"
        apply_loudnorm(merged, normalized)
        final_audio = normalized
    durations = [probe_duration(path) for path in chapter_paths]
    meta_file = output_dir / ".chapters.ffmeta"
    write_ffmeta(
        meta_file,
        title=plan.book_title or job.title,
        author=job.author,
        chapter_titles=titles,
        durations=durations,
    )
    out_path = output_dir / f"{output_stem}.m4b"
    mux_m4b(
        merged=final_audio,
        meta_file=meta_file,
        cover_path=config.cover_path or None,
        out_path=out_path,
    )
    _validate_m4b_chapters(out_path, len(titles))
    job.manifest["output"] = {
        "path": str(out_path.relative_to(job.directory)),
        "key": output_key,
        "duration_s": round(sum(durations), 3),
        "chapters": len(titles),
    }
    job.save()
    return out_path


async def _render_job(
    *,
    client: VoxCPM2Client,
    job: JobStore,
    voices: Mapping[str, VoiceRef],
    plan: BookPlan,
    config: RenderConfig,
    progress: Callable[[str], None] | None = None,
) -> RenderResult:
    """Render all chapters and assemble the final M4B.

    Args:
        client: Connected VoxCPM2 HTTP client.
        job: Created job with source and chapters.
        voices: Local reference voices keyed by plan speaker name.
        plan: Effective plan for every chapter/block.
        config: Engine and assembly settings.
        progress: Optional human-readable progress callback.

    Returns:
        The output path and chunk summary.

    Raises:
        RenderError: When chapters or voices are inconsistent, or muxing fails.
    """
    if not voices:
        raise RenderError("at least one reference voice is required")
    if plan.narrator not in voices:
        raise RenderError(f"narrator voice not registered: {plan.narrator}")
    chapters = job.chapters()
    if len(chapters) != len(plan.chapters):
        raise RenderError(f"plan has {len(plan.chapters)} chapters but job has {len(chapters)}")
    job.save_plan(plan)
    bindings = await prepare_voices(client, voices, progress=progress)
    job.manifest["voices"] = {
        name: {"fingerprint": binding.fingerprint, "kind": binding.ref.kind}
        for name, binding in bindings.items()
    }
    job.save()

    chapter_files: list[tuple[int, Path, str]] = []
    total_chunks = 0
    recorded = job.manifest.get("chapter_files")
    if not isinstance(recorded, dict):
        recorded = {}
        job.manifest["chapter_files"] = recorded
    for index, chapter in enumerate(chapters, start=1):
        if progress:
            progress(f"chapter {index}/{len(chapters)}: {chapter.title}")
        path, key, chunks = await _render_chapter(
            client=client,
            job=job,
            plan=plan,
            chapter=chapter,
            index=index,
            total_chapters=len(chapters),
            bindings=bindings,
            config=config,
            progress=progress,
        )
        duration = probe_duration(path)
        recorded[str(index)] = {
            "path": str(path.relative_to(job.directory)),
            "key": key,
            "duration_s": round(duration, 3),
        }
        job.save()
        chapter_files.append((index, path, key))
        total_chunks += chunks

    if progress:
        progress("assembling M4B")
    output_path = await asyncio.to_thread(
        _mux_output,
        job=job,
        plan=plan,
        config=config,
        chapter_files=chapter_files,
    )
    return RenderResult(
        job=job,
        output_path=output_path,
        chapters=len(chapter_files),
        chunks=total_chunks,
        plan_hash=plan.plan_hash(),
    )


async def render(
    *,
    client: VoxCPM2Client,
    job: JobStore,
    voices: Mapping[str, VoiceRef],
    plan: BookPlan,
    config: RenderConfig,
    progress: Callable[[str], None] | None = None,
) -> RenderResult:
    """Render a job under an exclusive local lock."""
    lock = FileLock(str(job.directory / "render.lock"))
    try:
        await asyncio.to_thread(lock.acquire, timeout=5)
    except FileLockTimeout as exc:
        raise RenderError(f"job is already being rendered: {job.directory}") from exc
    try:
        return await _render_job(
            client=client,
            job=job,
            voices=voices,
            plan=plan,
            config=config,
            progress=progress,
        )
    finally:
        lock.release()
