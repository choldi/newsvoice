"""Headless tests for the VoxCPM2 audiobook TUI."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from src.voxcpm2_book import tui
from src.voxcpm2_book.tui import (
    AudiobookTui,
    FileBrowser,
    ProgressState,
    TuiValues,
    build_render_args,
)


def test_progress_state_parses_pages_and_chunks() -> None:
    state = ProgressState()
    state.observe("chapter 1/3: Introducción")
    assert state.page == 1
    assert state.total_pages == 3
    assert state.percent == 10

    state.observe("chapter 1/3: chunk 2/5 (100 chars, new)")
    assert state.chunk == 2
    assert state.chunk_total == 5
    assert state.percent == round(10 + 80 * (1 / 5) / 3)

    state.observe("assembling M4B")
    assert state.percent == 95
    state.finish(True)
    assert state.percent == 100
    assert "100%" in "\n".join(state.lines())


def test_file_browser_filters_by_extension_and_chooses_file(tmp_path: Path) -> None:
    (tmp_path / "libro.epub").write_text("book", encoding="utf-8")
    (tmp_path / "nota.jpg").write_text("note", encoding="utf-8")
    (tmp_path / "audio.wav").write_bytes(b"audio")
    browser = FileBrowser(str(tmp_path), "book")
    names = {item.name for item in browser.entries}
    assert "libro.epub" in names
    assert "nota.jpg" not in names
    assert "audio.wav" not in names
    browser.selected = next(
        index for index, item in enumerate(browser.entries) if item.name == "libro.epub"
    )
    assert browser.enter() is True
    assert browser.chosen == str(tmp_path / "libro.epub")


def test_tui_navigation_and_browser_set_selected_source(tmp_path: Path) -> None:
    source = tmp_path / "libro.epub"
    source.write_text("book", encoding="utf-8")
    app = AudiobookTui(values=TuiValues(jobs_dir=str(tmp_path), voices_dir=str(tmp_path)))
    app.focus["Libro"] = 1
    app.handle(ord("o"))
    assert app.browser is not None
    assert app.browser.field_name == "source"
    app.browser.selected = next(
        index for index, item in enumerate(app.browser.entries) if item.name == source.name
    )
    app.handle(10)
    assert app.browser is None
    assert app.values.source == str(source)


def test_tui_edits_text_and_toggles_boolean() -> None:
    app = AudiobookTui()
    app.focus["Libro"] = 2
    app.handle(10)
    for char in "Mi libro":
        app.handle(ord(char))
    app.handle(10)
    assert app.values.title == "Mi libro"

    app.screen = "Opciones"
    app.focus["Opciones"] = 3
    app.handle(32)
    assert app.values.no_llm is True
    app.handle(32)
    assert app.values.no_llm is False


def test_build_render_args_supports_render_and_resume() -> None:
    values = TuiValues(
        source="/tmp/libro.epub",
        title="Título",
        author="Autora",
        cover="/tmp/portada.jpg",
        chapter_chars=9000,
        chunk_chars=1300,
        narrator="voz1",
        cast="voz1,voz2",
        fake=True,
    )
    args = build_render_args(values)
    assert args.command == "render"
    assert args.source == "/tmp/libro.epub"
    assert args.title == "Título"
    assert args.author == "Autora"
    assert args.cover == "/tmp/portada.jpg"
    assert args.chapter_chars == 9000
    assert args.chunk_chars == 1300
    assert args.fake is True

    values.job = "/tmp/jobs/libro"
    resumed = build_render_args(values)
    assert resumed.command == "resume"
    assert resumed.job == "/tmp/jobs/libro"
    assert resumed.fake is True


def test_register_voice_updates_cast(tmp_path: Path, monkeypatch) -> None:
    ref_audio = tmp_path / "ref.wav"
    ref_audio.write_bytes(b"audio")
    ref_text = tmp_path / "ref.txt"
    ref_text.write_text("Hola mundo", encoding="utf-8")
    calls: dict[str, object] = {}

    def fake_add_voice(voices_dir, name, audio, transcript, kind):
        calls.update(
            voices_dir=voices_dir,
            name=name,
            audio=audio,
            transcript=transcript,
            kind=kind,
        )
        return SimpleNamespace(name=name)

    monkeypatch.setattr(tui, "_add_voice", fake_add_voice)
    app = AudiobookTui()
    app.values.voices_dir = str(tmp_path / "voices")
    app.values.voice_name = "lucia"
    app.values.ref_audio = str(ref_audio)
    app.values.ref_text = str(ref_text)
    app.register_voice()
    assert calls["name"] == "lucia"
    assert calls["transcript"] == "Hola mundo"
    assert app.values.cast == "narrator,lucia"
    assert "Voz registrada" in app.message


def test_background_render_moves_to_result_with_progress(tmp_path, monkeypatch) -> None:
    book = tmp_path / "libro.txt"
    book.write_text("texto", encoding="utf-8")
    voices = tmp_path / "voices"
    voices.mkdir()
    captured: dict[str, object] = {}

    async def fake_run_render(args, *, progress=None, quiet=False):
        captured["quiet"] = quiet
        assert progress is not None
        progress("chapter 1/1: Intro")
        progress("chapter 1/1: chunk 1/2 (20 chars, new)")
        progress("assembling M4B")
        return SimpleNamespace(output_path="/tmp/libro.m4b", chapters=1, chunks=1)

    monkeypatch.setattr(tui, "run_render", fake_run_render)
    app = AudiobookTui(
        values=TuiValues(source=str(book), jobs_dir=str(tmp_path / "jobs"), voices_dir=str(voices))
    )
    app.focus["Opciones"] = len(tui.FIELDS["Opciones"]) - 1
    app.screen = "Opciones"
    app.handle(10)
    assert app.running
    assert app.thread is not None
    app.thread.join(timeout=5)
    app.tick()
    assert captured["quiet"] is True
    assert app.screen == "Resultado"
    assert app.result is not None
    assert app.result.output_path == "/tmp/libro.m4b"
    assert app.progress.percent == 100


def test_main_requires_an_interactive_terminal(monkeypatch) -> None:
    monkeypatch.setattr(tui.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(tui.sys, "stdout", SimpleNamespace(isatty=lambda: True))
    assert tui.main([]) == 2
