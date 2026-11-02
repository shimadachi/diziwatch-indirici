from __future__ import annotations

import os
import threading
from collections.abc import Sequence
from pathlib import Path

import pytest

from series_dl.connectors.base import ProgressCallback, SeriesConnector
from series_dl.models import (
    DownloadItem,
    DownloadResult,
    Episode,
    Series,
    Settings,
)

# GUI tests run headless, on CI and on desktops alike.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Qt's PipeWire audio backend crashes when the library is installed but no
# sound server runs (containers, CI). PulseAudio just reports no devices.
os.environ.setdefault("QT_AUDIO_BACKEND", "pulseaudio")
os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.*=false")


def make_series() -> list[Series]:
    return [Series(id="s1", title="Test Show", year=2020)]


def make_episodes() -> list[Episode]:
    return [
        Episode(
            id="e1",
            series_id="s1",
            series_title="Test Show",
            season=1,
            episode=1,
            title="Pilot",
        ),
        Episode(
            id="e2",
            series_id="s1",
            series_title="Test Show",
            season=1,
            episode=2,
            title="Second",
        ),
    ]


class FakeConnector(SeriesConnector):
    name = "fake"

    def __init__(self, settings: Settings | None = None) -> None:
        super().__init__(settings)
        self.series = make_series()
        self.episode_list = make_episodes()
        self.calls: list[tuple[str, object]] = []

    def search(self, query: str, limit: int = 20) -> list[Series]:
        self.calls.append(("search", query))
        return self.series

    def episodes(self, series: Series) -> list[Episode]:
        self.calls.append(("episodes", series.id))
        return self.episode_list

    def download(
        self,
        items: Sequence[DownloadItem],
        on_progress: ProgressCallback,
        cancel: threading.Event,
    ) -> list[DownloadResult]:
        self.calls.append(("download", len(items)))
        results: list[DownloadResult] = []
        for item in items:
            if cancel.is_set():
                break
            on_progress(item.episode.id, 0.5, "1.0MiB/s", "00:02")
            item.dest.parent.mkdir(parents=True, exist_ok=True)
            item.dest.write_bytes(b"fake")
            on_progress(item.episode.id, 1.0, "", "")
            results.append(DownloadResult(item.episode.id, item.dest))
        return results


class ExplodingConnector(FakeConnector):
    def download(self, items, on_progress, cancel):
        raise RuntimeError("boom")


class BlockingConnector(FakeConnector):
    def download(self, items, on_progress, cancel):
        cancel.wait(5)
        return []


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(download_dir=tmp_path / "downloads", concurrency=2)


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    return tmp_path / "config" / "config.json"
