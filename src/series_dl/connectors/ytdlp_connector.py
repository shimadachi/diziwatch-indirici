from __future__ import annotations

import shutil
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from series_dl.connectors.base import ProgressCallback, SeriesConnector, run_batch
from series_dl.connectors.tracks import AudioChoice, keep_one_audio, pick_subtitle
from series_dl.models import DownloadItem, DownloadResult, Episode, Series, Subtitle

# ---------------------------------------------------------------------------
# Everything yt-dlp-specific lives here.
# The rest of the app only depends on SeriesConnector (see base.py).
#
# - A query that is a URL is treated as a series (playlist/channel/show page,
#   or a single video). Anything else goes through a yt-dlp search prefix.
# - Episodes come from the flat playlist entries; season/episode numbers are
#   taken from the extractor when present, else season 1 + playlist index.
# ---------------------------------------------------------------------------

DEFAULT_SEARCH_PREFIX = "ytsearch"


class DownloadCancelled(Exception):
    """Raised from a progress hook to abort yt-dlp when the batch is cancelled."""


def _is_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def _entry_url(entry: dict[str, Any]) -> str | None:
    return entry.get("webpage_url") or entry.get("url") or entry.get("original_url")


def _year(info: dict[str, Any]) -> int | None:
    year = info.get("release_year")
    if year:
        return int(year)
    upload_date = str(info.get("upload_date") or "")
    return int(upload_date[:4]) if upload_date[:4].isdigit() else None


def _format_speed(speed: float | None) -> str:
    if not speed:
        return ""
    value = float(speed)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f}{unit}/s"
        value /= 1024
    return ""


def _format_eta(eta: float | None) -> str:
    if eta is None:
        return ""
    minutes, seconds = divmod(int(eta), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


# Save the subtitle tracks next to the video as "<name>.<language>.<ext>",
# which is where the player looks; all but the preferred one are deleted
# afterwards (_keep_one_subtitle). Live chat replays aren't subtitles.
SUBTITLE_OPTIONS: dict[str, Any] = {
    "writesubtitles": True,
    "subtitleslangs": ["all", "-live_chat"],
    "subtitlesformat": "vtt/srt/ass/best",
}


def _keep_one_subtitle(info: dict[str, Any], preferred: str) -> None:
    """Delete the subtitle files yt-dlp saved, all but the one settings prefer."""
    saved = [
        (Subtitle(entry.get("url") or "", language, entry.get("name") or ""), entry)
        for language, entry in ((info or {}).get("requested_subtitles") or {}).items()
        if entry and entry.get("filepath")
    ]
    keep = pick_subtitle([subtitle for subtitle, _ in saved], preferred)
    for subtitle, entry in saved:
        if subtitle is not keep:
            Path(entry["filepath"]).unlink(missing_ok=True)


class YtDlpConnector(SeriesConnector):
    name = "ytdlp"
    search_prefix = DEFAULT_SEARCH_PREFIX

    # ----------------------------------------------------------------- helpers
    def _ydl(self, **overrides: Any):
        from yt_dlp import YoutubeDL

        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "ignoreerrors": "only_download",
        }
        options.update(overrides)
        return YoutubeDL(options)

    def _extract(self, url: str) -> dict[str, Any]:
        with self._ydl() as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError(f"Nothing found at {url}")
        return info

    def is_available(self) -> bool:
        try:
            import yt_dlp  # noqa: F401
        except ImportError:
            return False
        return True

    # ------------------------------------------------------------------ search
    def search(self, query: str, limit: int = 20) -> list[Series]:
        query = query.strip()
        if not query:
            return []

        if _is_url(query):
            info = self._extract(query)
            return [
                Series(
                    id=info.get("webpage_url") or query,
                    title=info.get("series") or info.get("title") or query,
                    year=_year(info),
                    poster=info.get("thumbnail"),
                    description=info.get("description"),
                )
            ]

        info = self._extract(f"{self.search_prefix}{limit}:{query}")
        results: list[Series] = []
        for entry in info.get("entries") or []:
            if not entry:
                continue
            url = _entry_url(entry)
            if not url:
                continue
            results.append(
                Series(
                    id=url,
                    title=entry.get("title") or url,
                    year=_year(entry),
                    poster=entry.get("thumbnail"),
                    description=entry.get("description"),
                )
            )
        return results[:limit]

    # ---------------------------------------------------------------- episodes
    def episodes(self, series: Series) -> list[Episode]:
        info = self._extract(series.id)
        entries = info.get("entries")
        if entries is None:
            # A single video: expose it as one episode.
            entries = [info]

        episodes: list[Episode] = []
        seen: set[str] = set()
        for index, entry in enumerate(entries, start=1):
            if not entry:
                continue
            url = _entry_url(entry)
            if not url or url in seen:
                continue
            seen.add(url)
            episodes.append(
                Episode(
                    id=str(entry.get("id") or url),
                    series_id=series.id,
                    series_title=series.title,
                    season=int(entry.get("season_number") or 1),
                    episode=int(entry.get("episode_number") or index),
                    title=entry.get("episode") or entry.get("title"),
                    url=url,
                )
            )
        return episodes

    # ---------------------------------------------------------------- download
    def download(
        self,
        items: Sequence[DownloadItem],
        on_progress: ProgressCallback,
        cancel: threading.Event,
    ) -> list[DownloadResult]:
        workers = max(1, self.settings.concurrency if self.settings else 1)
        results = run_batch(
            lambda item: self._download_one(item, on_progress, cancel),
            items,
            workers,
            "ytdlp",
        )
        return [result for result in results if result is not None]

    def _download_one(
        self,
        item: DownloadItem,
        on_progress: ProgressCallback,
        cancel: threading.Event,
    ) -> DownloadResult | None:
        if cancel.is_set():
            return None

        episode = item.episode
        url = episode.url or episode.id
        dest = Path(item.dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        final_path: list[Path] = []

        def progress_hook(status: dict[str, Any]) -> None:
            if cancel.is_set():
                raise DownloadCancelled()
            if status.get("status") == "downloading":
                total = status.get("total_bytes") or status.get("total_bytes_estimate")
                done = status.get("downloaded_bytes") or 0
                percent = done / total if total else 0.0
                on_progress(
                    episode.id,
                    percent,
                    _format_speed(status.get("speed")),
                    _format_eta(status.get("eta")),
                )

        def postprocessor_hook(status: dict[str, Any]) -> None:
            if status.get("status") == "finished":
                filepath = (status.get("info_dict") or {}).get("filepath")
                if filepath:
                    final_path[:] = [Path(filepath)]

        audio_language = self.settings.audio_language if self.settings else ""
        subtitle_language = self.settings.subtitle_language if self.settings else ""
        has_ffmpeg = shutil.which("ffmpeg") is not None
        options: dict[str, Any] = {
            "skip_download": False,
            "extract_flat": False,
            "ignoreerrors": False,
            "noplaylist": True,
            # Keep the standardized stem; yt-dlp picks the extension.
            "outtmpl": str(dest.with_suffix("")) + ".%(ext)s",
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            **(SUBTITLE_OPTIONS if subtitle_language else {}),
        }
        audio = None
        if has_ffmpeg:
            audio = AudioChoice(audio_language, "bv*+ba/b")
            options["format"] = audio
            options["merge_output_format"] = dest.suffix.lstrip(".") or "mkv"
            options["postprocessors"] = [
                {"key": "FFmpegVideoRemuxer", "preferedformat": options["merge_output_format"]}
            ]
        else:
            # Without ffmpeg we cannot merge separate streams.
            options["format"] = "b"

        try:
            with self._ydl(**options) as ydl:
                if audio is not None:
                    audio.ydl = ydl
                info = ydl.extract_info(url, download=True)
        except DownloadCancelled:
            return None
        except Exception as exc:  # noqa: BLE001 - reported per episode
            if cancel.is_set():
                return None
            return DownloadResult(episode.id, error=str(exc) or exc.__class__.__name__)

        if cancel.is_set():
            return None

        path = final_path[0] if final_path else None
        if path is None and info:
            downloads = info.get("requested_downloads") or []
            filepath = downloads[0].get("filepath") if downloads else info.get("filepath")
            path = Path(filepath) if filepath else None
        if path is None or not path.exists():
            return DownloadResult(episode.id, error="yt-dlp finished but no file was written")

        _keep_one_subtitle(info, subtitle_language)
        if has_ffmpeg:
            keep_one_audio(path, audio_language)
        on_progress(episode.id, 1.0, "", "")
        return DownloadResult(episode.id, path=path)
