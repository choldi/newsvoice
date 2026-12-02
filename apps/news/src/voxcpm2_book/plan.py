"""LLM-backed voice and prosody planning, with deterministic fallbacks."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from src.api.services.book_structure import BookBlock, BookChapter

PITCH_MIN = -4.0
PITCH_MAX = 6.0
SPEED_MIN = 0.85
SPEED_MAX = 1.15
PAUSE_MIN = 0
PAUSE_MAX = 3000
DEFAULT_SPEED = 1.0
DEFAULT_PITCH = 0.0
DEFAULT_PAUSE = 700
PLAN_CACHE_SCHEMA = 1


class PlanError(RuntimeError):
    """The LLM response could not be interpreted as a valid plan."""


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _as_float(value: object, default: float) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_pause(value: object, default: int | None) -> int | None:
    if value is None:
        return default
    try:
        parsed = int(round(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return int(_clamp(parsed, PAUSE_MIN, PAUSE_MAX))


@dataclass(frozen=True)
class BlockPlan:
    """Prosody override for one book block."""

    speaker: str | None = None
    speed: float = DEFAULT_SPEED
    pitch_semitones: float = DEFAULT_PITCH
    pause_after_ms: int | None = None
    emotion: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize the block override."""
        return {
            "speaker": self.speaker,
            "speed": round(self.speed, 4),
            "pitch_semitones": round(self.pitch_semitones, 4),
            "pause_after_ms": self.pause_after_ms,
            "emotion": self.emotion,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object] | None) -> BlockPlan:
        """Build a clamped override, ignoring unknown fields."""
        if not data:
            return cls()
        speaker_raw = data.get("speaker")
        speaker = str(speaker_raw).strip() if speaker_raw not in (None, "") else None
        emotion = str(data.get("emotion") or "").strip()[:40]
        return cls(
            speaker=speaker,
            speed=_clamp(_as_float(data.get("speed"), DEFAULT_SPEED), SPEED_MIN, SPEED_MAX),
            pitch_semitones=_clamp(
                _as_float(data.get("pitch_semitones"), DEFAULT_PITCH), PITCH_MIN, PITCH_MAX
            ),
            pause_after_ms=_as_pause(data.get("pause_after_ms"), None),
            emotion=emotion,
        )


@dataclass(frozen=True)
class ChapterPlan:
    """Per-block plans for one chapter, in render order."""

    index: int
    title: str
    blocks: tuple[BlockPlan, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize the chapter plan."""
        return {
            "index": self.index,
            "title": self.title,
            "blocks": [block.to_dict() for block in self.blocks],
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> ChapterPlan:
        """Rebuild a chapter plan from JSON."""
        raw_blocks = data.get("blocks")
        blocks = tuple(
            BlockPlan.from_dict(item if isinstance(item, dict) else None)
            for item in (raw_blocks if isinstance(raw_blocks, list) else [])
        )
        return cls(
            index=int(data.get("index") or 0),
            title=str(data.get("title") or ""),
            blocks=blocks,
        )


@dataclass(frozen=True)
class BookPlan:
    """A complete plan for one book."""

    book_title: str
    language: str
    narrator: str
    chapters: tuple[ChapterPlan, ...]
    llm: bool = True
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        """Serialize the plan for the job manifest."""
        return {
            "book_title": self.book_title,
            "language": self.language,
            "narrator": self.narrator,
            "llm": self.llm,
            "warnings": list(self.warnings),
            "chapters": [chapter.to_dict() for chapter in self.chapters],
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> BookPlan:
        """Rebuild a plan from JSON."""
        raw_chapters = data.get("chapters")
        chapters = tuple(
            ChapterPlan.from_dict(item)
            for item in (raw_chapters if isinstance(raw_chapters, list) else [])
            if isinstance(item, dict)
        )
        raw_warnings = data.get("warnings")
        warning_items = raw_warnings if isinstance(raw_warnings, list) else []
        warnings = tuple(str(item) for item in warning_items)
        return cls(
            book_title=str(data.get("book_title") or ""),
            language=str(data.get("language") or "es"),
            narrator=str(data.get("narrator") or "narrator"),
            chapters=chapters,
            llm=bool(data.get("llm", True)),
            warnings=warnings,
        )

    def plan_hash(self) -> str:
        """Return a stable hash of the effective plan."""
        payload = self.to_dict()
        payload.pop("warnings", None)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        return hashlib.sha256(encoded).hexdigest()


def plan_request_hash(
    chapters: list[BookChapter],
    *,
    book_title: str,
    language: str,
    cast: Collection[str],
    narrator: str,
    window_chars: int,
    temperature: float,
) -> str:
    """Return a stable cache key for one planning request."""
    payload = {
        "schema": PLAN_CACHE_SCHEMA,
        "book_title": book_title,
        "language": language,
        "cast": sorted({str(name).strip() for name in cast if str(name).strip()}),
        "narrator": narrator,
        "window_chars": int(window_chars),
        "temperature": round(float(temperature), 4),
        "chapters": [
            {
                "title": chapter.title,
                "explicit": chapter.explicit,
                "blocks": [block.to_dict() for block in chapter.blocks],
            }
            for chapter in chapters
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def load_cached_plan(path: Path, *, key: str) -> BookPlan | None:
    """Load a cached plan, returning ``None`` for missing or stale files."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") != PLAN_CACHE_SCHEMA or data.get("key") != key:
        return None
    raw_plan = data.get("plan")
    if not isinstance(raw_plan, dict):
        return None
    try:
        return BookPlan.from_dict(raw_plan)
    except (TypeError, ValueError):
        return None


def save_cached_plan(path: Path, *, key: str, plan: BookPlan) -> None:
    """Atomically write a plan to the cross-job cache."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": PLAN_CACHE_SCHEMA,
        "key": key,
        "plan": plan.to_dict(),
    }
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def default_plan(
    chapters: list[BookChapter],
    *,
    book_title: str,
    language: str,
    narrator: str,
) -> BookPlan:
    """Return a neutral plan that uses the narrator for every block."""
    return BookPlan(
        book_title=book_title,
        language=language,
        narrator=narrator,
        chapters=tuple(
            ChapterPlan(
                index=index,
                title=chapter.title,
                blocks=tuple(BlockPlan() for _ in chapter.blocks),
            )
            for index, chapter in enumerate(chapters, start=1)
        ),
        llm=False,
    )


def _extract_json(raw: str) -> dict[str, object]:
    text = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise PlanError("LLM response did not contain a JSON object")
    try:
        data = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise PlanError(f"LLM response was not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PlanError("LLM response JSON must be an object")
    return data


def _build_prompt(
    *,
    book_title: str,
    chapter_title: str,
    language: str,
    cast: Collection[str],
    window: list[tuple[int, BookBlock]],
) -> list[dict[str, str]]:
    blocks = [
        {
            "i": index,
            "role": str(block.role),
            "text": block.text,
        }
        for index, block in window
    ]
    system = (
        "Eres un director de audiolibros. Asignas voces y prosodia bloque a bloque "
        "sin reescribir ni resumir el texto. Responde únicamente con JSON válido."
    )
    user = (
        f"Libro: {book_title}\n"
        f"Capítulo: {chapter_title}\n"
        f"Idioma: {language}\n"
        f"Voces disponibles: {', '.join(sorted(cast))}\n\n"
        "Para cada bloque decide quién lo lee y cómo, según el contenido y el rol. "
        "Usa solo las voces disponibles. El narrador es la voz base; cambia de voz "
        "solo para diálogo o cartas claramente atribuibles. Mantén los cambios "
        "estables dentro de una misma escena.\n\n"
        f"Rangos: speed {SPEED_MIN}-{SPEED_MAX}, pitch_semitones {PITCH_MIN}-{PITCH_MAX}, "
        f"pause_after_ms {PAUSE_MIN}-{PAUSE_MAX}. Usa speed 1.0, pitch 0.0 y pause 700 "
        "cuando no haga falta un ajuste.\n\n"
        "Devuelve exactamente este JSON, con una clave por índice de bloque:\n"
        '{"blocks": {"12": {"speaker": "narrator", "speed": 1.0, '
        '"pitch_semitones": 0.0, "pause_after_ms": 700, "emotion": "neutral"}}}\n\n'
        f"Bloques:\n{json.dumps(blocks, ensure_ascii=False)}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _windows(
    blocks: tuple[BookBlock, ...],
    start_index: int,
    max_chars: int,
) -> list[list[tuple[int, BookBlock]]]:
    windows: list[list[tuple[int, BookBlock]]] = []
    current: list[tuple[int, BookBlock]] = []
    used = 0
    for offset, block in enumerate(blocks):
        index = start_index + offset
        size = len(block.text or "")
        if current and used + size > max_chars:
            windows.append(current)
            current = []
            used = 0
        current.append((index, block))
        used += size
    if current:
        windows.append(current)
    return windows


async def plan_book(
    chapters: list[BookChapter],
    *,
    book_title: str,
    language: str,
    cast: Collection[str],
    narrator: str = "narrator",
    use_llm: bool = True,
    window_chars: int = 6000,
    temperature: float = 0.2,
) -> BookPlan:
    """Build a complete book plan, falling back per window on LLM errors.

    Args:
        chapters: Chapters produced by ``chapters_from_blocks``.
        book_title: Book title for the prompt and manifest.
        language: Language code.
        cast: Voice names the LLM may assign.
        narrator: Default narrator voice.
        use_llm: Disable to return a neutral plan without network calls.
        window_chars: Maximum prompt text per LLM call.
        temperature: LLM sampling temperature.

    Returns:
        A plan with one ``BlockPlan`` per source block.

    Raises:
        PlanError: Only when ``use_llm`` is true and the local plan shape cannot
            be built; individual LLM window failures degrade to defaults.
    """
    cast_names = {str(name).strip() for name in cast if str(name).strip()}
    if not cast_names:
        cast_names = {narrator}
    if narrator not in cast_names:
        cast_names.add(narrator)
    if not use_llm:
        return default_plan(chapters, book_title=book_title, language=language, narrator=narrator)

    from src.core.llm import generate_completion

    chapter_plans: list[ChapterPlan] = []
    warnings: list[str] = []
    global_start = 0
    for chapter_index, chapter in enumerate(chapters, start=1):
        planned_blocks: list[BlockPlan] = []
        for window in _windows(chapter.blocks, global_start, window_chars):
            if not window:
                continue
            try:
                raw = await generate_completion(
                    _build_prompt(
                        book_title=book_title,
                        chapter_title=chapter.title or f"Capítulo {chapter_index}",
                        language=language,
                        cast=cast_names,
                        window=window,
                    ),
                    temperature=temperature,
                    response_format="json_object",
                    disable_thinking=True,
                )
                data = _extract_json(raw)
                raw_blocks = data.get("blocks")
                if not isinstance(raw_blocks, dict):
                    raise PlanError("LLM response missing blocks object")
                for block_index, block in window:
                    override = raw_blocks.get(str(block_index))
                    planned_blocks.append(
                        BlockPlan.from_dict(override if isinstance(override, dict) else None)
                    )
            except Exception as exc:
                warnings.append(f"chapter {chapter_index}: {exc}")
                planned_blocks.extend(BlockPlan() for _ in window)
        if len(planned_blocks) != len(chapter.blocks):
            raise PlanError(
                f"chapter {chapter_index} planned {len(planned_blocks)} blocks "
                f"for {len(chapter.blocks)} inputs"
            )
        chapter_plans.append(
            ChapterPlan(
                index=chapter_index,
                title=chapter.title or f"Capítulo {chapter_index}",
                blocks=tuple(planned_blocks),
            )
        )
        global_start += len(chapter.blocks)

    return BookPlan(
        book_title=book_title,
        language=language,
        narrator=narrator,
        chapters=tuple(chapter_plans),
        llm=True,
        warnings=tuple(warnings),
    )
