"""Interactive data entry and progress view for VoxCPM2 audiobook rendering."""

from __future__ import annotations

import argparse
import asyncio
import curses
import os
import re
import sys
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue

from src.voxcpm2_book.cli import DEFAULT_JOBS_DIR, DEFAULT_VOICES_DIR, build_parser, run_render
from src.voxcpm2_book.renderer import RenderResult
from src.voxcpm2_book.voices import VoiceRegistryError

BOOK_EXTENSIONS = frozenset({".epub", ".pdf", ".txt", ".md", ".docx", ".mobi", ".azw3"})
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg"})
TEXT_EXTENSIONS = frozenset({".txt", ".md"})
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
SCREENS = ("Libro", "Voces", "Opciones", "Progreso", "Resultado")
CONFIRM_KEYS = frozenset({10, 13, curses.KEY_ENTER})
CANCEL_KEYS = frozenset({27})
BACKSPACE_KEYS = frozenset({8, 127, curses.KEY_BACKSPACE})
_CHAPTER_RE = re.compile(r"chapter\s+(\d+)(?:/(\d+))?:", re.IGNORECASE)
_CHUNK_RE = re.compile(r"chunk\s+(\d+)(?:/(\d+))?", re.IGNORECASE)


@dataclass(frozen=True)
class FieldSpec:
    """Describe one editable value in a TUI screen."""

    name: str
    label: str
    kind: str = "text"
    mode: str = ""


@dataclass
class TuiValues:
    """Values collected by the TUI before starting a render."""

    source: str = ""
    job: str = ""
    jobs_dir: str = str(DEFAULT_JOBS_DIR)
    title: str = ""
    author: str = ""
    language: str = "es"
    cover: str = ""
    voices_dir: str = str(DEFAULT_VOICES_DIR)
    voice_name: str = ""
    ref_audio: str = ""
    ref_text: str = ""
    kind: str = "narrator"
    narrator: str = "narrator"
    cast: str = "narrator"
    chapter_chars: int = 8000
    chunk_chars: int = 1200
    gpu: str = "T4"
    no_llm: bool = False
    replan: bool = False
    fake: bool = False
    keep_session: bool = False
    no_loudnorm: bool = False


FIELDS: dict[str, tuple[FieldSpec, ...]] = {
    "Libro": (
        FieldSpec("job", "Job existente (vacío = nuevo)", "dir"),
        FieldSpec("source", "Libro EPUB/PDF/TXT/MD/DOCX/MOBI/AZW3", "file", "book"),
        FieldSpec("title", "Título", "text"),
        FieldSpec("author", "Autor", "text"),
        FieldSpec("language", "Idioma", "text"),
        FieldSpec("cover", "Portada opcional", "file", "image"),
        FieldSpec("jobs_dir", "Directorio de trabajos", "dir"),
    ),
    "Voces": (
        FieldSpec("voices_dir", "Registro de voces", "dir"),
        FieldSpec("voice_name", "Nombre de voz nueva", "text"),
        FieldSpec("ref_audio", "Audio de referencia", "file", "audio"),
        FieldSpec("ref_text", "Transcripción de referencia", "file", "text"),
        FieldSpec("kind", "Tipo de voz", "text"),
        FieldSpec("narrator", "Voz narradora", "text"),
        FieldSpec("cast", "Reparto (coma-separado)", "text"),
        FieldSpec("register_voice", "Registrar voz con audio + transcripción", "button"),
    ),
    "Opciones": (
        FieldSpec("chapter_chars", "Caracteres por capítulo", "int"),
        FieldSpec("chunk_chars", "Caracteres por chunk", "int"),
        FieldSpec("gpu", "GPU de Colab", "text"),
        FieldSpec("no_llm", "Sin plan de prosodia LLM", "bool"),
        FieldSpec("replan", "Ignorar plan cacheado", "bool"),
        FieldSpec("fake", "Motor falso en Colab", "bool"),
        FieldSpec("keep_session", "No detener sesión al terminar", "bool"),
        FieldSpec("no_loudnorm", "Sin loudnorm", "bool"),
        FieldSpec("start", "Iniciar renderizado", "button"),
    ),
    "Progreso": (),
    "Resultado": (),
}


def _short(value: object, width: int) -> str:
    text = str(value)
    if width <= 1:
        return ""
    if len(text) <= width:
        return text
    return text[: width - 1] + "…"


def _path(value: str) -> str:
    return str(Path(value).expanduser()) if value else ""


def _progress_bar(percent: int, width: int = 24) -> str:
    filled = min(width, round(width * max(0, min(100, percent)) / 100))
    return "█" * filled + "░" * (width - filled)


def _add_voice(
    voices_dir: str,
    name: str,
    audio: Path,
    transcript: str,
    kind: str,
) -> object:
    from src.voxcpm2_book.voices import add_voice

    return add_voice(voices_dir, name, audio, transcript, kind=kind)


@dataclass
class ProgressState:
    """Parsed progress messages shown as pages and percentage."""

    message: str = "Preparando…"
    page: int = 0
    total_pages: int = 0
    chunk: int = 0
    chunk_total: int = 0
    percent: int = 0
    log: deque[str] = field(default_factory=lambda: deque(maxlen=12))

    def observe(self, raw: str) -> None:
        """Update the state from one renderer progress message."""
        message = raw.strip()
        if not message:
            return
        self.message = message
        self.log.append(message)
        chapter = _CHAPTER_RE.search(message)
        if chapter:
            self.page = int(chapter.group(1))
            if chapter.group(2):
                self.total_pages = int(chapter.group(2))
        chunk = _CHUNK_RE.search(message)
        if chunk:
            self.chunk = int(chunk.group(1))
            if chunk.group(2):
                self.chunk_total = int(chunk.group(2))
            elif self.chunk > self.chunk_total:
                self.chunk_total = self.chunk
        if self.page and self.total_pages and self.chunk and self.chunk_total:
            within = (self.page - 1) + (self.chunk - 1) / self.chunk_total
            self.percent = round(10 + 80 * within / self.total_pages)
        elif self.page and self.total_pages:
            self.percent = round(10 + 80 * (self.page - 1) / self.total_pages)
        lowered = message.lower()
        if "endpoint" in lowered or "waiting for model" in lowered:
            self.percent = max(self.percent, 2)
        if "assembl" in lowered or "m4b" in lowered:
            self.percent = max(self.percent, 95)

    def finish(self, ok: bool) -> None:
        """Mark the render as finished."""
        self.percent = 100 if ok else self.percent
        self.message = "Renderizado completado." if ok else "Renderizado con errores."
        self.log.append(self.message)

    def lines(self) -> list[str]:
        """Return the human-readable progress panel."""
        pages = f"{self.page}/{self.total_pages}" if self.total_pages else f"{self.page}/?"
        chunks = f"{self.chunk}/{self.chunk_total}" if self.chunk_total else "-"
        return [
            f"Estado: {self.message}",
            f"Página: {pages}    Chunk: {chunks}",
            f"[{_progress_bar(self.percent)}] {self.percent:3d}%",
            "",
            "Últimos eventos:",
            *(list(self.log)[-8:] or ["(sin eventos aún)"]),
        ]


@dataclass
class FileBrowser:
    """Directory browser used by file and directory fields."""

    start: str
    mode: str
    path: Path = field(init=False)
    entries: list[Path] = field(default_factory=list, init=False)
    selected: int = 0
    chosen: str = ""
    warning: str = ""
    field_name: str = ""

    def __post_init__(self) -> None:
        start = Path(self.start).expanduser()
        self.path = (
            start if start.is_dir() else (start.parent if start.parent != start else Path.cwd())
        )
        if not self.path.is_dir():
            self.path = Path.home()
        self.refresh()

    def refresh(self) -> None:
        """Reload the current directory and apply the extension filter."""
        self.warning = ""
        try:
            children = sorted(
                self.path.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())
            )
        except OSError as exc:
            self.warning = str(exc)
            self.entries = []
            self.selected = 0
            return
        parent = self.path.parent if self.path.parent != self.path else None
        self.entries = [
            *([parent] if parent is not None else []),
            *(item for item in children if self._allowed(item)),
        ]
        self.selected = min(self.selected, max(len(self.entries) - 1, 0))

    def _allowed(self, item: Path) -> bool:
        if item.is_dir():
            return True
        if self.mode == "dir":
            return False
        extension = item.suffix.lower()
        if self.mode == "book":
            return extension in BOOK_EXTENSIONS
        if self.mode == "audio":
            return extension in AUDIO_EXTENSIONS
        if self.mode == "text":
            return extension in TEXT_EXTENSIONS
        if self.mode == "image":
            return extension in IMAGE_EXTENSIONS
        return True

    def move(self, delta: int) -> None:
        """Move the selection by ``delta`` entries."""
        if not self.entries:
            return
        self.selected = (self.selected + delta) % len(self.entries)

    def up(self) -> None:
        """Go to the parent directory."""
        parent = self.path.parent
        if parent == self.path:
            return
        self.path = parent
        self.selected = 0
        self.refresh()

    def enter(self) -> bool:
        """Open the selected directory or choose the selected file."""
        if not self.entries:
            self.warning = "No hay entradas disponibles."
            return False
        item = self.entries[self.selected]
        if item.is_dir():
            self.path = item.resolve()
            self.selected = 0
            self.refresh()
            return False
        if self.mode == "dir":
            self.warning = "Esta pantalla solo permite directorios."
            return False
        self.chosen = str(item.resolve())
        return True

    def lines(self) -> list[str]:
        """Return the browser panel."""
        shown: list[str] = [
            f"Explorador [{self.mode}]: {self.path}",
            "↑↓ mover · Enter abrir/elegir · Esc cancelar · ←/PgUp padre",
        ]
        for index, item in enumerate(self.entries[:40]):
            marker = ">" if index == self.selected else " "
            label = (
                ".." if item == self.path.parent and item != self.path else item.name or str(item)
            )
            suffix = "/" if item.is_dir() else ""
            shown.append(f" {marker} {label}{suffix}")
        if len(self.entries) > 40:
            shown.append(f" ... {len(self.entries) - 40} entradas más")
        if self.warning:
            shown.append(f"! {self.warning}")
        return shown


@dataclass
class AudiobookTui:
    """Headless TUI controller with file browsing and progress screens."""

    values: TuiValues = field(default_factory=TuiValues)
    screen: str = "Libro"
    focus: dict[str, int] = field(default_factory=lambda: {name: 0 for name in SCREENS})
    editing: str | None = None
    buffer: str = ""
    browser: FileBrowser | None = None
    message: str = ""
    help: bool = False
    done: bool = False
    progress: ProgressState = field(default_factory=ProgressState)
    result: RenderResult | None = None
    error: str = ""
    running: bool = False
    queue: Queue[str] = field(default_factory=Queue)
    finished: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def handle(self, key: int) -> None:
        """Handle one curses key using the active modal/screen state."""
        if self.browser is not None:
            self._handle_browser(key)
            return
        if self.editing is not None:
            self._handle_edit(key)
            return
        if self.help:
            if key in CANCEL_KEYS or key in CONFIRM_KEYS or key == ord("?"):
                self.help = False
            return
        if key == curses.KEY_F1 or key == ord("?"):
            self.help = True
            return
        if key == ord("q") or key == curses.KEY_F10:
            self.done = True
            return
        if key in CANCEL_KEYS:
            self._set_screen(SCREENS[max(0, SCREENS.index(self.screen) - 1)])
            return
        if key in {curses.KEY_NPAGE, ord("]")}:
            self._set_screen(SCREENS[min(len(SCREENS) - 1, SCREENS.index(self.screen) + 1)])
            return
        if key in {curses.KEY_PPAGE, ord("[")}:
            self._set_screen(SCREENS[max(0, SCREENS.index(self.screen) - 1)])
            return
        fields = FIELDS[self.screen]
        if not fields:
            return
        if key in {curses.KEY_UP, 9}:
            self._move(-1)
            return
        if key in {curses.KEY_DOWN, 353}:
            self._move(1)
            return
        if key in CONFIRM_KEYS:
            self._activate(fields[self.focus[self.screen]])
            return
        if key == ord("o"):
            spec = fields[self.focus[self.screen]]
            if spec.kind in {"file", "dir"}:
                start = str(getattr(self.values, spec.name)) or self.values.jobs_dir
                self.browser = FileBrowser(start, spec.mode or spec.kind)
                self.browser.field_name = spec.name
                self.message = ""
            else:
                self.message = "Este campo no tiene explorador."
            return
        if key == 32:
            spec = fields[self.focus[self.screen]]
            if spec.kind == "bool":
                self._toggle(spec)

    def tick(self) -> None:
        """Drain worker progress and switch to the result screen when ready."""
        while True:
            try:
                message = self.queue.get_nowait()
            except Empty:
                break
            self.progress.observe(message)
        if self.finished.is_set() and self.screen == "Progreso":
            self.progress.finish(not self.error)
            self.screen = "Resultado"

    def lines(self, width: int = 92) -> list[str]:
        """Return the text lines for the active screen."""
        tabs = " ".join(
            f"[{i + 1}:{name}]" if name == self.screen else f" {i + 1}:{name} "
            for i, name in enumerate(SCREENS)
        )
        shown = [
            "VoxCPM2 · Audiolibro M4B",
            _short(tabs, width),
            "",
        ]
        if self.help:
            shown.extend(self._help_lines())
            return [_short(line, width) for line in shown]
        if self.screen == "Progreso":
            shown.extend(self.progress.lines())
        elif self.screen == "Resultado":
            shown.extend(self._result_lines())
        else:
            fields = FIELDS[self.screen]
            focus = self.focus[self.screen]
            for index, spec in enumerate(fields):
                marker = ">" if index == focus else " "
                value = self._display_value(spec)
                label = f"{marker} {spec.label}"
                shown.append(f"{_short(label, 42):<42} {_short(value, max(8, width - 43))}")
            shown.append("")
            if self.screen == "Opciones":
                shown.append("Solo T4: el render usa GPU gratuita de Colab; sin fallback de pago.")
            shown.append("Enter editar/activar · o explorar · ↑↓/Tab mover · PgUp/PgDn pantallas")
            shown.append("Espacio alterna booleanos · F1/? ayuda · q salir")
        if self.browser is not None:
            shown.extend(["", *self.browser.lines()])
        if self.message:
            shown.extend(["", _short(self.message, width)])
        return [_short(line, width) for line in shown]

    def register_voice(self) -> None:
        """Register a cloned voice from the selected audio and transcript."""
        missing = [
            label
            for label, value in (
                ("nombre", self.values.voice_name),
                ("audio", self.values.ref_audio),
                ("transcripción", self.values.ref_text),
            )
            if not value
        ]
        if missing:
            self.message = f"Faltan: {', '.join(missing)}."
            return
        try:
            transcript = Path(self.values.ref_text).expanduser().read_text(encoding="utf-8")
            voice = _add_voice(
                _path(self.values.voices_dir),
                self.values.voice_name,
                Path(_path(self.values.ref_audio)),
                transcript,
                self.values.kind or "narrator",
            )
        except (VoiceRegistryError, OSError, UnicodeError) as exc:
            self.message = f"Error registrando voz: {exc}"
            return
        name = getattr(voice, "name", self.values.voice_name)
        cast = [item.strip() for item in self.values.cast.split(",") if item.strip()]
        if name not in cast:
            cast.append(name)
        self.values.cast = ",".join(cast)
        self.message = f"Voz registrada: {name}."

    def start(self) -> None:
        """Start the render in a worker thread and open the progress screen."""
        if self.running:
            self.message = "Ya hay un render en curso."
            return
        try:
            args = build_render_args(self.values)
        except (ValueError, OSError) as exc:
            self.message = f"No se puede iniciar: {exc}"
            return
        if not args.job and not Path(args.source).expanduser().is_file():
            self.message = f"No existe el libro: {args.source}"
            return
        if not Path(self.values.voices_dir).expanduser().is_dir():
            self.message = f"No existe el registro de voces: {self.values.voices_dir}"
            return
        while not self.queue.empty():
            self.queue.get_nowait()
        self.progress = ProgressState()
        self.result = None
        self.error = ""
        self.finished.clear()
        self.running = True
        self.screen = "Progreso"
        self.thread = threading.Thread(target=self._worker, args=(args,), daemon=True)
        self.thread.start()

    def _worker(self, args: argparse.Namespace) -> None:
        def emit(message: str) -> None:
            self.queue.put(str(message))

        try:
            self.result = asyncio.run(run_render(args, progress=emit, quiet=True))
            emit("Renderizado completado.")
        except Exception as exc:
            self.error = str(exc)
            emit(f"Error: {exc}")
        finally:
            self.running = False
            self.finished.set()

    def _set_screen(self, screen: str) -> None:
        if self.running and screen != "Progreso":
            self.message = "El render está en curso."
            return
        self.screen = screen
        self.message = ""

    def _move(self, delta: int) -> None:
        fields = FIELDS[self.screen]
        self.focus[self.screen] = (self.focus[self.screen] + delta) % len(fields)

    def _activate(self, spec: FieldSpec) -> None:
        if spec.kind == "bool":
            self._toggle(spec)
        elif spec.kind == "button":
            if spec.name == "start":
                self.start()
            elif spec.name == "register_voice":
                self.register_voice()
        elif spec.kind == "int":
            self.editing = spec.name
            self.buffer = str(getattr(self.values, spec.name))
        else:
            self.editing = spec.name
            self.buffer = _path(str(getattr(self.values, spec.name)))
        self.message = ""

    def _toggle(self, spec: FieldSpec) -> None:
        setattr(self.values, spec.name, not bool(getattr(self.values, spec.name)))

    def _handle_edit(self, key: int) -> None:
        spec = self._spec(self.editing or "")
        if key in CONFIRM_KEYS:
            self._commit(spec)
            self.editing = None
            return
        if key in CANCEL_KEYS:
            self.editing = None
            return
        if key in BACKSPACE_KEYS:
            self.buffer = self.buffer[:-1]
            return
        if 32 <= key < 256:
            self.buffer += chr(key)

    def _commit(self, spec: FieldSpec) -> None:
        try:
            value: object = int(self.buffer) if spec.kind == "int" else self.buffer
        except ValueError:
            self.message = f"{spec.label}: se esperaba un número."
            return
        if spec.kind in {"file", "dir"}:
            value = _path(str(value))
        setattr(self.values, spec.name, value)

    def _handle_browser(self, key: int) -> None:
        browser = self.browser
        if browser is None:
            return
        if key in CANCEL_KEYS:
            self.browser = None
            return
        if key == curses.KEY_UP:
            browser.move(-1)
        elif key == curses.KEY_DOWN:
            browser.move(1)
        elif key in CONFIRM_KEYS:
            if browser.enter():
                setattr(self.values, browser.field_name, browser.chosen)
                self.browser = None
                self.message = f"Seleccionado: {browser.chosen}"
        elif key in {curses.KEY_LEFT, curses.KEY_PPAGE, curses.KEY_HOME}:
            browser.up()
        elif key in {curses.KEY_NPAGE, curses.KEY_END}:
            browser.move(9)

    def _spec(self, name: str) -> FieldSpec:
        for spec in FIELDS[self.screen]:
            if spec.name == name:
                return spec
        return FieldSpec(name, name)

    def _display_value(self, spec: FieldSpec) -> str:
        if spec.kind == "button":
            return "<Enter>"
        value = getattr(self.values, spec.name)
        if spec.kind == "bool":
            return "[x]" if value else "[ ]"
        if self.editing == spec.name:
            return self.buffer + "▌"
        return str(value) or "(vacío)"

    def _result_lines(self) -> list[str]:
        if self.error:
            return [
                f"Error: {self.error}",
                "",
                "Enter/PgUp volver a Opciones · q salir",
            ]
        result = self.result
        if result is None:
            return ["Sin resultado.", "Enter volver a Opciones · q salir"]
        return [
            "Renderizado completado.",
            f"M4B:     {result.output_path}",
            f"Capítulos: {result.chapters}",
            f"Chunks nuevos: {result.chunks}",
            "",
            "Enter/PgUp volver a Opciones · q salir",
        ]

    @staticmethod
    def _help_lines() -> list[str]:
        return [
            "Libro: elige el EPUB/PDF/TXT/MD/DOCX/MOBI/AZW3 y dónde guardar el job.",
            "Voces: registra audio + transcripción, luego fija narrador/reparto.",
            "Opciones: ajusta capítulos/chunks y lanza el render en T4.",
            "Progreso: páginas y porcentaje calculados desde los chunks del renderer.",
            "Teclas: ↑↓/Tab mover · Enter editar · o explorar · Espacio alternar.",
            "PgUp/PgDn cambiar de pantalla · Esc atrás · q/F10 salir.",
            "",
            "Enter/Esc cerrar ayuda.",
        ]


def build_render_args(values: TuiValues) -> argparse.Namespace:
    """Convert collected TUI values into the same namespace as the CLI."""
    common = [
        "--voices-dir",
        _path(values.voices_dir),
        "--jobs-dir",
        _path(values.jobs_dir),
        "--language",
        values.language or "es",
        "--chunk-chars",
        str(int(values.chunk_chars)),
        "--narrator",
        values.narrator or values.voice_name or "narrator",
        "--cast",
        values.cast or values.narrator or values.voice_name,
        "--gpu",
        values.gpu or "T4",
    ]
    flags: list[str] = []
    for name, enabled in (
        ("--no-llm", values.no_llm),
        ("--replan", values.replan),
        ("--fake", values.fake),
        ("--keep-session", values.keep_session),
        ("--no-loudnorm", values.no_loudnorm),
    ):
        if enabled:
            flags.append(name)
    if values.job:
        argv = ["resume", "--job", _path(values.job), *common, *flags]
    else:
        if not values.source:
            raise ValueError("falta el libro de entrada")
        argv = [
            "render",
            _path(values.source),
            *common,
            "--chapter-chars",
            str(int(values.chapter_chars)),
            *flags,
        ]
        if values.title:
            argv.extend(["--title", values.title])
        if values.author:
            argv.extend(["--author", values.author])
        if values.cover:
            argv.extend(["--cover", _path(values.cover)])
    return build_parser().parse_args(argv)


def _run(stdscr: object) -> int:
    app = AudiobookTui()
    curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.timeout(120)
    while not app.done:
        app.tick()
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        for row, line in enumerate(app.lines(width)):
            if row >= height - 1:
                break
            try:
                stdscr.addnstr(row, 0, line, width - 1)
            except curses.error:
                pass
        stdscr.refresh()
        key = stdscr.getch()
        if key != -1:
            app.handle(key)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Launch the interactive TUI; requires a real terminal with curses."""
    del argv
    term = os.environ.get("TERM", "")
    if not sys.stdin.isatty() or not sys.stdout.isatty() or term in {"", "dumb"}:
        print("voxcpm2-book tui requiere una terminal interactiva (TERM válido)", file=sys.stderr)
        return 2
    try:
        return curses.wrapper(_run)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
