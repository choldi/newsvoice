"""Document loading and configurable source caps for book renders."""

from __future__ import annotations

import pytest

from src.api.services.document_text import DocumentExtractionError, extract_document
from src.voxcpm2_book.documents import DocumentLoadError, load_source_document


def test_extract_document_accepts_offline_max_chars_override():
    data = b"Hola mundo"
    assert extract_document(data, "book.txt", max_chars=100).char_count == 10
    with pytest.raises(DocumentExtractionError):
        extract_document(data, "book.txt", max_chars=5)


def test_extract_document_rejects_invalid_max_chars():
    with pytest.raises(ValueError):
        extract_document(b"Hola", "book.txt", max_chars=0)


def test_load_source_document_returns_blocks_and_overrides(tmp_path):
    source_path = tmp_path / "book.txt"
    source_path.write_text("Capitulo uno\n\nHola mundo.\n", encoding="utf-8")
    source = load_source_document(
        source_path,
        title="Mi libro",
        author="Autora",
        language="es",
    )
    assert source.title == "Mi libro"
    assert source.author == "Autora"
    assert source.path == source_path.resolve()
    assert source.blocks
    assert source.char_count > 0


def test_load_source_document_rejects_missing_and_unsupported(tmp_path):
    with pytest.raises(DocumentLoadError):
        load_source_document(tmp_path / "missing.txt")
    unsupported = tmp_path / "book.xyz"
    unsupported.write_text("x", encoding="utf-8")
    with pytest.raises(DocumentLoadError):
        load_source_document(unsupported)


def test_docx_conversion_failure_is_reported(tmp_path, monkeypatch):
    source_path = tmp_path / "book.docx"
    source_path.write_bytes(b"not a docx")
    monkeypatch.setattr(
        "src.voxcpm2_book.documents.convert_docx_to_markdown",
        lambda *args, **kwargs: (_ for _ in ()).throw(DocumentLoadError("pandoc missing")),
    )
    with pytest.raises(DocumentLoadError, match="pandoc missing"):
        load_source_document(source_path)
