from __future__ import annotations

import os
import re
from pathlib import Path

from series_dl.models import Episode

DEFAULT_EXTENSION = ".mkv"

# Characters that are illegal in Windows file names (and awkward everywhere).
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE = re.compile(r"\s+")

_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _windows_rules(is_windows: bool) -> bool:
    return os.name == "nt" if is_windows is None else is_windows


def sanitize_component(value: str, max_length: int = 120, is_windows: bool | None = None) -> str:
    """Make a value safe to use as a file or folder name on the target OS."""
    text = _ILLEGAL.sub("_", str(value))
    text = _WHITESPACE.sub(" ", text).strip()

    if _windows_rules(is_windows):
        text = text.rstrip(". ")
        stem = text.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED:
            text = f"_{text}"

    if not text:
        text = "Untitled"

    if len(text) > max_length:
        text = text[:max_length].rstrip(". ")
    return text or "Untitled"


def format_episode_stem(episode: Episode, include_title: bool = True, is_windows: bool | None = None) -> str:
    """Build the standardized ``Series - SxxEyy`` stem (optionally with a title)."""
    series = sanitize_component(episode.series_title, is_windows=is_windows)
    marker = f"S{episode.season:02d}E{episode.episode:02d}"
    stem = f"{series} - {marker}"

    if include_title and episode.title:
        clean_title = sanitize_component(episode.title, is_windows=is_windows)
        if clean_title and clean_title.lower() != series.lower():
            stem = f"{stem} - {clean_title}"
    return stem


def dest_path(
    download_dir: Path | str,
    episode: Episode,
    include_title: bool = True,
    extension: str = DEFAULT_EXTENSION,
    is_windows: bool | None = None,
) -> Path:
    """Return ``<download_dir>/<Series>/<stem><ext>`` for an episode (not yet de-duplicated)."""
    ext = extension if extension.startswith(".") else f".{extension}"
    series_dir = sanitize_component(episode.series_title, is_windows=is_windows)
    stem = format_episode_stem(episode, include_title=include_title, is_windows=is_windows)
    return Path(download_dir).expanduser() / series_dir / f"{stem}{ext}"


def unique_path(path: Path) -> Path:
    """Return a free path, appending `` (2)``, `` (3)`` ... when needed."""
    if not path.exists():
        return path

    parent, stem, suffix = path.parent, path.stem, path.suffix
    counter = 2
    while True:
        candidate = parent / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1
