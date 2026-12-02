"""Local reference-voice registry for the VoxCPM2 book renderer."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

DEFAULT_VOICE_ROOT = Path("data/voxcpm2_voices")
_AUDIO_SUFFIXES = {".wav", ".mp3", ".flac", ".m4a", ".ogg", ".opus", ".aac"}
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class VoiceRegistryError(RuntimeError):
    """A reference voice cannot be registered or loaded."""


def normalize_name(value: str) -> str:
    """Return a filesystem-safe voice name.

    Args:
        value: Human-provided voice name.

    Returns:
        Lowercase ASCII name using dashes and underscores.

    Raises:
        VoiceRegistryError: When the normalized name is empty or too long.
    """
    ascii_value = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    normalized = re.sub(r"[^a-z0-9]+", "-", ascii_value.lower()).strip("-")
    normalized = normalized[:64].strip("-")
    if not normalized or not _NAME_RE.fullmatch(normalized):
        raise VoiceRegistryError(f"invalid voice name: {value!r}")
    return normalized


@dataclass(frozen=True)
class VoiceRef:
    """One local reference clip and its exact transcript."""

    name: str
    ref_path: Path
    ref_text: str
    kind: str = "narrator"

    def to_dict(self) -> dict[str, str]:
        """Serialize the registry entry."""
        return {
            "name": self.name,
            "ref_file": self.ref_path.name,
            "ref_text": self.ref_text,
            "kind": self.kind,
        }


def voice_root(base: str | Path | None = None) -> Path:
    """Return the voice registry directory."""
    return Path(base) if base is not None else DEFAULT_VOICE_ROOT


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


def add_voice(
    root: str | Path,
    name: str,
    ref_path: str | Path,
    ref_text: str,
    kind: str = "narrator",
) -> VoiceRef:
    """Copy one reference clip into the registry and write its metadata.

    Args:
        root: Registry directory.
        name: Voice name used by the book plan.
        ref_path: Source reference audio.
        ref_text: Exact transcript of the reference clip.
        kind: Optional archetype label.

    Returns:
        The registered voice.

    Raises:
        VoiceRegistryError: When the source or metadata is invalid.
    """
    root_path = voice_root(root)
    safe_name = normalize_name(name)
    source = Path(ref_path).expanduser()
    if not source.is_file():
        raise VoiceRegistryError(f"reference audio not found: {source}")
    transcript = (ref_text or "").strip()
    if not transcript:
        raise VoiceRegistryError("reference transcript is required")
    suffix = source.suffix.lower()
    if suffix not in _AUDIO_SUFFIXES:
        raise VoiceRegistryError(
            f"unsupported reference audio type {suffix or source.name!r}; "
            f"expected {', '.join(sorted(_AUDIO_SUFFIXES))}"
        )
    root_path.mkdir(parents=True, exist_ok=True)
    target = root_path / f"{safe_name}{suffix}"
    if source.resolve() != target.resolve():
        shutil.copy2(source, target)
    voice = VoiceRef(
        name=safe_name,
        ref_path=target,
        ref_text=transcript,
        kind=(kind or "narrator").strip() or "narrator",
    )
    _atomic_write(
        root_path / f"{safe_name}.json",
        (json.dumps(voice.to_dict(), ensure_ascii=False, indent=2) + "\n").encode(),
    )
    return voice


def load_voice(root: str | Path, name: str) -> VoiceRef:
    """Load one registered voice.

    Args:
        root: Registry directory.
        name: Voice name or normalized name.

    Returns:
        The registered voice.

    Raises:
        VoiceRegistryError: When the entry or its audio is missing.
    """
    root_path = voice_root(root)
    safe_name = normalize_name(name)
    meta_path = root_path / f"{safe_name}.json"
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise VoiceRegistryError(f"voice not registered: {safe_name}") from exc
    except ValueError as exc:
        raise VoiceRegistryError(f"invalid voice metadata: {meta_path}") from exc
    ref_file = str(data.get("ref_file") or "")
    ref_path = root_path / ref_file
    if not ref_file or not ref_path.is_file():
        raise VoiceRegistryError(f"reference audio missing for voice: {safe_name}")
    transcript = str(data.get("ref_text") or "").strip()
    if not transcript:
        raise VoiceRegistryError(f"reference transcript missing for voice: {safe_name}")
    return VoiceRef(
        name=safe_name,
        ref_path=ref_path,
        ref_text=transcript,
        kind=str(data.get("kind") or "narrator"),
    )


def list_voices(root: str | Path) -> list[VoiceRef]:
    """Return every valid voice in the registry, sorted by name."""
    root_path = voice_root(root)
    if not root_path.is_dir():
        return []
    voices: list[VoiceRef] = []
    for meta_path in sorted(root_path.glob("*.json")):
        try:
            voices.append(load_voice(root_path, meta_path.stem))
        except VoiceRegistryError:
            continue
    return voices
