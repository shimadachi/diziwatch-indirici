"""Subtitles the app shows itself: WebVTT, SRT and ASS, from files or streams.

Qt shows subtitle tracks embedded in a file (MKV), but not those of an HLS
stream, and not files sitting next to a download. Those are parsed here and
drawn over the video by the player.
"""

from __future__ import annotations

import bisect
import html
import re
import threading
from dataclasses import dataclass
from pathlib import Path

SUBTITLE_EXTENSIONS = (".vtt", ".srt", ".ass", ".ssa")

LANGUAGE_NAMES = {
    "tr": "Türkçe",
    "en": "İngilizce",
    "ja": "Japonca",
    "ko": "Korece",
    "zh": "Çince",
    "de": "Almanca",
    "fr": "Fransızca",
    "es": "İspanyolca",
    "it": "İtalyanca",
    "pt": "Portekizce",
    "ru": "Rusça",
    "ar": "Arapça",
    "az": "Azerbaycanca",
}
_ALIASES = {
    "tur": "tr", "turkish": "tr", "türkçe": "tr", "turkce": "tr",
    "eng": "en", "english": "en", "ingilizce": "en", "i̇ngilizce": "en",
    "jpn": "ja", "jap": "ja", "japanese": "ja", "kor": "ko", "korean": "ko",
    "chi": "zh", "zho": "zh", "chinese": "zh", "ger": "de", "deu": "de", "german": "de",
    "fre": "fr", "fra": "fr", "french": "fr", "spa": "es", "spanish": "es",
    "ita": "it", "italian": "it", "por": "pt", "portuguese": "pt",
    "rus": "ru", "russian": "ru", "ara": "ar", "arabic": "ar", "aze": "az",
    # The Turkish names this app shows, so a track labelled with one is recognised.
    **{name.lower(): code for code, name in LANGUAGE_NAMES.items()},
}

_TIME = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
_ASS_TIME = re.compile(r"(\d+):(\d{2}):(\d{2})[.,](\d{1,3})")
_TAG = re.compile(r"<[^>]*>")
_ASS_OVERRIDE = re.compile(r"\{\\[^}]*\}")


@dataclass(frozen=True, order=True)
class Cue:
    start: int  # milliseconds
    end: int
    text: str


class SubtitleTrack:
    """A subtitle track the app draws itself.

    A streamed track can be shown while it's still loading: ``add`` merges
    cues from a background thread, and readers always see a consistent list.
    """

    def __init__(self, label: str, language: str = "", cues=()) -> None:
        self.label = label
        self.language = language
        self._lock = threading.Lock()
        self._index: tuple[list[int], list[Cue]] = ([], [])
        self.add(cues)

    @property
    def cues(self) -> list[Cue]:
        return self._index[1]

    def add(self, cues) -> None:
        with self._lock:
            merged = sorted(set(self._index[1]).union(cues))
            self._index = ([cue.start for cue in merged], merged)  # swapped in one step

    def text_at(self, position: int) -> str:
        """Every cue showing at ``position`` (ms), oldest first."""
        starts, cues = self._index
        index = bisect.bisect_right(starts, position)
        showing = [cue.text for cue in cues[max(0, index - 8) : index] if cue.end > position]
        return "\n".join(showing)


def normalize_language(value: str | None) -> str:
    """"tur", "Turkish", "tr-TR", "Türkçe" -> "tr"."""
    if not value:
        return ""
    value = value.strip().lower().replace("_", "-")
    base = re.split(r"[-.]", value, maxsplit=1)[0]
    if base in LANGUAGE_NAMES:
        return base
    return _ALIASES.get(value, _ALIASES.get(base, base))


def language_from_label(label: str) -> str:
    """"Türkçe", "English" -> a language code; "" when the label isn't a language."""
    code = normalize_language(label)
    return code if code in LANGUAGE_NAMES else ""


def language_label(language: str, fallback: str = "") -> str:
    code = normalize_language(language)
    return LANGUAGE_NAMES.get(code) or fallback or language or "Altyazı"


def decode(data: bytes) -> str:
    """UTF-8 (with or without BOM), else Windows Turkish, as many .srt files are.

    Anything before a WebVTT header goes: some CDNs put an image header in
    front of every HLS segment, subtitles included.
    """
    header = data.find(b"WEBVTT")
    if header > 0:
        data = data[header:]
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1254", "replace")


def clean_text(text: str) -> str:
    """Plain text from a cue: no HTML-ish tags, ASS overrides or entities."""
    text = _ASS_OVERRIDE.sub("", text).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    text = html.unescape(_TAG.sub("", text))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _ms(match: re.Match) -> int:
    hours, minutes, seconds, fraction = match.groups()
    millis = int(fraction.ljust(3, "0")[:3])
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + millis


def parse(text: str) -> list[Cue]:
    """Cues from WebVTT, SRT or ASS text; unreadable parts are skipped."""
    text = text.lstrip("﻿")
    if "[Events]" in text or text.lstrip().startswith("[Script Info]"):
        return _parse_ass(text)
    return _parse_blocks(text)


def _parse_blocks(text: str) -> list[Cue]:
    """WebVTT and SRT share a shape: an optional id, a timing line, the text."""
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("\r\n", "\n")):
        lines = block.strip("\n").split("\n")
        timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue  # WEBVTT header, NOTE, STYLE or REGION blocks
        start_text, _, end_text = lines[timing].partition("-->")
        start, end = _TIME.search(start_text), _TIME.search(end_text)
        if not start or not end:
            continue
        body = clean_text("\n".join(lines[timing + 1 :]))
        if body:
            cues.append(Cue(_ms(start), _ms(end), body))
    return cues


def _parse_ass(text: str) -> list[Cue]:
    fields: list[str] = []
    cues = []
    in_events = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_events = stripped.lower() == "[events]"
            continue
        if not in_events:
            continue
        if stripped.lower().startswith("format:"):
            fields = [name.strip().lower() for name in stripped[7:].split(",")]
        elif stripped.lower().startswith("dialogue:") and fields:
            values = stripped[9:].split(",", len(fields) - 1)
            if len(values) < len(fields):
                continue
            row = dict(zip(fields, values, strict=False))
            start = _ASS_TIME.search(row.get("start", ""))
            end = _ASS_TIME.search(row.get("end", ""))
            body = clean_text(row.get("text", ""))
            if start and end and body:
                cues.append(Cue(_ms(start), _ms(end), body))
    return cues


def load(path: Path) -> list[Cue]:
    return parse(decode(path.read_bytes()))


def _srt_time(ms: int) -> str:
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def to_srt(cues: list[Cue]) -> str:
    """SRT text for ``cues``: what a download saves, as every player reads it."""
    return "".join(
        f"{number}\n{_srt_time(cue.start)} --> {_srt_time(cue.end)}\n{cue.text}\n\n"
        for number, cue in enumerate(cues, start=1)
    )


def find_sidecars(video: Path) -> list[tuple[Path, str]]:
    """Subtitle files next to ``video``: ``<name>.vtt`` or ``<name>.<language>.srt``.

    That is how yt-dlp names the subtitles it saves with a download.
    """
    try:
        siblings = sorted(video.parent.iterdir())
    except OSError:
        return []
    found = []
    for path in siblings:
        if path.suffix.lower() not in SUBTITLE_EXTENSIONS or not path.is_file():
            continue
        if path.stem == video.stem:
            found.append((path, ""))
        elif path.name.startswith(video.stem + "."):
            found.append((path, path.name[len(video.stem) + 1 : -len(path.suffix)]))
    return found


def load_sidecars(video: Path) -> list[SubtitleTrack]:
    tracks = []
    for path, language in find_sidecars(video):
        try:
            cues = load(path)
        except OSError:
            continue
        if cues:
            tracks.append(SubtitleTrack(language_label(language, path.name), language, cues))
    return tracks
