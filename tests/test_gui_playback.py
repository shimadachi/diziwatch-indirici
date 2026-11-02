"""İzle: the in-app player, for downloaded files and streams."""

from __future__ import annotations

import functools
import shutil
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtMultimedia import QMediaPlayer

from conftest import FakeConnector
from series_dl.gui import window as window_module
from series_dl.gui.playerview import STATE_ENDED, STATE_ERROR, STATE_PLAYING, format_time
from series_dl.gui.widgets import EpisodeDelegate, JobDelegate
from series_dl.gui.window import PAGE_DOWNLOADS, PAGE_PLAYER, PAGE_SHOW, MainWindow
from series_dl.models import JobStatus, Settings, Stream
from series_dl.naming import dest_path

DATA = Path(__file__).parent / "data"
REFERER = "https://site.example/"


class StreamingConnector(FakeConnector):
    def __init__(self, settings=None, url: str = "", live: bool = False) -> None:
        super().__init__(settings)
        self.url = url
        self.live = live
        self.streamed: list[str] = []
        self.fail = False

    def stream(self, episode):
        self.streamed.append(episode.id)
        if self.fail:
            raise RuntimeError("no source")
        return Stream(self.url, {"Referer": REFERER}, live=self.live)


class Guarded(SimpleHTTPRequestHandler):
    seen: list[str | None] = []

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        Guarded.seen.append(self.headers.get("Referer"))
        if self.headers.get("Referer") != REFERER:
            self.send_error(403)
            return
        super().do_GET()


@pytest.fixture
def hls_url():
    Guarded.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Guarded, directory=DATA))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/hls/master.m3u8"
    server.shutdown()
    server.server_close()


@pytest.fixture
def opened(monkeypatch) -> list[Path]:
    paths: list[Path] = []
    monkeypatch.setattr(window_module, "open_with_system", lambda path: paths.append(path) or True)
    return paths


def make_window(qtbot, settings: Settings, config_file: Path, connector=None) -> MainWindow:
    window = MainWindow(
        settings=settings, connector=connector or FakeConnector(settings), config_file=config_file
    )
    qtbot.addWidget(window)
    window.show()
    return window


def open_show(qtbot, window: MainWindow) -> None:
    window.search_input.setText("test")
    qtbot.keyClick(window.search_input, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: window.episode_model.rowCount() == 2)


def put_file(settings: Settings, episode, source: Path = DATA / "tiny.mkv") -> Path:
    path = dest_path(settings.download_dir, episode)
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(source, path)
    return path


def click_play(qtbot, window: MainWindow, row: int) -> None:
    rect = window.episodes.visualRect(window.episode_model.index(row))
    point = EpisodeDelegate.play_rect(rect).center().toPoint()
    qtbot.mouseClick(window.episodes.viewport(), Qt.MouseButton.LeftButton, pos=point)


def wait_frames(qtbot, window: MainWindow) -> None:
    view = window.player_view
    qtbot.waitUntil(lambda: view.surface.frames > 2 and view.state == STATE_PLAYING, timeout=8000)


# ------------------------------------------------------------------- files
def test_downloaded_episode_plays_inside_the_app(qtbot, settings, config_file) -> None:
    episodes = FakeConnector().episode_list
    put_file(settings, episodes[0])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    assert window.episode_model.downloaded == {"e1"}

    click_play(qtbot, window, 0)
    view = window.player_view
    assert window.pages.currentIndex() == PAGE_PLAYER
    assert window.sidebar.isHidden()
    assert view.title.text() == "Test Show"
    assert view.subtitle.text() == "1. sezon, 1. bölüm: Pilot"
    assert window.episode_model.selected == {"e1", "e2"}  # the click didn't toggle
    wait_frames(qtbot, window)
    assert view.player.duration() == pytest.approx(2000, abs=150)

    qtbot.keyClick(view, Qt.Key.Key_Escape)
    assert window.pages.currentIndex() == PAGE_SHOW
    assert not window.sidebar.isHidden()
    assert view.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState


def test_episode_without_file_or_streaming_explains(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(1))
    assert window.pages.currentIndex() == PAGE_SHOW
    assert window.last_notification == (
        "Bu bölüm henüz indirilmedi ve bu kaynak doğrudan izlemeyi desteklemiyor",
        "warning",
    )


def test_keyboard_controls(qtbot, settings, config_file) -> None:
    put_file(settings, FakeConnector().episode_list[0])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    wait_frames(qtbot, window)

    qtbot.keyClick(view, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: view.player.playbackState() == QMediaPlayer.PlaybackState.PausedState)
    assert view.chrome_visible
    qtbot.keyClick(view, Qt.Key.Key_K)
    qtbot.waitUntil(lambda: view.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState)

    qtbot.keyClick(view, Qt.Key.Key_M)
    assert view.audio.isMuted()
    qtbot.keyClick(view, Qt.Key.Key_Up)
    assert not view.audio.isMuted()  # turning it up unmutes
    qtbot.keyClick(view, Qt.Key.Key_Down)
    assert view.audio.volume() == pytest.approx(0.8, abs=0.01)

    qtbot.keyClick(view, Qt.Key.Key_F)
    assert view.fullscreen
    qtbot.keyClick(view, Qt.Key.Key_Escape)  # leaves full screen first
    assert not view.fullscreen
    assert window.pages.currentIndex() == PAGE_PLAYER


def test_clicking_the_bar_jumps_there_and_arrows_skip(qtbot, settings, config_file) -> None:
    put_file(settings, FakeConnector().episode_list[0])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    wait_frames(qtbot, window)
    qtbot.waitUntil(view.player.isSeekable)
    view.player.pause()
    assert view.seek.isEnabled()

    bar = view.seek
    x = bar.width() * 3 // 4
    assert abs(bar.value_at(x) - 1500) < 150  # 75% of a 2-second episode
    qtbot.mouseClick(bar, Qt.MouseButton.LeftButton, pos=QPoint(x, bar.height() // 2))
    qtbot.waitUntil(lambda: abs(view.player.position() - 1500) < 200)

    qtbot.keyClick(view, Qt.Key.Key_Left)  # 10 s back clamps at the start
    qtbot.waitUntil(lambda: view.player.position() < 200)


def test_controls_hide_while_playing_and_come_back(qtbot, settings, config_file) -> None:
    put_file(settings, FakeConnector().episode_list[0])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.player_view._hide_timer.setInterval(50)
    window.play_episode(window.episode_model.episode_at(0))
    wait_frames(qtbot, window)
    qtbot.waitUntil(lambda: not window.player_view.chrome_visible)
    qtbot.mouseMove(window.player_view.surface)
    window.player_view._wake()
    assert window.player_view.chrome_visible


def test_next_episode_and_the_end(qtbot, settings, config_file) -> None:
    episodes = FakeConnector().episode_list
    put_file(settings, episodes[0])
    put_file(settings, episodes[1])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    assert view.next_button.isVisibleTo(view)
    wait_frames(qtbot, window)

    view.player.setPosition(1900)
    qtbot.waitUntil(lambda: view.state == STATE_ENDED, timeout=8000)
    assert view.message.text() == "Bölüm bitti"
    assert view.primary.text() == "Sonraki bölümü oynat"
    # The last picture stays, dimmed, rather than cutting to black.
    assert view.surface.output.videoFrame().isValid()
    assert view.surface.dimmed

    qtbot.mouseClick(view.primary, Qt.MouseButton.LeftButton)
    assert view.subtitle.text() == "1. sezon, 2. bölüm: Second"
    assert not view.next_button.isVisibleTo(view)  # it's the last one
    wait_frames(qtbot, window)


def test_a_file_qt_cannot_play_offers_the_desktop_player(
    qtbot, settings, config_file, opened
) -> None:
    episode = FakeConnector().episode_list[0]
    path = put_file(settings, episode, DATA / "broken.mkv")
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    qtbot.waitUntil(lambda: view.state == STATE_ERROR, timeout=8000)
    assert view.message.text() == "Bu bölüm oynatılamadı"
    assert view.secondary.text() == "Harici oynatıcıda aç"
    qtbot.mouseClick(view.secondary, Qt.MouseButton.LeftButton)
    assert opened == [path]


def test_finished_downloads_open_in_the_player(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window._download_selected()
    qtbot.waitUntil(lambda: all(job.status is JobStatus.DONE for job in window.manager.jobs))
    for job in window.manager.jobs:
        shutil.copy(DATA / "tiny.mkv", job.dest)  # the fake connector wrote 4 bytes

    window.show_page(PAGE_DOWNLOADS)
    index = window.job_model.index(1)
    point = JobDelegate.play_rect(window.downloads.visualRect(index)).center().toPoint()
    qtbot.mouseClick(window.downloads.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert window.pages.currentIndex() == PAGE_PLAYER
    assert window.player_view.subtitle.text() == "1. sezon, 2. bölüm: Second"
    wait_frames(qtbot, window)

    window.player_view.close_player()
    assert window.pages.currentIndex() == PAGE_DOWNLOADS


def test_leaving_the_player_any_way_stops_it(qtbot, settings, config_file) -> None:
    put_file(settings, FakeConnector().episode_list[0])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    wait_frames(qtbot, window)
    window.show_page(PAGE_DOWNLOADS)  # e.g. Ctrl+2
    assert window.player_view.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
    assert not window.sidebar.isHidden()


# ----------------------------------------------------------------- streams
def test_streams_play_through_the_header_proxy(qtbot, settings, config_file, hls_url) -> None:
    connector = StreamingConnector(settings, hls_url)
    window = make_window(qtbot, settings, config_file, connector)
    open_show(qtbot, window)
    assert window.episode_model.playable(1)

    click_play(qtbot, window, 1)
    assert window.pages.currentIndex() == PAGE_PLAYER
    wait_frames(qtbot, window)
    assert connector.streamed == ["e2"]
    # master, media playlist and segments all went out with the Referer.
    assert len(Guarded.seen) >= 3
    assert set(Guarded.seen) == {REFERER}
    assert window.player_view.player.source().host() == "127.0.0.1"


def test_streams_play_their_best_variant(qtbot, settings, config_file, hls_url) -> None:
    """Qt would play a master playlist's first (smallest) variant on its own."""
    connector = StreamingConnector(settings, hls_url.replace("hls/master", "abr/master"))
    window = make_window(qtbot, settings, config_file, connector)
    open_show(qtbot, window)
    sizes: set[tuple[int, int]] = set()
    window.player_view.surface.sink.videoFrameChanged.connect(
        lambda frame: frame.isValid() and sizes.add((frame.width(), frame.height()))
    )
    window.play_episode(window.episode_model.episode_at(0))
    wait_frames(qtbot, window)
    assert sizes == {(480, 270)}


def test_episodes_saved_as_mp4_count_as_downloaded(qtbot, settings, config_file) -> None:
    episode = FakeConnector().episode_list[1]
    planned = dest_path(settings.download_dir, episode)
    planned.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(DATA / "tiny.mkv", planned.with_suffix(".mp4"))
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    assert window.episode_model.downloaded == {"e2"}
    window.play_episode(window.episode_model.episode_at(1))
    assert window.player_view.player.source().toLocalFile().endswith(".mp4")


class NoEndMarker(SimpleHTTPRequestHandler):
    """A CDN that leaves #EXT-X-ENDLIST off on-demand playlists."""

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        name = self.path.split("?")[0].lstrip("/")
        body = (DATA / "hls" / name).read_bytes()
        if name.endswith(".m3u8"):
            for tag in (b"#EXT-X-ENDLIST\n", b"#EXT-X-PLAYLIST-TYPE:VOD\n"):
                body = body.replace(tag, b"")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def no_end_marker():
    server = ThreadingHTTPServer(("127.0.0.1", 0), NoEndMarker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/master.m3u8"
    server.shutdown()
    server.server_close()


def test_episodes_without_an_end_marker_can_be_seeked(
    qtbot, settings, config_file, no_end_marker
) -> None:
    window = make_window(qtbot, settings, config_file, StreamingConnector(settings, no_end_marker))
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    wait_frames(qtbot, window)
    qtbot.waitUntil(view.player.isSeekable)
    assert view.player.duration() == pytest.approx(2000, abs=150)
    assert view.seek.isEnabled()


def test_a_live_stream_disables_seeking(qtbot, settings, config_file, no_end_marker) -> None:
    connector = StreamingConnector(settings, no_end_marker, live=True)
    window = make_window(qtbot, settings, config_file, connector)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    wait_frames(qtbot, window)
    assert not view.player.isSeekable()
    assert not view.seek.isEnabled()
    assert not view.forward_button.isEnabled()
    assert view.seek.toolTip() == "Bu yayında ileri geri sarılamıyor"


def test_stream_failure_shows_in_the_player_and_retries(qtbot, settings, config_file) -> None:
    connector = StreamingConnector(settings, "https://unused/")
    connector.fail = True
    window = make_window(qtbot, settings, config_file, connector)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    qtbot.waitUntil(lambda: view.state == STATE_ERROR)
    assert (view.message.text(), view.detail.text()) == ("Bölüm açılamadı", "no source")
    assert view.primary.text() == "Tekrar dene"
    assert view.secondary.isHidden()  # nothing an outside player could do

    qtbot.mouseClick(view.primary, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: connector.streamed == ["e1", "e1"])


def test_a_stream_resolving_after_close_does_not_start(qtbot, settings, config_file) -> None:
    gate = threading.Event()

    class Slow(StreamingConnector):
        def stream(self, episode):
            gate.wait(5)
            return super().stream(episode)

    connector = Slow(settings, "https://unused/master.m3u8")
    window = make_window(qtbot, settings, config_file, connector)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    window.player_view.close_player()
    gate.set()
    qtbot.waitUntil(lambda: connector.streamed == ["e1"])
    qtbot.wait(50)
    assert window.pages.currentIndex() == PAGE_SHOW
    assert window.player_view.player.source().isEmpty()


def test_segments_disguised_as_images_still_play(qtbot, settings, config_file) -> None:
    """Some CDNs name segments .jpg and put a PNG header in front; FFmpeg refuses both."""
    from test_streamproxy import DisguisingCDN

    server = ThreadingHTTPServer(("127.0.0.1", 0), DisguisingCDN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/nl.php?v=1"
        window = make_window(qtbot, settings, config_file, StreamingConnector(settings, url))
        open_show(qtbot, window)
        window.play_episode(window.episode_model.episode_at(0))
        wait_frames(qtbot, window)
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------- subtitles
SUBTITLE_LINES = {"Merhaba dünya", "İkinci satır"}


def wait_caption(qtbot, window: MainWindow) -> str:
    seen: list[str] = []
    overlay = window.player_view.captions
    qtbot.waitUntil(lambda: bool(overlay.text) and not seen.append(overlay.text), timeout=8000)
    return seen[-1]


def test_subtitles_saved_next_to_a_download_show(qtbot, settings, config_file) -> None:
    path = put_file(settings, FakeConnector().episode_list[0])
    path.with_suffix(".tr.vtt").write_text(
        (DATA / "hls" / "tr.vtt").read_text(encoding="utf-8"), encoding="utf-8"
    )
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    assert view.subtitle_button.isVisibleTo(view)
    assert view.subtitle_choice == ("own", 0)  # Turkish is the default preference
    assert wait_caption(qtbot, window) in SUBTITLE_LINES


def test_subtitles_inside_the_file_show_without_formatting_codes(
    qtbot, settings, config_file
) -> None:
    put_file(settings, FakeConnector().episode_list[0], DATA / "subbed.mkv")
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    qtbot.waitUntil(lambda: view.subtitle_choice == ("qt", 0), timeout=8000)
    assert [(label, lang) for _, label, lang in view.subtitle_tracks()] == [("Türkçe", "tr")]
    text = wait_caption(qtbot, window)
    assert text in {"Merhaba dünya", "İkinci satır"}  # the file has <i>dünya</i>


def test_subtitle_choice_is_remembered(qtbot, tmp_path, config_file) -> None:
    from series_dl.config import load_settings

    settings = Settings(download_dir=tmp_path / "dl", subtitle_language="")
    path = put_file(settings, FakeConnector().episode_list[0])
    path.with_suffix(".tr.vtt").write_text(
        (DATA / "hls" / "tr.vtt").read_text(encoding="utf-8"), encoding="utf-8"
    )
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    assert view.subtitle_choice is None  # off by preference

    qtbot.keyClick(view, Qt.Key.Key_C)
    assert view.subtitle_choice == ("own", 0)
    assert load_settings(config_file).subtitle_language == "tr"

    view.choose_subtitles(None)  # "Kapalı" in the menu
    assert view.captions.text == ""
    assert load_settings(config_file).subtitle_language == ""


def test_stream_subtitles_from_the_master_playlist(qtbot, settings, config_file, hls_url) -> None:
    url = hls_url.replace("master.m3u8", "master-subs.m3u8")
    window = make_window(qtbot, settings, config_file, StreamingConnector(settings, url))
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    qtbot.waitUntil(lambda: view.subtitle_choice == ("own", 0), timeout=8000)
    assert view.subtitle_tracks()[0][1:] == ("Türkçe", "tr")
    assert wait_caption(qtbot, window) in SUBTITLE_LINES


def test_streams_say_when_they_have_no_subtitles(
    qtbot, settings, config_file, hls_url, capfd
) -> None:
    window = make_window(qtbot, settings, config_file, StreamingConnector(settings, hls_url))
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    wait_frames(qtbot, window)
    printed = ""
    for _ in range(200):  # the report comes from a background thread
        printed += capfd.readouterr().err
        if "[altyazı]" in printed:
            break
        qtbot.wait(20)
    assert "[altyazı] bu yayında altyazı bulunamadı" in printed
    assert not window.player_view.subtitle_button.isVisibleTo(window.player_view)


def test_the_subtitle_button_shows_while_a_track_still_loads(
    qtbot, settings, config_file
) -> None:
    from test_streamproxy import SlowSubtitles

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowSubtitles)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/master.m3u8"
        window = make_window(qtbot, settings, config_file, StreamingConnector(settings, url))
        open_show(qtbot, window)
        window.play_episode(window.episode_model.episode_at(0))
        view = window.player_view
        qtbot.waitUntil(lambda: view.subtitle_button.isVisibleTo(view), timeout=5000)
        assert view.subtitle_choice == ("own", 0)
        track = view._own_tracks[0]
        assert len(track.cues) < SlowSubtitles.pieces  # still arriving
        qtbot.waitUntil(lambda: len(track.cues) == SlowSubtitles.pieces, timeout=8000)
    finally:
        server.shutdown()
        server.server_close()


def test_labelled_subtitle_files_from_the_connector_are_picked(
    qtbot, settings, config_file, hls_url
) -> None:
    from series_dl.models import Subtitle

    class WithFile(StreamingConnector):
        def stream(self, episode):
            stream = super().stream(episode)
            base = self.url.rsplit("/", 1)[0]
            stream.subtitles = [Subtitle(f"{base}/tr.vtt", label="Türkçe")]  # no language code
            return stream

    window = make_window(qtbot, settings, config_file, WithFile(settings, hls_url))
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    qtbot.waitUntil(lambda: view.subtitle_choice == ("own", 0), timeout=8000)
    assert wait_caption(qtbot, window) in SUBTITLE_LINES


# ------------------------------------------------------------------- audio
def test_audio_tracks_can_be_switched_and_the_choice_is_kept(qtbot, settings, config_file):
    from series_dl.config import load_settings

    put_file(settings, FakeConnector().episode_list[0], DATA / "dual.mkv")
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    qtbot.waitUntil(lambda: len(view.audio_tracks()) == 2, timeout=8000)
    assert view.audio_button.isVisibleTo(view)
    assert [(label, lang) for _, label, lang in view.audio_tracks()] == [
        ("Japonca", "ja"),
        ("İngilizce", "en"),
    ]
    assert view.player.activeAudioTrack() == 0

    qtbot.keyClick(view, Qt.Key.Key_A)
    assert view.active_audio() == 1  # applied once the first frame is out
    qtbot.waitUntil(lambda: view.player.activeAudioTrack() == 1, timeout=8000)
    assert load_settings(config_file).audio_language == "en"

    # The next episode starts in the language picked last, picture and all.
    window.play_episode(window.episode_model.episode_at(0))
    qtbot.waitUntil(lambda: view.player.activeAudioTrack() == 1, timeout=8000)
    qtbot.waitUntil(lambda: view.surface.frames > 2, timeout=8000)


def test_single_audio_track_shows_no_audio_button(qtbot, settings, config_file) -> None:
    put_file(settings, FakeConnector().episode_list[0])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    wait_frames(qtbot, window)
    assert not window.player_view.audio_button.isVisibleTo(window.player_view)


def test_streams_with_two_audio_tracks_offer_both(qtbot, settings, config_file, hls_url) -> None:
    url = hls_url.replace("hls/master.m3u8", "dual-hls/media.m3u8")
    window = make_window(qtbot, settings, config_file, StreamingConnector(settings, url))
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    view = window.player_view
    qtbot.waitUntil(lambda: len(view.audio_tracks()) == 2, timeout=8000)
    view.choose_audio(1)
    qtbot.waitUntil(lambda: view.player.activeAudioTrack() == 1, timeout=8000)
    # Switching as playback starts used to cost the picture for good.
    qtbot.waitUntil(lambda: view.surface.frames > 2, timeout=8000)


def test_no_sound_output_is_said_out_loud(qtbot, settings, config_file, capfd) -> None:
    """This test machine has no sound device, which is the case to report."""
    from PySide6.QtMultimedia import QMediaDevices

    if not QMediaDevices.defaultAudioOutput().isNull():
        pytest.skip("this machine has a sound output")
    put_file(settings, FakeConnector().episode_list[0])
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.play_episode(window.episode_model.episode_at(0))
    assert window.last_notification == (
        "Ses çıkışı bulunamadı: görüntü oynar ama ses gelmez",
        "warning",
    )
    assert "[ses] ses çıkışı bulunamadı" in capfd.readouterr().err
    wait_frames(qtbot, window)  # the picture plays regardless


def test_a_source_with_nothing_to_play_is_an_error_not_a_clock(qtbot) -> None:
    from PySide6.QtMultimedia import QMediaPlayer as Player

    from series_dl.gui.playerview import STATE_LOADING, PlayerView

    view = PlayerView()
    qtbot.addWidget(view)
    view.state = STATE_LOADING
    view._status_changed(Player.MediaStatus.LoadedMedia)  # no video, no audio
    assert view.state == STATE_ERROR
    assert view.detail.text() == "Kaynakta oynatılacak görüntü ya da ses bulunamadı"


def test_video_that_never_shows_a_frame_times_out(qtbot) -> None:
    from series_dl.gui.playerview import PlayerView

    view = PlayerView()
    qtbot.addWidget(view)
    view.state = STATE_PLAYING
    view.player.hasVideo = lambda: True  # tracks found, frames never arrive
    view._check_frames()
    assert view.state == STATE_ERROR
    assert view.message.text() == "Görüntü gelmiyor"


def test_audio_output_is_made_by_qt_not_python(qtbot) -> None:
    # Qt's audio thread disconnects from the output when playback stops. A
    # Python-made output needs the GIL for that, which stop() itself holds
    # while it waits on that thread: the app (and CI) froze in stop().
    from shiboken6 import Shiboken

    from series_dl.gui.playerview import PlayerView

    view = PlayerView()
    qtbot.addWidget(view)
    view._ensure_audio()
    assert view.player.audioOutput() is view.audio
    assert not Shiboken.createdByPython(view.audio)


def test_video_surface_hands_frames_to_the_gpu_view(qtbot) -> None:
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtMultimedia import QVideoFrame

    from series_dl.gui.playerview import VideoSurface

    surface = VideoSurface()
    qtbot.addWidget(surface)
    assert surface.view.rootObject() is not None, surface.view.errors()
    image = QImage(64, 36, QImage.Format.Format_RGB32)
    image.fill(QColor("#ff0000"))

    surface.sink.setVideoFrame(QVideoFrame(image))
    assert surface.frames == 1
    assert surface.output.videoFrame().toImage().pixelColor(10, 10) == QColor("#ff0000")
    # Playback stopping sends an empty frame; the last picture stays.
    surface.sink.setVideoFrame(QVideoFrame())
    assert surface.output.videoFrame().isValid()
    # Qt's subtitle text is drawn by the player's own captions, not twice.
    surface.sink.setSubtitleText("Merhaba")
    assert surface.output.subtitleText() == ""

    surface.set_dimmed(True)
    assert surface.view.rootObject().property("dimmed") is True
    surface.clear()
    assert surface.frames == 0
    assert not surface.output.videoFrame().isValid()


def test_format_time() -> None:
    assert format_time(0) == "0:00"
    assert format_time(83_000) == "1:23"
    assert format_time(3_723_000) == "1:02:03"
