"""Document loading and optional format conversion for book renders."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from src.api.services.book_structure import BookBlock
from src.api.services.document_text import ExtractedDocument, extract_document

CONVERTIBLE_SUFFIXES = {".docx", ".mobi", ".azw3"}
SUPPORTED_SUFFIXES = {
    ".pdf",
    ".epub",
    ".txt",
    ".md",
    ".docx",
    ".mobi",
    ".azw3",
}


class DocumentLoadError(RuntimeError):
    """A source document is missing, unsupported or needs a converter."""


@dataclass(frozen=True)
class SourceDocument:
    """Text and block structure extracted from one local book file."""

    path: Path
    title: str
    kind: str
    blocks: tuple[BookBlock, ...]
    char_count: int
    language: str = "es"
    author: str = ""


def _require(binary: str, hint: str) -> str:
    found = shutil.which(binary)
    if found is None:
        raise DocumentLoadError(f"{binary} not found; {hint}")
    return found


def convert_docx_to_markdown(path: Path, tmp_dir: Path) -> Path:
    """Convert a DOCX file to GitHub-flavoured Markdown with pandoc."""
    pandoc = _require("pandoc", "install pandoc to read DOCX files")
    target = tmp_dir / f"{path.stem}.md"
    result = subprocess.run(
        [pandoc, str(path), "-t", "gfm", "-o", str(target)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise DocumentLoadError(f"pandoc failed: {(result.stderr or '').strip()}")
    if not target.is_file():
        raise DocumentLoadError("pandoc produced no Markdown output")
    return target


def convert_ebook_to_epub(path: Path, tmp_dir: Path) -> Path:
    """Convert MOBI/AZW3 to EPUB with Calibre's ebook-convert."""
    binary = _require("ebook-convert", "install Calibre to read MOBI/AZW3 files")
    target = tmp_dir / f"{path.stem}.epub"
    result = subprocess.run(
        [binary, str(path), str(target)],
        capture_output=True,
        text=True,
        timeout=1800,
    )
    if result.returncode != 0:
        raise DocumentLoadError(f"ebook-convert failed: {(result.stderr or '').strip()}")
    if not target.is_file():
        raise DocumentLoadError("ebook-convert produced no EPUB output")
    return target


def _extract(path: Path, max_chars: int | None) -> ExtractedDocument:
    data = path.read_bytes()
    return extract_document(data, path.name, max_chars=max_chars)


def load_source_document(
    path: str | Path,
    *,
    max_chars: int | None = None,
    language: str = "es",
    title: str | None = None,
    author: str = "",
) -> SourceDocument:
    """Load a local book and return its speech-ready blocks.

    PDF, EPUB, TXT and Markdown use the API extractor. DOCX is converted with
    pandoc and MOBI/AZW3 with Calibre before extraction.

    Args:
        path: Local source file.
        max_chars: Optional cap overriding the API upload limit.
        language: Language code forwarded to the speech plan.
        title: Optional title override.
        author: Optional author override.

    Returns:
        The extracted book.

    Raises:
        DocumentLoadError: When the file is missing, unsupported or a required
            converter is unavailable/failed.
    """
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise DocumentLoadError(f"source document not found: {source}")
    suffix = source.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        supported = ", ".join(sorted(SUPPORTED_SUFFIXES))
        raise DocumentLoadError(
            f"unsupported file type {suffix or source.name!r}: expected {supported}"
        )

    try:
        if suffix == ".docx":
            with tempfile.TemporaryDirectory(prefix="voxcpm2-docx-") as tmp:
                converted = convert_docx_to_markdown(source, Path(tmp))
                extracted = _extract(converted, max_chars)
        elif suffix in {".mobi", ".azw3"}:
            with tempfile.TemporaryDirectory(prefix="voxcpm2-ebook-") as tmp:
                converted = convert_ebook_to_epub(source, Path(tmp))
                extracted = _extract(converted, max_chars)
        else:
            extracted = _extract(source, max_chars)
    except DocumentLoadError:
        raise
    except Exception as exc:
        raise DocumentLoadError(f"could not read {source.name}: {exc}") from exc

    if not extracted.blocks:
        raise DocumentLoadError(f"no readable text found in {source.name}")
    return SourceDocument(
        path=source,
        title=(title or extracted.title or source.stem).strip(),
        kind=extracted.kind,
        blocks=tuple(extracted.blocks),
        char_count=extracted.char_count,
        language=language,
        author=author.strip(),
    )
