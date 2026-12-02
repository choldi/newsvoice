"""Renderer, chunk cache, resume and M4B tests."""

from __future__ import annotations

import io
import re
import wave
from pathlib import Path

import pytest

from src.api.services.audiobook import probe_duration
from src.voxcpm2_book.documents import load_source_document
from src.voxcpm2_book.plan import default_plan
from src.voxcpm2_book.prosody import ffmpeg_path
from src.voxcpm2_book.renderer import JobStore, RenderConfig, render
from src.voxcpm2_book.voices import add_voice

pytestmark = pytest.mark.skipif(ffmpeg_path() is None, reason="ffmpeg is required")


def wav_bytes(seconds: float = 0.2) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24000)
        handle.writeframes(b"\x01\x00" * int(24000 * seconds))
    return buffer.getvalue()


class FakeClient:
    def __init__(self) -> None:
        self.calls = 0

    async def clone_voice(self, *, name, ref_text, ref_path, kind="narrator"):
        del ref_text, ref_path, kind
        return {"voice_id": name, "fingerprint": f"fingerprint-{name}"}

    async def tts(self, text, voice_id, **kwargs):
        del text, voice_id, kwargs
        self.calls += 1
        return wav_bytes()


def make_job(tmp_path: Path) -> tuple[JobStore, object, str]:
    source_path = tmp_path / "book.txt"
    source_path.write_text(
        "Capitulo uno\n\nHola mundo. Segunda frase para el capítulo.\n",
        encoding="utf-8",
    )
    ref_path = tmp_path / "ref.wav"
    ref_path.write_bytes(wav_bytes(0.35))
    voice = add_voice(tmp_path / "voices", "narrator", ref_path, "Hola mundo")
    source = load_source_document(source_path, title="Libro de prueba", author="Autora")
    job = JobStore.create(source=source, jobs_root=tmp_path / "jobs")
    return job, voice, source.title


async def test_render_writes_m4b_and_resume_reuses_chunks(tmp_path):
    job, voice, _ = make_job(tmp_path)
    plan = default_plan(job.chapters(), book_title=job.title, language="es", narrator="narrator")
    client = FakeClient()
    config = RenderConfig(loudnorm=False, chunk_chars=40)
    first = await render(
        client=client,
        job=job,
        voices={"narrator": voice},
        plan=plan,
        config=config,
    )
    assert first.output_path.is_file()
    assert first.output_path.suffix == ".m4b"
    assert probe_duration(first.output_path) > 0
    assert first.chunks >= 1
    calls_after_first = client.calls

    second = await render(
        client=client,
        job=job,
        voices={"narrator": voice},
        plan=plan,
        config=config,
    )
    assert second.output_path == first.output_path
    assert second.chunks == 0
    assert client.calls == calls_after_first


async def test_render_progress_reports_chapter_and_chunk_totals(tmp_path):
    job, voice, _ = make_job(tmp_path)
    plan = default_plan(job.chapters(), book_title=job.title, language="es", narrator="narrator")
    messages: list[str] = []
    await render(
        client=FakeClient(),
        job=job,
        voices={"narrator": voice},
        plan=plan,
        config=RenderConfig(loudnorm=False, chunk_chars=40),
        progress=messages.append,
    )
    assert any("chapter 1/1:" in message for message in messages)
    assert any(re.search(r"chunk 1/\d+", message) for message in messages)


async def test_render_rejects_plan_chapter_mismatch(tmp_path):
    job, voice, _ = make_job(tmp_path)
    plan = default_plan(job.chapters(), book_title=job.title, language="es", narrator="narrator")
    empty = default_plan([], book_title=job.title, language="es", narrator="narrator")
    client = FakeClient()
    with pytest.raises(Exception, match="plan has"):
        await render(
            client=client,
            job=job,
            voices={"narrator": voice},
            plan=empty,
            config=RenderConfig(loudnorm=False),
        )
    del plan


def test_job_store_reopens_same_directory(tmp_path):
    job, _, title = make_job(tmp_path)
    reopened = JobStore.load(job.directory)
    assert reopened.directory == job.directory
    assert reopened.title == title
    assert reopened.chapters() == job.chapters()
