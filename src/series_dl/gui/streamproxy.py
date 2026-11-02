"""A loopback HTTP proxy that adds a stream's headers to every request.

Qt's media player can't send custom headers, but many sources only serve a
stream with the right Referer or User-Agent. The player is pointed at this
proxy instead; it fetches from the source with the headers attached and
rewrites HLS playlists so their segments, keys and variant playlists come
through the proxy too.

It listens on 127.0.0.1 only, and serves nothing but the URLs of streams it
was given and the URLs those streams' playlists point to.
"""

from __future__ import annotations

import re
import secrets
import shutil
import sys
import threading
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from series_dl.connectors.base import run_batch
from series_dl.gui import subtitles
from series_dl.models import Stream

TIMEOUT = 20
PLAYLIST_LIMIT = 4 * 1024 * 1024
CHUNK = 64 * 1024
SNIFF = 64  # bytes read to tell a playlist from a segment
SUBTITLE_WORKERS = 8
BOM = b"\xef\xbb\xbf"
# Headers worth passing between the player and the source, both ways.
REQUEST_HEADERS = ("Range", "If-Range")
RESPONSE_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
_URI_ATTRIBUTE = re.compile(r'URI="([^"]+)"')
_ATTRIBUTE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_SUBTITLES_GROUP = re.compile(r',?SUBTITLES="[^"]*"')
# Talks to our own loopback server; a system-wide HTTP proxy must not get in between.
_LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_RESOLUTION = re.compile(r"RESOLUTION=(\d+)x(\d+)")
_BANDWIDTH = re.compile(r"(?<![-A-Z])BANDWIDTH=(\d+)")
# Renditions are playlists too; keys (#EXT-X-KEY) and init segments are not.
_PLAYLIST_TAGS = ("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF")
# FFmpeg (7.1+) only takes HLS segments whose URL ends in one of these.
SEGMENT_EXTENSIONS = frozenset(
    "3gp 3gpp aac ac3 avi cmfa cmfv ec3 f4f flac isma ismv m2t m2ts m4a m4s m4v mkv mov mp2 "
    "mp3 mp4 mpeg mpg mts ogg ts vob vtt wav webm webvtt".split()
)
# Some CDNs disguise segments as images, often with a real image header in front.
IMAGE_SIGNATURES = (b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"BM", b"RIFF")
TS_PACKET = 188
SEGMENT_SNIFF = 64 * 1024


def segment_name(url: str) -> str:
    """The file name a segment gets in the proxy's URL.

    FFmpeg refuses segments named like images (``wUJVQz0.jpg``), which some
    CDNs use to disguise video. The proxy finds the real address in the
    query, so the name is cosmetic: anything that isn't a media extension
    becomes ``.ts``.
    """
    name = urlsplit(url).path.rsplit("/", 1)[-1] or "segment"
    stem, dot, extension = name.rpartition(".")
    if dot and extension.lower() in SEGMENT_EXTENSIONS:
        return name
    return f"{stem or name}.ts"


def ts_start(data: bytes) -> int | None:
    """Where MPEG-TS packets begin: three sync bytes, one packet apart."""
    for offset in range(len(data) - 2 * TS_PACKET):
        if data[offset] == data[offset + TS_PACKET] == data[offset + 2 * TS_PACKET] == 0x47:
            return offset
    return None


def default_headers() -> dict[str, str]:
    """What the downloader (yt-dlp) sends, so streaming looks the same to a source.

    A stream's own headers go on top. Sources that tie their URLs to the
    client that asked for them need the stream to carry that client's
    User-Agent too.
    """
    try:
        from yt_dlp.utils.networking import std_headers
    except ImportError:  # pragma: no cover - yt-dlp is a dependency
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
        }
    return dict(std_headers)


def best_variant_only(text: str) -> str:
    """Keep only the best variant of an HLS master playlist.

    Qt plays a master playlist's first variant, usually the smallest. Keeping
    the largest (resolution, then bitrate) gives the quality a download gets,
    and stops FFmpeg fetching variants nobody watches. Audio and subtitle
    renditions (#EXT-X-MEDIA) are left alone. Media playlists pass unchanged.
    """
    lines = text.splitlines()
    variants = []  # (rank, index of the #EXT-X-STREAM-INF line)
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            size = _RESOLUTION.search(line)
            rate = _BANDWIDTH.search(line)
            area = int(size.group(1)) * int(size.group(2)) if size else 0
            variants.append(((area, int(rate.group(1)) if rate else 0), index))
    if len(variants) < 2:
        return text
    best = max(variants)[1]
    drop: set[int] = set()
    for _, index in variants:
        if index == best:
            continue
        drop.add(index)
        # The variant's URI is the next line that isn't a tag or blank.
        for follower in range(index + 1, len(lines)):
            if lines[follower].strip() and not lines[follower].startswith("#"):
                drop.add(follower)
                break
    return "\n".join(line for index, line in enumerate(lines) if index not in drop) + "\n"


@dataclass(frozen=True)
class SubtitleSource:
    label: str
    language: str
    url: str
    playlist: bool  # an HLS subtitle playlist, rather than a single file

    @property
    def name(self) -> str:
        return self.label or subtitles.language_label(self.language)


def _source(label: str, language: str, url: str, playlist: bool) -> SubtitleSource:
    # Players often label a track "Türkçe" without a language code.
    return SubtitleSource(
        label, language or subtitles.language_from_label(label), url, playlist
    )


def _token_of(entry: str) -> str:
    return urlsplit(entry).path.strip("/").split("/", 1)[0]


class _Session:
    def __init__(self, stream: Stream) -> None:
        # Ask for plain bytes; _Decoded copes if the source compresses anyway.
        self.headers = {**default_headers(), "Accept-Encoding": "identity", **stream.headers}
        self.allowed = {stream.url, *(subtitle.url for subtitle in stream.subtitles)}
        self.live = stream.live
        # (label, language, url): files the connector named, then any subtitle
        # tracks a master playlist lists.
        self.subtitle_files = [(s.label, s.language, s.url) for s in stream.subtitles]
        self.renditions: list[tuple[str, str, str]] = []
        # Rewritten playlists, so a second request (the app loading subtitles,
        # or the player again) never re-asks the source for a one-time URL.
        self.cache: dict[str, str] = {}
        self.playlists: set[str] = set()  # URLs a playlist named as playlists
        self.segments: set[str] = set()  # URLs a media playlist named as segments
        self.lock = threading.Lock()

    def allow(self, url: str, playlist: bool = False, segment: bool = False) -> None:
        with self.lock:
            self.allowed.add(url)
            if playlist:
                self.playlists.add(url)
            if segment:
                self.segments.add(url)

    def expects_playlist(self, url: str) -> bool:
        with self.lock:
            return url in self.playlists

    def is_segment(self, url: str) -> bool:
        with self.lock:
            return url in self.segments

    def permits(self, url: str) -> bool:
        with self.lock:
            return url in self.allowed

    def cached(self, url: str) -> str | None:
        with self.lock:
            return self.cache.get(url)

    def remember(self, url: str, playlist: str) -> None:
        with self.lock:
            self.cache[url] = playlist

    def add_rendition(self, label: str, language: str, url: str) -> None:
        with self.lock:
            if all(existing[2] != url for existing in self.renditions):
                self.renditions.append((label, language, url))


class StreamProxy:
    """Start once; hand each stream to :meth:`url_for` and play what it returns."""

    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    @property
    def port(self) -> int:
        self._start()
        return self._server.server_address[1]

    def url_for(self, stream: Stream) -> str:
        token = secrets.token_urlsafe(16)
        with self._lock:
            self._sessions[token] = _Session(stream)
        return self._proxied(token, stream.url)

    def subtitle_sources(self, entry: str) -> list[SubtitleSource]:
        """Subtitles on offer for the stream behind ``entry`` (a URL from :meth:`url_for`).

        Tracks an HLS master playlist lists, then files the connector named.
        Blocking but quick: it reads the master playlist, cached once the
        player has asked for it.
        """
        session = self._session(_token_of(entry))
        if session is None:
            return []
        try:
            _loopback(entry)
        except OSError:
            pass  # the player will report the stream itself
        return [
            *(_source(*rendition, True) for rendition in session.renditions),
            *(_source(*named, False) for named in session.subtitle_files),
        ]

    def load_subtitles(
        self, entry: str, source: SubtitleSource, track: subtitles.SubtitleTrack
    ) -> tuple[int, int]:
        """Fill ``track`` from ``source``; returns (pieces loaded, pieces failed).

        Blocking. A subtitle playlist can have hundreds of small WebVTT
        segments, so they load several at a time and their lines are added
        to ``track`` as they arrive; the player shows them straight away.
        """
        token = _token_of(entry)
        try:
            body = _loopback(self._proxied(token, source.url))
        except OSError:
            return 0, 1
        if not source.playlist:
            track.add(subtitles.parse(subtitles.decode(body)))
            return 1, 0
        segments = [
            line.strip()
            for line in body.decode("utf-8", "replace").splitlines()
            if line.strip() and not line.startswith("#")
        ]
        failed: list[str] = []

        def fetch(url: str) -> None:
            try:
                track.add(subtitles.parse(subtitles.decode(_loopback(url))))
            except OSError:
                failed.append(url)

        run_batch(fetch, segments, SUBTITLE_WORKERS, name="subtitles")
        return len(segments) - len(failed), len(failed)

    def subtitle_tracks(self, entry: str) -> list[subtitles.SubtitleTrack]:
        """Every subtitle track, fully loaded; tracks with no lines are left out."""
        tracks = []
        for source in self.subtitle_sources(entry):
            track = subtitles.SubtitleTrack(source.name, source.language)
            self.load_subtitles(entry, source, track)
            if track.cues:
                tracks.append(track)
        return tracks

    def release(self, entry: str) -> None:
        """Drop the stream behind ``entry``; its URLs stop working."""
        with self._lock:
            self._sessions.pop(_token_of(entry), None)

    def forget(self) -> None:
        """Drop every stream handed out so far; their URLs stop working."""
        with self._lock:
            self._sessions.clear()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ------------------------------------------------------------- internals
    def _start(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            proxy = self

            class Handler(_Handler):
                owner = proxy

            self._server = _Server(("127.0.0.1", 0), Handler)
            threading.Thread(
                target=self._server.serve_forever, name="stream-proxy", daemon=True
            ).start()

    def _proxied(self, token: str, url: str, name: str | None = None) -> str:
        # The last path segment keeps the original file name, so the player
        # can still tell a playlist (.m3u8) from a segment (.ts) by its URL.
        name = quote(name or urlsplit(url).path.rsplit("/", 1)[-1] or "stream")
        return f"http://127.0.0.1:{self.port}/{token}/{name}?u={quote(url, safe='')}"

    def _session(self, token: str) -> _Session | None:
        with self._lock:
            return self._sessions.get(token)

    def rewrite_playlist(self, token: str, session: _Session, base: str, text: str) -> str:
        """Point every URL in an HLS playlist back at the proxy."""

        def proxied(reference: str, playlist: bool = False, segment: bool = False) -> str:
            absolute = urljoin(base, reference.strip())
            session.allow(absolute, playlist, segment)
            return self._proxied(token, absolute, segment_name(absolute) if segment else None)

        lines = []
        variant_next = False  # the URI after #EXT-X-STREAM-INF is a playlist
        for line in best_variant_only(text).splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                # In a media playlist every plain URI line is a segment.
                lines.append(proxied(stripped, variant_next, not variant_next))
                variant_next = False
            elif stripped.startswith("#EXT-X-MEDIA") and "TYPE=SUBTITLES" in stripped:
                # FFmpeg in Qt shows nothing from these; the app draws them
                # itself (subtitle_tracks), so the player needn't fetch them.
                attributes = {
                    key: value.strip('"') for key, value in _ATTRIBUTE.findall(stripped[13:])
                }
                if attributes.get("URI"):
                    absolute = urljoin(base, attributes["URI"])
                    session.allow(absolute, playlist=True)
                    session.add_rendition(
                        attributes.get("NAME", ""), attributes.get("LANGUAGE", ""), absolute
                    )
            elif stripped.startswith("#") and "URI=" in stripped:
                playlist = stripped.startswith(_PLAYLIST_TAGS)
                lines.append(
                    _URI_ATTRIBUTE.sub(
                        lambda m, playlist=playlist: f'URI="{proxied(m.group(1), playlist)}"',
                        line,
                    )
                )
            else:
                if stripped.startswith("#EXT-X-STREAM-INF"):
                    variant_next = True
                    line = _SUBTITLES_GROUP.sub("", line)  # its group is gone
                lines.append(line)
        if not session.live and is_unfinished_media_playlist(text):
            # Without it FFmpeg treats an episode as live: no duration, no
            # seeking, and the playlist is fetched again every few seconds.
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"


def _loopback(url: str) -> bytes:
    with _LOOPBACK.open(url, timeout=TIMEOUT) as response:
        return response.read()


def is_unfinished_media_playlist(text: str) -> bool:
    return (
        "#EXTINF" in text
        and "#EXT-X-STREAM-INF" not in text
        and "#EXT-X-ENDLIST" not in text
    )


def is_playlist(url: str, content_type: str, head: bytes) -> bool:
    content_type = content_type.lower()
    return (
        "mpegurl" in content_type
        or urlsplit(url).path.lower().endswith(".m3u8")
        or head.lstrip().removeprefix(BOM).lstrip().startswith(b"#EXTM3U")
    )


def clean_playlist(body: bytes) -> str | None:
    """The playlist text as FFmpeg insists on it: ``#EXTM3U`` on the very first line.

    PHP endpoints often send a UTF-8 BOM, blank lines or warning text first;
    yt-dlp shrugs that off but FFmpeg rejects the whole playlist ("Invalid
    data found"). None when the body holds no playlist at all.
    """
    text = body.decode("utf-8-sig", "replace")
    start = text.find("#EXTM3U")
    return text[start:] if start >= 0 else None


def describe(url: str, status: int, headers, body: bytes) -> str:
    """One line on what a source sent instead of a playlist."""
    parts = urlsplit(url)
    preview = body[:160].decode("utf-8", "replace").replace("\n", "\\n")
    return (
        f"[yayın] {parts.netloc}{parts.path} bir oynatma listesi yerine HTTP {status}, "
        f"Content-Type={headers.get('Content-Type')!r}, "
        f"Content-Encoding={headers.get('Content-Encoding')!r}, {len(body)} bayt döndürdü: "
        f"{preview!r}"
    )


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        # The player drops connections whenever it seeks or stops; that's
        # not worth a traceback in the terminal.
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


class _Decoded:
    """An upstream body with any gzip/deflate compression undone."""

    def __init__(self, raw, encoding: str) -> None:
        self.raw = raw
        encoding = encoding.strip().lower()
        self.compressed = encoding in ("gzip", "x-gzip", "deflate")
        # 32 + 15: let zlib tell gzip and zlib-wrapped deflate apart itself.
        self._inflate = zlib.decompressobj(32 + zlib.MAX_WBITS) if self.compressed else None
        self._buffer = b""
        self._done = False

    def read(self, size: int) -> bytes:
        if self._inflate is None:
            return self.raw.read(size)
        while len(self._buffer) < size and not self._done:
            chunk = self.raw.read(CHUNK)
            if chunk:
                self._buffer += self._inflate.decompress(chunk)
            else:
                self._buffer += self._inflate.flush()
                self._done = True
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data


class _Handler(BaseHTTPRequestHandler):
    owner: StreamProxy
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib name
        pass  # the player's requests are not worth a terminal line each

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        parts = urlsplit(self.path)
        token = parts.path.strip("/").split("/", 1)[0]
        target = parse_qs(parts.query).get("u", [""])[0]
        session = self.owner._session(token)
        if session is None or not target or not session.permits(target):
            self._fail(403, "Bu adres bu yayına ait değil")
            return
        cached = session.cached(target)
        if cached is not None:
            self._send_bytes(cached.encode("utf-8"), "application/vnd.apple.mpegurl")
            return

        request = urllib.request.Request(target, headers=dict(session.headers))
        for name in REQUEST_HEADERS:
            if self.headers.get(name):
                request.add_header(name, self.headers[name])
        try:
            upstream = urllib.request.urlopen(request, timeout=TIMEOUT)
        except urllib.error.HTTPError as exc:
            self._fail(exc.code, f"Kaynak {exc.code} döndürdü")
            return
        except (OSError, ValueError) as exc:
            self._fail(502, f"Kaynağa ulaşılamadı: {exc}")
            return

        with upstream:
            body = _Decoded(upstream, upstream.headers.get("Content-Encoding", "identity"))
            content_type = upstream.headers.get("Content-Type", "")
            expected = session.expects_playlist(target)
            try:
                sniff = expected or not content_type.startswith("video/")
                head = body.read(SNIFF) if sniff else b""
                if expected or is_playlist(upstream.geturl(), content_type, head):
                    raw = head + body.read(PLAYLIST_LIMIT)
                    text = clean_playlist(raw)
                    if text is None:
                        # Say what came instead, or this is a guessing game.
                        print(describe(target, upstream.status, upstream.headers, raw),
                              file=sys.stderr, flush=True)
                        self._fail(502, "Kaynak oynatma listesi yerine başka bir şey döndürdü")
                        return
                    rewritten = self.owner.rewrite_playlist(token, session, upstream.geturl(), text)
                    session.remember(target, rewritten)
                    self._send_bytes(rewritten.encode("utf-8"), "application/vnd.apple.mpegurl")
                    return
            except zlib.error as exc:
                self._fail(502, f"Kaynağın sıkıştırması açılamadı: {exc}")
                return
            skip = 0
            # FFmpeg asks for "bytes=0-" even when it wants the whole file.
            whole = self.headers.get("Range", "bytes=0-").replace(" ", "") == "bytes=0-"
            if session.is_segment(target) and whole:
                head += body.read(SEGMENT_SNIFF - len(head))
                if head.startswith(IMAGE_SIGNATURES):
                    skip = ts_start(head) or 0
                    head = head[skip:]
            # A stripped segment is a whole new file: plain 200, no range.
            self.send_response(200 if skip else upstream.status)
            # Lengths and ranges describe the bytes as sent; drop them when
            # the player gets other ones (uncompressed, or without the cover).
            altered = body.compressed or skip > 0
            for name in RESPONSE_HEADERS:
                if altered and name in ("Content-Length", "Content-Range"):
                    continue
                if skip and name == "Content-Type":
                    continue
                if upstream.headers.get(name):
                    self.send_header(name, upstream.headers[name])
            if skip:
                self.send_header("Content-Type", "video/mp2t")
                length = upstream.headers.get("Content-Length")
                if length and not body.compressed:
                    self.send_header("Content-Length", str(int(length) - skip))
            if body.compressed or not upstream.headers.get("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            try:
                self.wfile.write(head)
                shutil.copyfileobj(body, self.wfile, CHUNK)
            except (BrokenPipeError, ConnectionResetError, zlib.error):
                pass  # the player seeked or closed; it will ask again

    def _send_bytes(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, status: int, message: str) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
