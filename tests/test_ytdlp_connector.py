from __future__ import annotations

import threading
from pathlib import Path

import pytest
import yt_dlp

from series_dl.connectors.ytdlp_connector import YtDlpConnector
from series_dl.models import DownloadItem, Episode, Series, Settings

PLAYLIST = {
    "_type": "playlist",
    "title": "Test Show",
    "webpage_url": "https://example.com/show",
    "entries": [
        {"id": "a", "url": "https://example.com/a", "title": "Pilot"},
        {
            "id": "b",
            "url": "https://example.com/b",
            "title": "Second",
            "season_number": 2,
            "episode_number": 5,
        },
        None,
        {"id": "a", "url": "https://example.com/a", "title": "Pilot (dupe)"},
    ],
}


class FakeYDL:
    """Minimal stand-in for yt_dlp.YoutubeDL driven by class-level knobs."""

    responses: dict[str, dict] = {}
    calls: list[tuple[str, dict]] = []
    fail_urls: set[str] = set()

    def __init__(self, options: dict) -> None:
        self.options = options

    def __enter__(self) -> "FakeYDL":
        return self

    def __exit__(self, *exc) -> None:
        return None

    def extract_info(self, url: str, download: bool = False) -> dict:
        FakeYDL.calls.append((url, self.options))
        if url in FakeYDL.fail_urls:
            raise yt_dlp.utils.DownloadError("nope")
        if not download:
            return FakeYDL.responses[url]
        for hook in self.options["progress_hooks"]:
            hook({"status": "downloading", "downloaded_bytes": 50,
                  "total_bytes": 100, "speed": 2 * 1024 * 1024, "eta": 3})
        path = Path(self.options["outtmpl"].replace("%(ext)s", "mp4"))
        path.write_bytes(b"video")
        return {"requested_downloads": [{"filepath": str(path)}]}


@pytest.fixture
def fake_ydl(monkeypatch: pytest.MonkeyPatch) -> type[FakeYDL]:
    FakeYDL.responses = {}
    FakeYDL.calls = []
    FakeYDL.fail_urls = set()
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    return FakeYDL


def test_search_text_uses_prefix(fake_ydl, settings: Settings) -> None:
    fake_ydl.responses["ytsearch5:show"] = {
        "entries": [{"url": "https://example.com/x", "title": "X", "upload_date": "20210101"}]
    }
    results = YtDlpConnector(settings).search("show", limit=5)
    assert results == [Series(id="https://example.com/x", title="X", year=2021)]


def test_search_url_returns_single_series(fake_ydl, settings: Settings) -> None:
    fake_ydl.responses["https://example.com/show"] = PLAYLIST
    results = YtDlpConnector(settings).search("https://example.com/show")
    assert [(s.id, s.title) for s in results] == [("https://example.com/show", "Test Show")]


def test_episodes_numbers_and_dedupe(fake_ydl, settings: Settings) -> None:
    fake_ydl.responses["https://example.com/show"] = PLAYLIST
    series = Series(id="https://example.com/show", title="Test Show")
    episodes = YtDlpConnector(settings).episodes(series)
    assert [(e.id, e.season, e.episode, e.title) for e in episodes] == [
        ("a", 1, 1, "Pilot"),
        ("b", 2, 5, "Second"),
    ]
    assert all(e.series_title == "Test Show" for e in episodes)


def test_episodes_single_video(fake_ydl, settings: Settings) -> None:
    fake_ydl.responses["https://example.com/v"] = {
        "id": "v", "webpage_url": "https://example.com/v", "title": "Only"
    }
    episodes = YtDlpConnector(settings).episodes(Series(id="https://example.com/v", title="Show"))
    assert [(e.id, e.season, e.episode) for e in episodes] == [("v", 1, 1)]


def _item(tmp_path: Path, eid: str) -> DownloadItem:
    episode = Episode(id=eid, series_title="Test Show", season=1, episode=1,
                      url=f"https://example.com/{eid}")
    return DownloadItem(episode=episode, dest=tmp_path / "out" / f"Test Show - {eid}.mkv")


def test_download_batch_success_and_failure(fake_ydl, settings: Settings, tmp_path: Path) -> None:
    fake_ydl.fail_urls.add("https://example.com/bad")
    progress: list[tuple] = []
    items = [_item(tmp_path, "good"), _item(tmp_path, "bad")]

    results = YtDlpConnector(settings).download(
        items, lambda *args: progress.append(args), threading.Event()
    )

    by_id = {r.episode_id: r for r in results}
    assert by_id["good"].ok
    assert by_id["good"].path == tmp_path / "out" / "Test Show - good.mp4"
    assert not by_id["bad"].ok and "nope" in by_id["bad"].error
    assert ("good", 0.5, "2.0MiB/s", "00:03") in progress
    assert ("good", 1.0, "", "") in progress


def test_download_keeps_only_the_preferred_subtitle(
    fake_ydl, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class WithSubtitles(FakeYDL):
        def extract_info(self, url, download=False):
            info = super().extract_info(url, download)
            stem = self.options["outtmpl"].replace(".%(ext)s", "")
            info["requested_subtitles"] = {}
            for language in ("en", "tr", "de"):
                sidecar = Path(f"{stem}.{language}.vtt")
                sidecar.write_text("WEBVTT\n", encoding="utf-8")
                info["requested_subtitles"][language] = {"filepath": str(sidecar)}
            return info

    monkeypatch.setattr(yt_dlp, "YoutubeDL", WithSubtitles)
    [result] = YtDlpConnector(settings).download(
        [_item(tmp_path, "s")], lambda *a: None, threading.Event()
    )
    assert result.ok
    assert sorted(p.name for p in result.path.parent.glob("*.vtt")) == ["Test Show - s.tr.vtt"]


def test_download_asks_for_no_subtitles_when_turned_off(
    fake_ydl, settings: Settings, tmp_path: Path
) -> None:
    settings.subtitle_language = ""
    YtDlpConnector(settings).download([_item(tmp_path, "s")], lambda *a: None, threading.Event())
    assert not fake_ydl.calls[0][1].get("writesubtitles")


def test_download_cancelled_returns_nothing(fake_ydl, settings: Settings, tmp_path: Path) -> None:
    cancel = threading.Event()
    cancel.set()
    results = YtDlpConnector(settings).download([_item(tmp_path, "x")], lambda *a: None, cancel)
    assert results == []
    assert fake_ydl.calls == []


def test_download_cancel_mid_progress(
    fake_ydl, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancel = threading.Event()

    def on_progress(*args) -> None:
        cancel.set()

    class CancelOnSecondHook(FakeYDL):
        def extract_info(self, url, download=False):
            for hook in self.options["progress_hooks"]:
                hook({"status": "downloading", "downloaded_bytes": 1, "total_bytes": 10})
                hook({"status": "downloading", "downloaded_bytes": 2, "total_bytes": 10})
            raise AssertionError("hook should have aborted")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", CancelOnSecondHook)
    results = YtDlpConnector(settings).download([_item(tmp_path, "x")], on_progress, cancel)
    assert results == []
