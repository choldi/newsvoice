"""Tests for LLM-independent plan models and per-window fallbacks."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.api.services.book_structure import BookBlock, BookChapter, BookRole
from src.voxcpm2_book import cli
from src.voxcpm2_book.documents import load_source_document
from src.voxcpm2_book.plan import (
    BlockPlan,
    BookPlan,
    PlanError,
    default_plan,
    load_cached_plan,
    plan_book,
    plan_request_hash,
    save_cached_plan,
)


def make_chapters() -> list[BookChapter]:
    return [
        BookChapter(
            title="Uno",
            blocks=(
                BookBlock(role=BookRole.BODY, text="Hola."),
                BookBlock(role=BookRole.BODY, text="Adiós."),
            ),
        )
    ]


def test_block_plan_clamps_values_and_roundtrips():
    plan = BlockPlan.from_dict(
        {
            "speaker": " female ",
            "speed": 9.0,
            "pitch_semitones": -20.0,
            "pause_after_ms": 9000,
            "emotion": "x" * 100,
        }
    )
    assert plan.speaker == "female"
    assert plan.speed == 1.15
    assert plan.pitch_semitones == -4.0
    assert plan.pause_after_ms == 3000
    assert len(plan.emotion) == 40
    assert BlockPlan.from_dict(plan.to_dict()) == plan


def test_default_plan_has_one_override_per_block():
    plan = default_plan(make_chapters(), book_title="Libro", language="es", narrator="narrator")
    assert plan.llm is False
    assert len(plan.chapters) == 1
    assert len(plan.chapters[0].blocks) == 2
    assert all(block == BlockPlan() for block in plan.chapters[0].blocks)


def test_book_plan_roundtrip_and_hash_excludes_warnings():
    plan = default_plan(make_chapters(), book_title="Libro", language="es", narrator="narrator")
    assert BookPlan.from_dict(plan.to_dict()) == plan
    assert plan.plan_hash() == BookPlan.from_dict(plan.to_dict()).plan_hash()


async def test_plan_book_uses_llm_overrides(monkeypatch):
    calls = []

    async def fake_completion(messages, **kwargs):
        calls.append((messages, kwargs))
        return json.dumps(
            {
                "blocks": {
                    "0": {"speaker": "female", "speed": 2.0, "pause_after_ms": 100},
                    "1": {"speed": 0.1, "pitch_semitones": 12.0},
                }
            }
        )

    monkeypatch.setattr("src.core.llm.generate_completion", fake_completion)
    plan = await plan_book(
        make_chapters(),
        book_title="Libro",
        language="es",
        cast=["narrator", "female"],
        narrator="narrator",
    )
    assert calls[0][1]["response_format"] == "json_object"
    assert plan.llm is True
    assert plan.chapters[0].blocks[0].speaker == "female"
    assert plan.chapters[0].blocks[0].speed == 1.15
    assert plan.chapters[0].blocks[0].pause_after_ms == 100
    assert plan.chapters[0].blocks[1].speed == 0.85
    assert plan.chapters[0].blocks[1].pitch_semitones == 6.0


async def test_plan_book_degrades_to_defaults_on_invalid_json(monkeypatch):
    async def fake_completion(messages, **kwargs):
        del messages, kwargs
        return "not json"

    monkeypatch.setattr("src.core.llm.generate_completion", fake_completion)
    plan = await plan_book(
        make_chapters(),
        book_title="Libro",
        language="es",
        cast=["narrator"],
        narrator="narrator",
    )
    assert plan.llm is True
    assert len(plan.warnings) == 1
    assert all(block == BlockPlan() for block in plan.chapters[0].blocks)


async def test_plan_book_fills_missing_blocks_with_defaults(monkeypatch):
    async def fake_completion(messages, **kwargs):
        del messages, kwargs
        return json.dumps({"blocks": {"0": {"speed": 1.1}}})

    monkeypatch.setattr("src.core.llm.generate_completion", fake_completion)
    plan = await plan_book(
        make_chapters(),
        book_title="Libro",
        language="es",
        cast=["narrator"],
        narrator="narrator",
    )
    assert len(plan.chapters[0].blocks) == 2
    assert plan.chapters[0].blocks[0].speed == 1.1
    assert plan.chapters[0].blocks[1] == BlockPlan()


def test_plan_error_is_public():
    assert issubclass(PlanError, RuntimeError)
    with pytest.raises(PlanError):
        raise PlanError("bad")


async def test_ensure_plan_reuses_disk_cache_after_manifest_plan_removed(tmp_path, monkeypatch):
    source_path = tmp_path / "book.txt"
    source_path.write_text("Capitulo\n\nHola mundo.\n", encoding="utf-8")
    source = load_source_document(source_path, title="Libro", author="Autora")
    from src.voxcpm2_book.renderer import JobStore

    job = JobStore.create(source=source, jobs_root=tmp_path / "jobs")
    calls = []

    async def fake_plan_book(chapters, **kwargs):
        calls.append(kwargs)
        return default_plan(
            chapters,
            book_title=kwargs["book_title"],
            language=kwargs["language"],
            narrator=kwargs["narrator"],
        )

    monkeypatch.setattr(cli, "plan_book", fake_plan_book)
    args = SimpleNamespace(
        jobs_dir=str(tmp_path / "jobs"),
        language="es",
        narrator="narrator",
        cast="",
        female="",
        male="",
        child="",
        no_llm=False,
        replan=False,
    )

    first = await cli._ensure_plan(args, job)
    assert len(calls) == 1

    job.manifest["plan"] = None
    job.save()
    job.plan_path.unlink()
    second = await cli._ensure_plan(args, JobStore.load(job.directory))
    assert second == first
    assert len(calls) == 1


def _request_hash(chapters, *, cast=("narrator",), title="Libro"):
    return plan_request_hash(
        chapters,
        book_title=title,
        language="es",
        cast=cast,
        narrator="narrator",
        window_chars=6000,
        temperature=0.2,
    )


def test_plan_request_hash_tracks_content_and_cast():
    chapters = make_chapters()
    base = _request_hash(chapters)
    assert base == _request_hash(chapters, cast=("narrator",))
    assert base != _request_hash(chapters, cast=("narrator", "female"))
    assert _request_hash(chapters, cast=("narrator", "female", "female")) == _request_hash(
        chapters, cast=("female", "narrator")
    )
    assert base != _request_hash(chapters, cast=("narrator", "male"))
    assert base != _request_hash(chapters, title="Otro")
    other = [BookChapter(title="Uno", blocks=(BookBlock(role=BookRole.BODY, text="Cambio."),))]
    assert base != _request_hash(other)


def test_plan_cache_roundtrip_and_rejects_stale_or_corrupt_files(tmp_path):
    chapters = make_chapters()
    key = _request_hash(chapters)
    plan = default_plan(chapters, book_title="Libro", language="es", narrator="narrator")
    path = tmp_path / "plans" / f"{key}.json"

    save_cached_plan(path, key=key, plan=plan)
    assert load_cached_plan(path, key=key) == plan
    assert load_cached_plan(path, key="stale") is None

    path.write_text("{", encoding="utf-8")
    assert load_cached_plan(path, key=key) is None
