from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
import time

import pytest

from conftest import FakeConnector
from series_dl.connectors.base import run_batch
from series_dl.models import Series


def test_run_batch_keeps_order_and_worker_limit() -> None:
    lock = threading.Lock()
    active = peak = 0

    def work(value: int) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return value * 10

    assert run_batch(work, range(8), workers=3) == [v * 10 for v in range(8)]
    assert peak <= 3


def test_run_batch_reraises_first_error() -> None:
    def work(value: int) -> int:
        if value == 2:
            raise ValueError("boom")
        return value

    with pytest.raises(ValueError, match="boom"):
        run_batch(work, range(5), workers=2)


def test_run_batch_empty() -> None:
    assert run_batch(lambda value: value, [], workers=4) == []


def test_stuck_batch_does_not_keep_process_alive() -> None:
    # A download stuck in a network call must not hold the process open
    # after quitting (ThreadPoolExecutor threads would, until they finish).
    script = textwrap.dedent(
        """
        import threading, time
        from series_dl.connectors.base import run_batch
        threading.Thread(
            target=run_batch, args=(lambda _: time.sleep(60), range(4), 2), daemon=True
        ).start()
        time.sleep(0.2)
        """
    )
    started = time.monotonic()
    subprocess.run([sys.executable, "-c", script], check=True, timeout=30)
    assert time.monotonic() - started < 10


def test_details_defaults_to_the_search_result() -> None:
    series = Series(id="s1", title="Test Show", description="Dram")
    assert FakeConnector().details(series) is series


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://host/x.png", "poster.png"])
def test_fetch_image_only_follows_http_urls(url: str) -> None:
    with pytest.raises(ValueError):
        FakeConnector().fetch_image(url)


def test_new_episodes_default_to_none() -> None:
    assert FakeConnector().new_episodes() == []


def test_streaming_is_off_unless_implemented() -> None:
    from series_dl.models import Episode, Stream

    episode = Episode(id="e1", series_title="S", season=1, episode=1)
    with pytest.raises(NotImplementedError):
        FakeConnector().stream(episode)
    assert FakeConnector().can_stream() is False

    class Streaming(FakeConnector):
        def stream(self, episode):
            return Stream("https://x/master.m3u8")

    assert Streaming().can_stream() is True


def test_find_subtitles_understands_common_player_configs() -> None:
    from series_dl.connectors.base import find_subtitles

    config = {
        "sources": [{"master": "https://cdn/m.m3u8", "file": "https://cdn/m.m3u8"}],
        "tracks": [  # JW Player
            {"file": "/subs/tr.vtt", "label": "Türkçe", "kind": "captions", "default": True},
            {"file": "/thumbs/sprite.vtt", "kind": "thumbnails"},
            {"file": "/chapters.vtt", "kind": "chapters"},
        ],
        "textTracks": [{"src": "en.srt", "srclang": "en", "label": "English"}],  # <track>
        "playerjs": {"subtitle": "[Türkçe]https://c/tr.ass,[English]https://c/en.ass"},
        "extra": {"captions": "https://c/only.vtt"},
        "poster": "https://cdn/poster.jpg",
    }
    found = find_subtitles(config, "https://embed.example/p/1")
    assert [(s.url, s.language, s.label) for s in found] == [
        ("https://embed.example/subs/tr.vtt", "", "Türkçe"),
        ("https://embed.example/p/en.srt", "en", "English"),
        ("https://c/tr.ass", "", "Türkçe"),
        ("https://c/en.ass", "", "English"),
        ("https://c/only.vtt", "", ""),
    ]


def test_find_subtitles_reads_explicit_subtitle_lists() -> None:
    from series_dl.connectors.base import find_subtitles

    # Newer players serve subtitles from a script endpoint, so their URLs have
    # no .vtt/.srt suffix; the "subtitles" key still says what they are.
    config = {
        "sources": [{"master": "https://cdn/m.m3u8"}],
        "subtitles": [
            {"label": "Türkçe", "lang": "tr", "forced": False, "url": "/nsub.php?v=tr"},
            {"label": "İngilizce Forced", "lang": "en", "forced": True, "url": "/nsub.php?v=en"},
        ],
    }
    found = find_subtitles(config, "https://embed.example/p/1")
    assert [(s.url, s.language, s.label) for s in found] == [
        ("https://embed.example/nsub.php?v=tr", "tr", "Türkçe"),
        ("https://embed.example/nsub.php?v=en", "en", "İngilizce Forced"),
    ]


def test_find_subtitles_finds_nothing_in_a_plain_config() -> None:
    from series_dl.connectors.base import find_subtitles

    assert find_subtitles({"sources": [{"master": "https://cdn/m.m3u8"}], "autoplay": True}) == []
    assert find_subtitles(None) == []
