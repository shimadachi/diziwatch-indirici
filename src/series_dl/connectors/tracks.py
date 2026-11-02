"""Which audio and subtitle a download keeps.

A download keeps one audio track and at most one subtitle, the ones the
player would start with: the language settings prefer when the source has
it, otherwise the source's own first one. A lone subtitle is kept whatever
its language; with subtitles turned off none is.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Protocol, TypeVar

from series_dl.gui.subtitles import language_from_label, normalize_language

FFMPEG_TIMEOUT = 600

# Keeps ffmpeg and ffprobe from flashing a console window on Windows.
HIDE_CONSOLE: dict[str, Any] = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
)


class _Track(Protocol):
    language: str
    label: str


T = TypeVar("T", bound=_Track)


def track_language(language: str | None, label: str = "") -> str:
    """"jpn", "ja-JP" -> "ja"; a track with only a name ("Japonca") goes by that."""
    return normalize_language(language) or language_from_label(label)


def pick_subtitle(subtitles: list[T], preferred: str) -> T | None:
    """The subtitle to keep: the preferred language, else the first; none when off."""
    preferred = normalize_language(preferred)
    if not preferred or not subtitles:
        return None
    matches = [s for s in subtitles if track_language(s.language, s.label) == preferred]
    return (_full(matches) or _full(subtitles))[0]


def _full(subtitles: list[T]) -> list[T]:
    """Forced tracks only cover foreign-language lines; the others come first."""
    return [s for s in subtitles if "forced" not in s.label.lower()] or subtitles


def _audio_only(fmt: dict[str, Any]) -> bool:
    return fmt.get("vcodec") == "none" and fmt.get("acodec") != "none"


class AudioChoice:
    """A yt-dlp ``format`` that takes the audio in the preferred language.

    yt-dlp calls it with the formats on offer. When some audio-only formats
    are in the preferred language, the others are hidden from ``spec``;
    otherwise ``spec`` picks as usual. Set ``ydl`` to the YoutubeDL using it
    before downloading: merging needs that instance's settings.
    """

    def __init__(self, preferred: str, spec: str) -> None:
        self.preferred = normalize_language(preferred)
        self.spec = spec
        self.ydl: Any = None
        # What the last call chose; a merge lists its parts in "requested_formats".
        self.chosen: list[dict[str, Any]] = []

    def __call__(self, ctx: dict[str, Any]):
        formats = ctx["formats"]
        if any(_audio_only(f) for f in formats):
            # An HLS variant without CODECS doesn't say it has no sound, and
            # yt-dlp won't add audio to it; next to audio renditions it has none.
            formats = [
                {**f, "acodec": "none"} if f.get("acodec") is None and f.get("vcodec") != "none"
                else f
                for f in formats
            ]
        if self.preferred:
            wanted = [
                f for f in formats
                if _audio_only(f)
                and track_language(f.get("language"), f.get("format_note") or "") == self.preferred
            ]
            if wanted:
                formats = [f for f in formats if not _audio_only(f) or f in wanted]
        self.chosen = list(self.ydl.build_format_selector(self.spec)({**ctx, "formats": formats}))
        return iter(self.chosen)

    def parts(self) -> list[dict[str, Any]]:
        """The formats yt-dlp downloads one after another for the chosen one."""
        if not self.chosen:
            return []
        first = self.chosen[0]
        return list(first.get("requested_formats") or [first])


def keep_one_audio(path: Path, preferred: str) -> None:
    """Drop all audio tracks but one from a file that came with several.

    Some streams carry every language in the same segments; the track kept
    is the preferred language when one is tagged with it, else the first.
    Without ffmpeg, or if remuxing fails, the file stays as it is.
    """
    if shutil.which("ffprobe") is None or shutil.which("ffmpeg") is None:
        return
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index:stream_tags=language,title", "-of", "json",
             str(path)],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT, check=True, **HIDE_CONSOLE,
        )
        streams = json.loads(probe.stdout or "{}").get("streams") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return
    if len(streams) < 2:
        return
    preferred = normalize_language(preferred)
    keep = next(
        (
            number for number, stream in enumerate(streams)
            if preferred and track_language(
                (stream.get("tags") or {}).get("language"),
                (stream.get("tags") or {}).get("title") or "",
            ) == preferred
        ),
        0,
    )
    temp = path.with_name(f"{path.stem}.audio{path.suffix}")
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(path),
             "-map", "0:v?", "-map", f"0:a:{keep}", "-map", "0:s?", "-c", "copy", str(temp)],
            capture_output=True, timeout=FFMPEG_TIMEOUT, check=True, **HIDE_CONSOLE,
        )
        temp.replace(path)
    except (OSError, subprocess.SubprocessError) as exc:
        temp.unlink(missing_ok=True)
        print(f"[indirme] {path.name}: fazla ses izleri silinemedi: {exc}", file=sys.stderr)
