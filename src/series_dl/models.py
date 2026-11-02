from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from pathlib import Path


@dataclass(slots=True)
class Series:
    """A series returned by a connector's search."""

    id: str
    title: str
    year: int | None = None
    poster: str | None = None
    description: str | None = None
    kind: str | None = None  # "Dizi", "Anime", ...
    released: date | None = None  # when the first episode aired
    country: str | None = None
    flag: str | None = None  # the country's flag emoji
    rating: float | None = None  # IMDb score, when the source knows it
    genres: list[str] = field(default_factory=list)  # "Aksiyon", "Komedi", ...


@dataclass(slots=True)
class Episode:
    """A single downloadable episode."""

    id: str
    series_title: str
    season: int
    episode: int
    title: str | None = None
    url: str | None = None
    series_id: str | None = None


@dataclass(slots=True)
class NewEpisode:
    """A recently added episode, with the series it belongs to."""

    series: Series
    episode: Episode
    added: str | None = None  # free text shown as-is, e.g. "2 saat önce"


@dataclass(slots=True)
class CatalogPage:
    """One page of a connector's browsable series catalog (see SeriesConnector.browse)."""

    series: list[Series]
    page: int = 1
    total: int = 0  # matching series across all pages, when the source reports it
    has_more: bool = False  # whether a next page exists


@dataclass(slots=True)
class FilterOption:
    """One choice in a catalog filter: what goes to the source, what people see."""

    value: str
    label: str


@dataclass(slots=True)
class CatalogFilters:
    """The filters a connector's catalog understands (see SeriesConnector.catalog_filters).

    An empty list hides that filter. ``kinds``, ``genres`` and ``countries``
    values go to :meth:`SeriesConnector.browse` as ``kind``, ``genre`` and
    ``country``; ``years``, newest first, as ``year``. A genre's label should
    match the names in :attr:`Series.genres`, so a show's tags can open the
    catalog filtered by them.
    """

    kinds: list[FilterOption] = field(default_factory=list)
    genres: list[FilterOption] = field(default_factory=list)
    countries: list[FilterOption] = field(default_factory=list)
    years: list[int] = field(default_factory=list)


@dataclass(slots=True)
class Subtitle:
    """A subtitle file (WebVTT, SRT or ASS) for a stream."""

    url: str
    language: str = ""  # "tr", "en", ... ; shown and matched against the preference
    label: str = ""  # e.g. "Türkçe (SDH)"; the language name when empty


@dataclass(slots=True)
class Stream:
    """Where to play an episode from without downloading it."""

    url: str
    # Sent with every request for the stream, its playlists and segments.
    # Include the User-Agent the URL was resolved with: sources often tie
    # their signed URLs to the client that asked for them.
    headers: dict[str, str] = field(default_factory=dict)
    # Episodes are on-demand. Some CDNs leave #EXT-X-ENDLIST off their
    # playlists, which makes players treat them as live: no duration, no
    # seeking. Unless this is set, the player's proxy adds the end marker.
    live: bool = False
    # Subtitle files the source offers besides those listed in an HLS master
    # playlist, which the player finds on its own.
    subtitles: list[Subtitle] = field(default_factory=list)


@dataclass(slots=True)
class DownloadItem:
    """An episode paired with the destination path chosen by the downloader."""

    episode: Episode
    dest: Path


@dataclass(slots=True)
class DownloadResult:
    """What a connector reports for one episode after a batch finishes."""

    episode_id: str
    path: Path | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.path is not None and self.error is None


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class DownloadJob:
    """Mutable state for one queued episode shown in the UI."""

    item: DownloadItem
    status: JobStatus = JobStatus.QUEUED
    progress: float = 0.0
    speed: str = ""
    eta: str = ""
    error: str | None = None

    @property
    def episode(self) -> Episode:
        return self.item.episode

    @property
    def dest(self) -> Path:
        return self.item.dest

    @property
    def is_finished(self) -> bool:
        return self.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED)


@dataclass
class Settings:
    """Persisted user settings."""

    download_dir: Path
    concurrency: int = 2
    include_episode_title: bool = True
    connector: str = "diziwatch"
    theme: str = "gece"
    # Subtitle language the player picks on its own; "" keeps subtitles off.
    subtitle_language: str = "tr"
    # Audio language the player switches to when a stream has several; ""
    # keeps the source's default.
    audio_language: str = "ja"
    schema_version: int = 2

    def normalize(self) -> "Settings":
        self.download_dir = Path(self.download_dir).expanduser()
        self.concurrency = max(1, int(self.concurrency))
        self.include_episode_title = bool(self.include_episode_title)
        return self

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "download_dir": str(self.download_dir),
            "concurrency": self.concurrency,
            "include_episode_title": self.include_episode_title,
            "connector": self.connector,
            "theme": self.theme,
            "subtitle_language": self.subtitle_language,
            "audio_language": self.audio_language,
        }

    @classmethod
    def from_dict(cls, data: dict, fallback_dir: Path) -> "Settings":
        raw_dir = data.get("download_dir") or str(fallback_dir)
        raw_concurrency = data.get("concurrency", 2)
        concurrency = 2 if raw_concurrency is None else int(raw_concurrency)
        schema_version = int(data.get("schema_version", 1) or 1)
        audio_language = str(data.get("audio_language", "ja") or "")
        if schema_version < 2 and not audio_language:
            # Before version 2 "" was never picked by hand, only the old default.
            audio_language = "ja"
        return cls(
            download_dir=Path(raw_dir).expanduser(),
            concurrency=concurrency,
            include_episode_title=bool(data.get("include_episode_title", True)),
            connector=str(data.get("connector", "diziwatch") or "diziwatch"),
            theme=str(data.get("theme", "gece") or "gece"),
            subtitle_language=str(data.get("subtitle_language", "tr") or ""),
            audio_language=audio_language,
            schema_version=max(schema_version, 2),
        ).normalize()
