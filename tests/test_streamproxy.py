from __future__ import annotations

import functools
import gzip
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from series_dl.gui.streamproxy import StreamProxy, is_playlist
from series_dl.models import Stream

DATA = Path(__file__).parent / "data"
REFERER = "https://site.example/"


class Upstream(SimpleHTTPRequestHandler):
    """Serves tests/data, but only to requests carrying the right Referer."""

    seen: list[tuple[str, str | None, str | None]] = []

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        Upstream.seen.append((self.path, self.headers.get("Referer"), self.headers.get("Range")))
        if self.headers.get("Referer") != REFERER:
            self.send_error(403)
            return
        byte_range = self.headers.get("Range", "")
        if byte_range.startswith("bytes="):
            # Like a video host: answer a range with just those bytes.
            data = (DATA / self.path.lstrip("/")).read_bytes()
            start, end = (int(part) for part in byte_range[6:].split("-"))
            self.send_response(206)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            self.wfile.write(data[start : end + 1])
            return
        super().do_GET()


@pytest.fixture
def upstream():
    Upstream.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Upstream, directory=DATA))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def proxy():
    proxy = StreamProxy()
    yield proxy
    proxy.close()


def get(url: str, headers: dict[str, str] | None = None):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, dict(response.headers), response.read()


def target_of(proxied: str) -> str:
    return parse_qs(urlsplit(proxied).query)["u"][0]


def test_playlists_are_rewritten_and_headers_added(upstream, proxy) -> None:
    entry = proxy.url_for(Stream(f"{upstream}/hls/master.m3u8", {"Referer": REFERER}))
    assert entry.startswith("http://127.0.0.1:")
    assert urlsplit(entry).path.endswith("/master.m3u8")

    status, headers, body = get(entry)
    assert status == 200
    assert headers["Content-Type"] == "application/vnd.apple.mpegurl"
    variant = [line for line in body.decode().splitlines() if not line.startswith("#")][0]
    assert target_of(variant) == f"{upstream}/hls/media.m3u8"

    _, _, media = get(variant)
    segments = [line for line in media.decode().splitlines() if line and not line.startswith("#")]
    expected = [f"{upstream}/hls/seg0.ts", f"{upstream}/hls/seg1.ts"]
    assert [target_of(s) for s in segments] == expected

    _, _, data = get(segments[0])
    assert data == (DATA / "hls" / "seg0.ts").read_bytes()
    assert {referer for _, referer, _ in Upstream.seen} == {REFERER}


def test_uri_attributes_and_absolute_urls_are_rewritten(proxy) -> None:
    token = "t"
    from series_dl.gui.streamproxy import _Session

    session = _Session(Stream("https://cdn.example/a/master.m3u8"))
    text = (
        "#EXTM3U\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x1\n'
        '#EXT-X-MAP:URI="https://other.example/init.mp4"\n'
        "#EXTINF:4,\n"
        "../b/seg.ts?x=1\n"
    )
    rewritten = proxy.rewrite_playlist(token, session, "https://cdn.example/a/master.m3u8", text)
    lines = rewritten.splitlines()
    assert target_of(lines[1].split('URI="')[1].split('"')[0]) == "https://cdn.example/a/key.bin"
    assert target_of(lines[2].split('URI="')[1].split('"')[0]) == "https://other.example/init.mp4"
    assert target_of(lines[4]) == "https://cdn.example/b/seg.ts?x=1"
    assert ",IV=0x1" in lines[1]
    for url in ("https://cdn.example/a/key.bin", "https://cdn.example/b/seg.ts?x=1"):
        assert session.permits(url)


def test_ranges_pass_through(upstream, proxy) -> None:
    entry = proxy.url_for(Stream(f"{upstream}/tiny.mkv", {"Referer": REFERER}))
    status, headers, data = get(entry, {"Range": "bytes=0-99"})
    assert status == 206
    assert headers["Content-Range"].startswith("bytes 0-99/")
    assert data == (DATA / "tiny.mkv").read_bytes()[:100]
    assert Upstream.seen[-1][2] == "bytes=0-99"


def test_only_urls_of_a_given_stream_are_served(upstream, proxy) -> None:
    entry = proxy.url_for(Stream(f"{upstream}/hls/master.m3u8", {"Referer": REFERER}))
    token_path = urlsplit(entry).path.rsplit("/", 1)[0]
    elsewhere = f"http://127.0.0.1:{proxy.port}{token_path}/x?u=https%3A%2F%2Fevil.example%2F"
    with pytest.raises(urllib.error.HTTPError) as error:
        get(elsewhere)
    assert error.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as error:
        get(f"http://127.0.0.1:{proxy.port}/unknown/x?u=" + entry.split("u=")[1])
    assert error.value.code == 403
    assert Upstream.seen == []


def test_forget_revokes_every_stream(upstream, proxy) -> None:
    entry = proxy.url_for(Stream(f"{upstream}/hls/master.m3u8", {"Referer": REFERER}))
    proxy.forget()
    with pytest.raises(urllib.error.HTTPError) as error:
        get(entry)
    assert error.value.code == 403


def test_upstream_errors_come_back_as_errors(upstream, proxy) -> None:
    missing = proxy.url_for(Stream(f"{upstream}/nope.m3u8", {"Referer": REFERER}))
    with pytest.raises(urllib.error.HTTPError) as error:
        get(missing)
    assert error.value.code == 404
    no_referer = proxy.url_for(Stream(f"{upstream}/hls/master.m3u8"))
    with pytest.raises(urllib.error.HTTPError) as error:
        get(no_referer)
    assert error.value.code == 403


@pytest.mark.parametrize(
    ("url", "content_type", "head", "expected"),
    [
        ("https://x/a.m3u8", "", b"", True),
        ("https://x/a", "application/vnd.apple.mpegurl", b"", True),
        ("https://x/a", "text/plain", b"  #EXTM3U\n", True),
        ("https://x/seg.ts", "video/mp2t", b"G@", False),
    ],
)
def test_is_playlist(url: str, content_type: str, head: bytes, expected: bool) -> None:
    assert is_playlist(url, content_type, head) is expected


MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Türkçe",URI="audio/tr.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=800000,AVERAGE-BANDWIDTH=9000000,RESOLUTION=640x360,AUDIO="aud"
360/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,AUDIO="aud"

1080/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,AUDIO="aud"
720/index.m3u8
"""


def test_only_the_best_variant_is_kept() -> None:
    from series_dl.gui.streamproxy import best_variant_only

    kept = best_variant_only(MASTER)
    uris = [line for line in kept.splitlines() if line and not line.startswith("#")]
    assert uris == ["1080/index.m3u8"]
    assert kept.count("#EXT-X-STREAM-INF") == 1
    assert 'URI="audio/tr.m3u8"' in kept  # the audio rendition stays


def test_without_resolutions_the_highest_bitrate_wins() -> None:
    from series_dl.gui.streamproxy import best_variant_only

    master = (
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nlow.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=300\nhigh.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=200\nmid.m3u8\n"
    )
    kept = best_variant_only(master)
    assert [line for line in kept.splitlines() if not line.startswith("#")] == ["high.m3u8"]


def test_media_playlists_pass_unchanged() -> None:
    from series_dl.gui.streamproxy import best_variant_only

    media = (DATA / "hls" / "media.m3u8").read_text()
    assert best_variant_only(media) == media


def test_abr_master_is_rewritten_to_the_best_variant(upstream, proxy) -> None:
    """The player must get the 480x270 variant, not the first (smallest) one."""
    entry = proxy.url_for(Stream(f"{upstream}/abr/master.m3u8", {"Referer": REFERER}))

    _, _, body = get(entry)
    variants = [line for line in body.decode().splitlines() if line and not line.startswith("#")]
    assert len(variants) == 1
    assert target_of(variants[0]) == f"{upstream}/abr/high/index.m3u8"

    _, _, media = get(variants[0])
    segments = [line for line in media.decode().splitlines() if line and not line.startswith("#")]
    assert [target_of(segment) for segment in segments] == [f"{upstream}/abr/high/seg0.ts"]
    _, _, data = get(segments[0])
    assert data == (DATA / "abr" / "high" / "seg0.ts").read_bytes()


class PHPUpstream(SimpleHTTPRequestHandler):
    """Serves the HLS fixture the way PHP CDNs often do: text/html, plus a quirk."""

    quirk = "plain"

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        name = self.path.split("?")[0].lstrip("/")
        body = (DATA / "hls" / name).read_bytes()
        headers = {"Content-Type": "text/html; charset=UTF-8"}
        if name.endswith(".m3u8") and self.quirk == "bom":
            body = b"\xef\xbb\xbf" + body
        if name.endswith(".m3u8") and self.quirk == "blank":
            body = b"\r\n\n" + body
        if self.quirk == "gzip":
            body = gzip.compress(body)
            headers["Content-Encoding"] = "gzip"
        self.send_response(200)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.mark.parametrize("quirk", ["bom", "blank", "gzip"])
def test_php_style_playlists_reach_the_player_clean(proxy, quirk: str) -> None:
    handler = type("Quirky", (PHPUpstream,), {"quirk": quirk})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _, headers, body = get(proxy.url_for(Stream(f"{base}/media.m3u8")))
        text = body.decode("utf-8")
        assert text.startswith("#EXTM3U\n")  # FFmpeg reads nothing else as a playlist
        segments = [line for line in text.splitlines() if line and not line.startswith("#")]
        assert [target_of(s) for s in segments] == [f"{base}/seg0.ts", f"{base}/seg1.ts"]
        _, headers, data = get(segments[0])
        assert data == (DATA / "hls" / "seg0.ts").read_bytes()
        assert "Content-Encoding" not in headers
    finally:
        server.shutdown()
        server.server_close()


def test_the_source_is_asked_for_uncompressed_bytes(upstream, proxy) -> None:
    seen: list[str | None] = []
    original = Upstream.do_GET

    def recording(self) -> None:
        seen.append(self.headers.get("Accept-Encoding"))
        original(self)

    Upstream.do_GET = recording
    try:
        get(proxy.url_for(Stream(f"{upstream}/hls/master.m3u8", {"Referer": REFERER})))
    finally:
        Upstream.do_GET = original
    assert seen == ["identity"]


def test_the_downloaders_headers_are_the_default_and_streams_override_them() -> None:
    from series_dl.gui.streamproxy import _Session

    defaults = _Session(Stream("https://x/m.m3u8")).headers
    assert "Chrome/" in defaults["User-Agent"]  # a real browser string, as yt-dlp sends
    assert defaults["Accept-Language"]
    assert defaults["Accept-Encoding"] == "identity"
    mine = _Session(Stream("https://x/m.m3u8", {"User-Agent": "Mine/1", "Referer": "r"})).headers
    assert (mine["User-Agent"], mine["Referer"]) == ("Mine/1", "r")


def test_warning_text_before_the_playlist_is_cut() -> None:
    from series_dl.gui.streamproxy import clean_playlist

    body = b"<b>Deprecated</b>: something in nl.php on line 3\n#EXTM3U\n#EXTINF:1,\nseg.ts\n"
    assert clean_playlist(body) == "#EXTM3U\n#EXTINF:1,\nseg.ts\n"
    assert clean_playlist(b"<html>Access denied</html>") is None


class TiedToUserAgent(BaseHTTPRequestHandler):
    """A CDN whose variant playlist only answers the client that resolved the stream."""

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        if self.path.startswith("/nm.php"):
            body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=2x2\nnl.php?v=1\n"
        elif self.headers.get("User-Agent") == "Resolver/1":
            body = b"#EXTM3U\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n"
        else:
            body = b"<html><body>Erisim engellendi</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=UTF-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def tied():
    server = ThreadingHTTPServer(("127.0.0.1", 0), TiedToUserAgent)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def variant_of(proxy: StreamProxy, master_url: str) -> str:
    _, _, body = get(master_url)
    return next(line for line in body.decode().splitlines() if not line.startswith("#"))


def test_a_variant_that_is_not_a_playlist_is_reported(proxy, tied, capfd) -> None:
    variant = variant_of(proxy, proxy.url_for(Stream(f"{tied}/nm.php")))
    with pytest.raises(urllib.error.HTTPError) as error:
        get(variant)
    assert error.value.code == 502
    report = capfd.readouterr().err
    assert "/nl.php bir oynatma listesi yerine HTTP 200" in report
    assert "Content-Type='text/html; charset=UTF-8'" in report
    assert "Erisim engellendi" in report
    assert "v=1" not in report  # the token stays out of the terminal


def test_a_stream_carrying_its_user_agent_gets_the_variant(proxy, tied) -> None:
    stream = Stream(f"{tied}/nm.php", {"User-Agent": "Resolver/1"})
    variant = variant_of(proxy, proxy.url_for(stream))
    _, _, body = get(variant)
    assert body.decode().startswith("#EXTM3U\n")


FAKE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(300)


class DisguisingCDN(BaseHTTPRequestHandler):
    """Segments named .jpg, served as image/jpeg, each behind a real PNG header."""

    covered = True

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        path = self.path.split("?")[0]
        if path == "/nl.php":
            text = (DATA / "hls" / "media.m3u8").read_text()
            text = text.replace("seg0.ts", "f/a/X0.jpg?v=1").replace("seg1.ts", "f/a/X1.m4s")
            body = text.encode()
            kind = "text/html"
        else:
            number = path[-5] if path.endswith(".jpg") else "1"
            body = (DATA / "hls" / f"seg{number}.ts").read_bytes()
            body = (FAKE_PNG + body) if self.covered else body
            kind = "image/jpeg"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def disguised():
    server = ThreadingHTTPServer(("127.0.0.1", 0), DisguisingCDN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://cdn/f/a/wUJVQz0.jpg?v=1", "wUJVQz0.ts"),
        ("https://cdn/seg.png", "seg.ts"),
        ("https://cdn/chunk", "chunk.ts"),
        ("https://cdn/v/seg-1.m4s", "seg-1.m4s"),
        ("https://cdn/v/seg.ts?x=.jpg", "seg.ts"),
    ],
)
def test_segment_names_get_a_media_extension(url: str, name: str) -> None:
    from series_dl.gui.streamproxy import segment_name

    assert segment_name(url) == name


def test_ts_start_finds_three_packets_in_a_row() -> None:
    from series_dl.gui.streamproxy import ts_start

    segment = (DATA / "hls" / "seg0.ts").read_bytes()
    assert ts_start(FAKE_PNG + segment) == len(FAKE_PNG)
    assert ts_start(segment) == 0
    assert ts_start(FAKE_PNG) is None


def disguised_segments(proxy: StreamProxy, base: str) -> list[str]:
    _, _, body = get(proxy.url_for(Stream(f"{base}/nl.php")))
    return [line for line in body.decode().splitlines() if line and not line.startswith("#")]


def test_disguised_segments_are_renamed_and_uncovered(proxy, disguised) -> None:
    segments = disguised_segments(proxy, disguised)
    assert [urlsplit(s).path.rsplit("/", 1)[-1] for s in segments] == ["X0.ts", "X1.m4s"]

    real = (DATA / "hls" / "seg0.ts").read_bytes()
    for headers in ({}, {"Range": "bytes=0-"}):  # FFmpeg always sends the latter
        status, response, body = get(segments[0], headers)
        assert (status, body) == (200, real)
        assert response["Content-Type"] == "video/mp2t"
        assert int(response["Content-Length"]) == len(real)


def test_a_partial_range_is_passed_through_untouched(proxy, disguised) -> None:
    segments = disguised_segments(proxy, disguised)
    _, _, body = get(segments[0], {"Range": "bytes=10-"})
    assert body.startswith(FAKE_PNG[:4])  # not a whole-file request; left alone


def test_segments_without_a_cover_are_untouched(proxy, disguised) -> None:
    DisguisingCDN.covered = False
    try:
        segments = disguised_segments(proxy, disguised)
        status, response, body = get(segments[0])
    finally:
        DisguisingCDN.covered = True
    assert body == (DATA / "hls" / "seg0.ts").read_bytes()
    assert response["Content-Type"] == "image/jpeg"


def test_episodes_get_an_end_marker_so_they_can_be_seeked(proxy) -> None:
    from series_dl.gui.streamproxy import _Session

    unfinished = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts\n#EXTINF:4,\nb.ts\n"
    session = _Session(Stream("https://cdn/a/media.m3u8"))
    text = proxy.rewrite_playlist("t", session, "https://cdn/a/media.m3u8", unfinished)
    assert text.rstrip().endswith("#EXT-X-ENDLIST")

    finished = (DATA / "hls" / "media.m3u8").read_text()
    text = proxy.rewrite_playlist("t", session, "https://cdn/a/media.m3u8", finished)
    assert text.count("#EXT-X-ENDLIST") == 1

    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n"
    assert "#EXT-X-ENDLIST" not in proxy.rewrite_playlist("t", session, "https://cdn/m", master)

    live = _Session(Stream("https://cdn/a/media.m3u8", live=True))
    assert "#EXT-X-ENDLIST" not in proxy.rewrite_playlist("t", live, "https://cdn/m", unfinished)


def test_hls_subtitles_are_kept_from_ffmpeg_and_loaded_once(upstream, proxy) -> None:
    entry = proxy.url_for(Stream(f"{upstream}/hls/master-subs.m3u8", {"Referer": REFERER}))
    _, _, body = get(entry)  # what the player sees
    master = body.decode()
    assert "TYPE=SUBTITLES" not in master
    assert 'SUBTITLES="' not in master

    tracks = proxy.subtitle_tracks(entry)
    assert [(t.label, t.language) for t in tracks] == [("Türkçe", "tr")]
    assert [(c.start, c.end, c.text) for c in tracks[0].cues] == [
        (100, 1000, "Merhaba dünya"),
        (1050, 1950, "İkinci satır"),
    ]
    requested = [path.split("?")[0] for path, _, _ in Upstream.seen]
    assert requested.count("/hls/master-subs.m3u8") == 1  # cached, never asked twice
    assert {referer for _, referer, _ in Upstream.seen} == {REFERER}


def test_subtitle_files_named_by_the_connector_load_too(proxy, tmp_path: Path) -> None:
    from series_dl.models import Subtitle

    (tmp_path / "tr.srt").write_bytes(
        "1\n00:00:01,000 --> 00:00:02,000\nŞimdi ığdır\n".encode("cp1254")
    )
    (tmp_path / "video.mp4").write_bytes(b"")
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(SimpleHTTPRequestHandler, directory=tmp_path)
    )
    server.RequestHandlerClass.log_message = lambda *args: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        stream = Stream(f"{base}/video.mp4", subtitles=[Subtitle(f"{base}/tr.srt", "tur")])
        tracks = proxy.subtitle_tracks(proxy.url_for(stream))
    finally:
        server.shutdown()
        server.server_close()
    assert [(t.label, t.language) for t in tracks] == [("Türkçe", "tur")]
    assert tracks[0].cues[0].text == "Şimdi ığdır"


def test_no_subtitles_means_no_tracks(upstream, proxy) -> None:
    entry = proxy.url_for(Stream(f"{upstream}/hls/master.m3u8", {"Referer": REFERER}))
    assert proxy.subtitle_tracks(entry) == []
    assert proxy.subtitle_tracks("http://127.0.0.1:1/unknown/x?u=y") == []


class SlowSubtitles(BaseHTTPRequestHandler):
    """A 40-piece subtitle playlist; every piece takes 0.1 s, behind a PNG header."""

    pieces = 40

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        path = self.path.split("?")[0]
        if path == "/master.m3u8":
            body = (
                '#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="Türkçe",'
                'LANGUAGE="tr",URI="subs.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1,SUBTITLES="s"\nvideo.m3u8\n'
            ).encode()
        elif path == "/subs.m3u8":
            lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:1"]
            for index in range(self.pieces):
                lines += ["#EXTINF:1,", f"p{index}.jpg"]
            body = ("\n".join(lines) + "\n#EXT-X-ENDLIST\n").encode()
        else:
            time.sleep(0.1)
            index = int(path[2:].split(".")[0])
            vtt = (
                f"WEBVTT\n\n00:00:{index:02d}.000 --> 00:00:{index:02d}.900\n"
                f"Satır {index} ğüşıöç\n"
            )
            body = FAKE_PNG + vtt.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def slow_subtitles():
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowSubtitles)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/master.m3u8"
    server.shutdown()
    server.server_close()


def test_long_subtitle_playlists_load_in_parallel_and_show_early(proxy, slow_subtitles) -> None:
    from series_dl.gui.subtitles import SubtitleTrack

    entry = proxy.url_for(Stream(slow_subtitles))
    [source] = proxy.subtitle_sources(entry)
    assert (source.name, source.language, source.playlist) == ("Türkçe", "tr", True)

    track = SubtitleTrack(source.name, source.language)
    done: list[tuple[int, int]] = []
    started = time.monotonic()
    worker = threading.Thread(
        target=lambda: done.append(proxy.load_subtitles(entry, source, track))
    )
    worker.start()
    deadline = time.monotonic() + 5
    while not track.cues and time.monotonic() < deadline:
        time.sleep(0.01)
    assert track.cues and not done  # lines show before the last piece arrives
    worker.join(10)
    assert done == [(40, 0)]
    assert time.monotonic() - started < 2.5  # 40 × 0.1 s one by one would take 4 s
    assert len(track.cues) == 40
    assert track.text_at(5200) == "Satır 5 ğüşıöç"  # image header dropped, UTF-8 kept
