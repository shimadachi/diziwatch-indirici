from __future__ import annotations

import queue
import re
import threading
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Sequence
from typing import Any, TypeVar
from urllib.parse import urljoin, urlsplit

from series_dl.models import (
    CatalogFilters,
    CatalogPage,
    DownloadItem,
    DownloadResult,
    Episode,
    NewEpisode,
    Series,
    Settings,
    Stream,
    Subtitle,
)

# on_progress(episode_id, percent (0.0-1.0), speed, eta)
ProgressCallback = Callable[[str, float, str, str], None]

IMAGE_USER_AGENT = "Mozilla/5.0 (compatible; diziwatch-indirici)"
IMAGE_TIMEOUT = 15
IMAGE_MAX_BYTES = 8 * 1024 * 1024

SUBTITLE_FILES = (".vtt", ".srt", ".ass", ".ssa")
_SUBTITLE_KINDS = {"captions", "subtitles", "subtitle", "caption", "forced"}
# Keys whose values are subtitle URLs even when they don't end in a subtitle
# extension, as on players that serve them through a script endpoint.
_SUBTITLE_KEYS = {"subtitle", "subtitles", "caption", "captions", "texttracks"}
_NOT_SUBTITLES = {"thumbnails", "thumbnail", "chapters", "metadata", "descriptions"}
_URL_KEYS = ("file", "src", "url", "path", "link")
_LANGUAGE_KEYS = ("srclang", "language", "lang", "languageCode", "code")
_LABEL_KEYS = ("label", "name", "title")
# Playerjs: "[Türkçe]https://.../tr.vtt,[English]https://.../en.vtt"
_PLAYERJS = re.compile(r"\[([^\]]*)\]\s*([^,\s]+)")


def find_subtitles(config: Any, base_url: str = "") -> list[Subtitle]:
    """Subtitle files in a web player's configuration, whatever the player.

    Understands JW Player style ``tracks`` lists (``{file, label, kind}``),
    ``<track>`` style entries (``{src, srclang, label}``), explicit
    ``subtitles`` lists (``{url, label, lang}``, even when the URL has no
    subtitle extension) and Playerjs ``subtitle`` strings
    (``"[Türkçe]https://…/tr.vtt,[English]…"``). Thumbnail and chapter tracks
    are skipped. Relative URLs are resolved against ``base_url`` (usually the
    embed page).
    """
    found: dict[str, Subtitle] = {}

    def add(url: str, language: str = "", label: str = "") -> None:
        url = url.strip()
        if url and not url.startswith(("data:", "blob:")):
            absolute = urljoin(base_url, url)
            found.setdefault(absolute, Subtitle(absolute, language.strip(), label.strip()))

    def walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            url = next((value[k] for k in _URL_KEYS if isinstance(value.get(k), str)), "")
            kind = str(value.get("kind") or value.get("type") or "").lower()
            lowered = url.lower()
            looks_like_file = urlsplit(lowered).path.endswith(SUBTITLE_FILES)
            listed_as_subtitle = key in _SUBTITLE_KEYS
            if (
                url
                and kind not in _NOT_SUBTITLES
                and "thumb" not in lowered
                and "sprite" not in lowered
                and (listed_as_subtitle or looks_like_file or kind in _SUBTITLE_KINDS)
            ):
                language = next((str(value[k]) for k in _LANGUAGE_KEYS if value.get(k)), "")
                label = next((str(value[k]) for k in _LABEL_KEYS if value.get(k)), "")
                add(url, language, label)
            for name, item in value.items():
                walk(item, str(name).lower())
        elif isinstance(value, list):
            for item in value:
                walk(item, key)
        elif isinstance(value, str) and key in (_SUBTITLE_KEYS | {"tracks"}):
            pairs = _PLAYERJS.findall(value)
            if pairs:
                for label, url in pairs:
                    add(url, "", label)
            elif urlsplit(value.lower()).path.endswith(SUBTITLE_FILES):
                add(value)

    walk(config)
    return list(found.values())


T = TypeVar("T")
R = TypeVar("R")


def run_batch(
    func: Callable[[T], R], items: Iterable[T], workers: int, name: str = "batch"
) -> list[R]:
    """Run ``func`` over ``items`` on up to ``workers`` threads; results keep item order.

    Unlike ThreadPoolExecutor, the threads are daemons: Python joins executor
    threads at exit, so a download stuck in a network call would keep the
    process alive after the user quits. The first exception is re-raised.
    """
    items = list(items)
    results: list = [None] * len(items)
    errors: list[BaseException] = []
    pending: queue.SimpleQueue[int] = queue.SimpleQueue()
    for index in range(len(items)):
        pending.put(index)

    def worker() -> None:
        while not errors:
            try:
                index = pending.get_nowait()
            except queue.Empty:
                return
            try:
                results[index] = func(items[index])
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                errors.append(exc)

    threads = [
        threading.Thread(target=worker, name=f"{name}-{number}", daemon=True)
        for number in range(max(1, min(workers, len(items))))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    return results


class SeriesConnector(ABC):
    """Contract between the GUI/downloader and a concrete source.

    Implement this in ``series_dl/connectors/ytdlp_connector.py``. The app and
    :class:`~series_dl.downloader.DownloadManager` only ever touch these methods.
    """

    name: str = "base"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings

    def is_available(self) -> bool:
        """Return False if required tooling/credentials are missing."""
        return True

    @abstractmethod
    def search(self, query: str, limit: int = 20) -> list[Series]:
        """Search for series and return lightweight results."""

    @abstractmethod
    def episodes(self, series: Series) -> list[Episode]:
        """Return every downloadable episode for ``series``."""

    def details(self, series: Series) -> Series:
        """Return ``series`` with a fuller description/poster filled in.

        The GUI calls this off the UI thread when a series is opened and shows
        whatever comes back on the series card. Search results are often
        light; override this to fetch the series page. The default returns
        ``series`` unchanged.
        """
        return series

    def new_episodes(self, limit: int = 24) -> list[NewEpisode]:
        """Return the source's most recently added episodes, newest first.

        The GUI shows them on Keşfet; clicking one opens its series with just
        that episode selected, so ``episode.id`` should match the id
        :meth:`episodes` returns for it. The default returns nothing, which
        hides the section.
        """
        return []

    def browse(
        self,
        page: int = 1,
        page_size: int = 100,
        *,
        kind: str = "",
        genre: str = "",
        country: str = "",
        year: int | None = None,
    ) -> CatalogPage:
        """One page of the source's full series catalog.

        The GUI shows it on Tüm diziler, filtered by ``kind``, ``genre``,
        ``country`` (values from :meth:`catalog_filters`; "" means any) and release
        ``year`` (None means any). Report :attr:`CatalogPage.total` and
        :attr:`CatalogPage.has_more` so the grid can load the next page as
        people scroll. The default doesn't support it; check
        :meth:`can_browse` first.
        """
        return CatalogPage(series=[], page=page)

    def catalog_filters(self) -> CatalogFilters:
        """The kinds, genres, countries and years :meth:`browse` can filter by.

        Called off the UI thread when Tüm diziler first opens. An empty list
        hides that filter; the default hides them all.
        """
        return CatalogFilters()

    def can_browse(self) -> bool:
        """Whether :meth:`browse` is implemented."""
        return type(self).browse is not SeriesConnector.browse

    def stream(self, episode: Episode) -> Stream:
        """Return a URL a video player can play ``episode`` from, plus headers.

        Called off the UI thread when someone presses İzle on an episode that
        isn't downloaded. The GUI hands the result to mpv or VLC, which send
        ``headers`` (a Referer, and the User-Agent used to resolve the URL)
        with every request. The default can't
        stream, and the GUI then offers İzle only for downloaded episodes.
        """
        raise NotImplementedError("Bu kaynak doğrudan izlemeyi desteklemiyor")

    def can_stream(self) -> bool:
        """Whether :meth:`stream` is implemented."""
        return type(self).stream is not SeriesConnector.stream

    def fetch_image(self, url: str) -> bytes:
        """Download a poster image for the GUI.

        Override when the source needs a referer, cookies or other headers.
        """
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"Unsupported image URL: {url}")
        request = urllib.request.Request(url, headers={"User-Agent": IMAGE_USER_AGENT})
        with urllib.request.urlopen(request, timeout=IMAGE_TIMEOUT) as response:
            data = response.read(IMAGE_MAX_BYTES + 1)
        if len(data) > IMAGE_MAX_BYTES:
            raise ValueError("Image is too large")
        return data

    @abstractmethod
    def download(
        self,
        items: Sequence[DownloadItem],
        on_progress: ProgressCallback,
        cancel: threading.Event,
    ) -> list[DownloadResult]:
        """Download a batch of items.

        ``items`` already contain the final destination path chosen by the
        downloader. Report progress per episode id via ``on_progress`` and stop
        early when ``cancel`` is set. Return one result per attempted item.
        """

    def close(self) -> None:
        """Release any resources held by the connector."""
