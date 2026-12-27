from __future__ import annotations

import base64
import hashlib
import itertools
import json
import re
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from series_dl.connectors.base import (
    ProgressCallback,
    SeriesConnector,
    find_subtitles,
    run_batch,
)
from series_dl.connectors.tracks import (
    AudioChoice,
    keep_one_audio,
    pick_subtitle,
    track_language,
)
from series_dl.gui import subtitles as subtitle_files
from series_dl.gui.streamproxy import StreamProxy
from series_dl.models import (
    CatalogFilters,
    CatalogPage,
    DownloadItem,
    DownloadResult,
    Episode,
    FilterOption,
    NewEpisode,
    Series,
    Stream,
    Subtitle,
)

# ---------------------------------------------------------------------------
# diziwatch.app connector.
#
# - Search and the full catalog go through the site's JSON endpoint
#   (POST /api/mj, actions "findSeries" and "searchContent"). findSeries
#   pages through everything (100 rows max per call); searchContent is the
#   legacy fuzzy search, capped at 15 results, kept as a fallback because it
#   also matches alternative titles.
# - A series page is server-rendered; seasons, episodes and the synopsis are
#   read out of the embedded Next.js flight payload.
# - The episode list pages (/episodes, /dizi-bolumleri) list the site's latest
#   episodes; they feed "Yeni bölümler" on Keşfet.
# - Each episode page carries an encrypted iframe URL (AES-CBC, PBKDF2-SHA512
#   key), which resolves to the embed provider's HLS master playlist.
# ---------------------------------------------------------------------------

BASE_URL = "https://diziwatch.app"
API_URL = f"{BASE_URL}/api/mj"
EPISODES_URL = f"{BASE_URL}/episodes"
SERIES_EPISODES_URL = f"{BASE_URL}/dizi-bolumleri"
ARCHIVE_URL = f"{BASE_URL}/dizi-arsivi"
FIND_ACTION = "findSeries"
SEARCH_ACTION = "searchContent"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Google's AMP image cache URL: .../i/s/<origin host>/<path>.
_AMP_IMAGE = re.compile(r"^https?://[^/]+\.cdn\.ampproject\.org/i/(?:s/)?([^/]+)(/.*)$")
_EPISODE_PATH = re.compile(r"/sezon-(\d+)/bolum-(\d+)/?$")
_FLAG = re.compile(r"^[\U0001F1E6-\U0001F1FF]{2}$")
_ANIMATION = "Animasyon"
_JAPAN = {"Japonya", "Japan"}
# Tüm diziler's kinds -> findSeries content type. "" is everything.
CATALOG_KINDS = (
    ("dizi", "Yabancı diziler", 1),
    ("asya", "Asya dizileri", 2),
    ("anime", "Anime", 3),
)
_CONTENT_TYPES = {key: content_type for key, _label, content_type in CATALOG_KINDS}
# The archive page's year range when it can't be read.
FIRST_YEAR = 1950


class DownloadCancelled(Exception):
    """Raised from a progress hook to abort yt-dlp when the batch is cancelled."""


def _absolute(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith(("http://", "https://")):
        return url
    return f"{BASE_URL}/{url.lstrip('/')}"


def _image_url(url: str | None) -> str | None:
    """Point an image at its origin instead of the AMP cache.

    The site's search payload wraps posters (and backdrops/logos) in Google's
    AMP image cache. That cache only holds some of them and answers 404 for the
    rest; the origin host always has the file, so unwrap the cache URL.
    """
    url = (url or "").strip()
    if not url:
        return None
    url = _absolute(url)
    match = _AMP_IMAGE.match(url)
    if match:
        return f"https://{match.group(1)}{match.group(2)}"
    return url


def _save_subtitle(proxy: StreamProxy, entry: str, video: Path, preferred: str) -> None:
    """Save the subtitle settings prefer next to ``video``, named as the player looks."""
    choice = pick_subtitle(proxy.subtitle_sources(entry), preferred)
    if choice is None:
        return
    track = subtitle_files.SubtitleTrack(choice.name, choice.language)
    _, failed = proxy.load_subtitles(entry, choice, track)
    if not track.cues:
        print(f"[altyazı] {choice.name} indirilemedi", file=sys.stderr, flush=True)
        return
    if failed:
        print(f"[altyazı] {choice.name}: {failed} parça alınamadı", file=sys.stderr, flush=True)
    language = track_language(choice.language, choice.label)
    target = video.with_name(f"{video.stem}.{language}.srt" if language else f"{video.stem}.srt")
    try:
        target.write_text(subtitle_files.to_srt(track.cues), encoding="utf-8")
    except OSError as exc:
        print(f"[altyazı] {target.name} yazılamadı: {exc}", file=sys.stderr, flush=True)


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return BASE_URL
    return f"{parts.scheme}://{parts.netloc}/"


def _http(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    merged = {
        "user-agent": USER_AGENT,
        "accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "accept-language": "en-US,en;q=0.9,tr;q=0.8",
    }
    if headers:
        merged.update(headers)
    request = urllib.request.Request(url, data=data, headers=merged)
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", "replace")


def _api_full(action: str, params: Sequence[Any]) -> dict[str, Any]:
    """Call a ``/api/mj`` action and return the whole body.

    Some actions (``findSeries``) also report pagination alongside
    ``result``: ``{"ok": true, "result": [...], "pagination": {...}}``.
    """
    payload = json.dumps({"action": action, "params": list(params)}).encode("utf-8")
    raw = _http(
        API_URL,
        data=payload,
        headers={"content-type": "application/json", "origin": BASE_URL},
    )
    body = json.loads(raw)
    if not isinstance(body, dict) or not body.get("ok"):
        message = (body or {}).get("message") or (body or {}).get("error") or "request failed"
        raise RuntimeError(f"diziwatch API error: {message}")
    return body


def _api(action: str, params: Sequence[Any]) -> Any:
    return _api_full(action, params).get("result")


def _find_params(
    query: str = "",
    *,
    page: int = 1,
    page_size: int = 100,
    year: int = -1,
    year_end: int = -1,
    min_imdb: int = -1,
    country: str = "",
    category: str = "",
    sort: str = "date_desc",
    content_type: int = 1,
) -> list[Any]:
    """diziwatch's ``findSeries`` slots, mapped by fuzzing the live API:

    [0] first release year, [1] last release year (the archive page's
    yearStart/yearEnd; -1 leaves either end open), [2] minimum IMDb rating,
    [3] unused (always -1), [4] category id, [5] country id,
    [6] sort: date_desc (default) / imdb_desc / imdb_asc / title_asc /
    title_desc / view_desc, [7] curated list id (always -1), [8] page,
    [9] page size (max 100), [10] text query (no length floor),
    [11] content type: 1 foreign series, 2 Asian series (Korean, Thai,
    Chinese; the API calls it "film"), 3 anime, 0 everything.
    """
    return [
        year,
        year_end,
        min_imdb,
        -1,
        category,
        country,
        sort,
        -1,
        page,
        page_size,
        query,
        content_type,
    ]


def _find(query: str = "", **filters: Any) -> dict[str, Any]:
    """One ``findSeries`` call: the site's uncapped, paginated catalog query.

    ``filters`` accept the keyword arguments of :func:`_find_params`; the text
    query goes to the dedicated slot, so single-character searches work and
    there is no 15-result cap like ``searchContent``.
    """
    return _api_full(FIND_ACTION, _find_params(query, **filters))


def _series_from_row(entry: Any) -> Series | None:
    """One ``findSeries`` row as a :class:`Series`."""
    if not isinstance(entry, dict):
        return None
    slug = entry.get("used_slug")
    if not slug:
        return None
    point = entry.get("imdb_point")
    try:
        rating = float(point)
    except (TypeError, ValueError):
        rating = None
    if not rating or rating <= 0:
        rating = None
    return Series(
        id=_absolute(str(slug)),
        title=(
            str(entry.get("original_title") or "").strip()
            or str(entry.get("culture_title") or "").strip()
            or str(slug)
        ),
        year=entry.get("release_year") or None,
        poster=_image_url(entry.get("poster_url")),
        released=_release_date(entry.get("release_date")),
        rating=rating,
        genres=_genre_names(str(entry.get("categories") or "").split(",")),
    )


def _genre_names(names: Any) -> list[str]:
    """Clean genre names, in order, without repeats or blanks."""
    found: list[str] = []
    for name in names or []:
        name = str(name or "").strip()
        if name and name not in found:
            found.append(name)
    return found


def _rows_series(rows: Any) -> list[Series]:
    return [item for entry in rows or [] if (item := _series_from_row(entry))]


def _archive_options(data: str, key: str) -> list[FilterOption]:
    """``"<key>":[{"id":13,"name":"Almanya"}, …]`` from a flight payload.

    Skips same-named lists without ids, like the archive page's empty
    selected-filter lists (``"countries":[]``).
    """
    match = re.search(rf'"{key}":\s*(?=\[\s*\{{\s*"id")', data)
    if not match:
        return []
    try:
        entries, _ = json.JSONDecoder().raw_decode(data, match.end())
    except ValueError:
        return []
    return [
        FilterOption(str(entry["id"]), str(entry["name"]).strip())
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict) and entry.get("id") is not None and entry.get("name")
    ]


def _archive_year(data: str, key: str) -> int | None:
    """``"yearMin":1950`` from a flight payload."""
    found = re.search(rf'"{key}":\s*(\d{{4}})\b', data)
    return int(found.group(1)) if found else None


def _flight_data(html: str) -> str:
    """Concatenate the Next.js flight payload strings embedded in a page."""
    parts: list[str] = []
    for literal in re.findall(r"self\.__next_f\.push\((.*?)\)</script>", html, re.S):
        try:
            chunk = json.loads(literal)
        except ValueError:
            continue
        if len(chunk) > 1 and isinstance(chunk[1], str):
            parts.append(chunk[1])
    return "".join(parts)


def _flight_value(data: str, key: str) -> Any:
    marker = f'"{key}":'
    index = data.find(marker)
    if index < 0:
        raise KeyError(key)
    value, _ = json.JSONDecoder().raw_decode(data[index + len(marker):].lstrip())
    return value


def _page_data(data: str, marker: str) -> dict[str, Any] | None:
    """Decode the ``data`` object holding ``marker`` in a flight payload."""
    index = data.find(marker)
    if index < 0:
        return None
    start = data.rfind('"data":', 0, index)
    if start < 0:
        return None
    brace = data.find("{", start)
    try:
        value, _ = json.JSONDecoder().raw_decode(data[brace:])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _episode_numbers(href: str) -> tuple[int, int]:
    match = _EPISODE_PATH.search(urllib.parse.urlsplit(href).path)
    if not match:
        return 1, 0
    return int(match.group(1)), int(match.group(2))


def _series_url(href: str) -> str:
    """``/dizi/show/sezon-2/bolum-5`` -> ``https://diziwatch.app/dizi/show``."""
    path = urllib.parse.urlsplit(href).path.rstrip("/")
    marker = path.find("/sezon-")
    return _absolute(path[:marker] if marker >= 0 else path)


def _slot_text(value: Any) -> str | None:
    """A page slot's text; the site writes "–" where it has nothing."""
    text = str(value or "").strip()
    return text if text and text not in ("-", "–") else None


def _series_kind(genres: Sequence[str], country: str | None) -> str:
    """The site files everything under Diziler; tell anime apart by genre."""
    if _ANIMATION in genres:
        return "Anime" if country in _JAPAN else _ANIMATION
    return "Dizi"


def _release_date(value: Any) -> date | None:
    """The search API's ``object_release_date`` ("2023-08-31T00:00:00" or null)."""
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _episode_time(entry: dict[str, Any]) -> float:
    """Sort key: the site's epoch-ms timestamp, when present."""
    value = entry.get("_t")
    return float(value) if isinstance(value, (int, float)) else 0.0


def _decrypt_iframe(enc: dict[str, Any], key: str) -> str:
    from yt_dlp.aes import aes_cbc_decrypt_bytes

    salt = bytes.fromhex(enc["salt"])
    iv = bytes.fromhex(enc["iv"])
    ciphertext = base64.b64decode(enc["ciphertext"])
    derived = hashlib.pbkdf2_hmac("sha512", key.encode("utf-8"), salt, 999, dklen=32)
    plain = aes_cbc_decrypt_bytes(ciphertext, derived, iv)
    if plain:
        pad = plain[-1]
        if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
            plain = plain[:-pad]
    return plain.decode("utf-8", "replace").strip()


# Bitrates (kbit/s) assumed for a part whose format doesn't say.
_ASSUMED_AUDIO_KBPS = 128.0
_ASSUMED_VIDEO_KBPS = 2000.0


class _PartProgress:
    """One 0..1 progress for an episode yt-dlp downloads in parts.

    With separate audio, yt-dlp fetches the video and then the audio, each
    reporting its own 0..100%. Parts are weighted by bitrate (all share the
    episode's length, so that tracks their size), and the result only grows:
    HLS byte estimates wobble as fragments arrive.
    """

    def __init__(self, parts: Callable[[], list[dict[str, Any]]]) -> None:
        self._parts = parts  # read once downloading starts, after format selection
        self._seen: list[str] = []  # part names in the order they started
        self._value = 0.0

    def update(self, status: dict[str, Any]) -> float:
        parts = self._parts()
        weights = [_part_weight(part) for part in parts] or [1.0]
        index = self._index(status, parts)
        if index >= len(weights):
            index = len(weights) - 1
        done = sum(weights[:index]) + weights[index] * _fraction(status)
        # 1.0 is for when the whole episode, merged, is in place.
        value = min(done / sum(weights), 0.999)
        self._value = max(self._value, value)
        return self._value

    def _index(self, status: dict[str, Any], parts: list[dict[str, Any]]) -> int:
        format_id = (status.get("info_dict") or {}).get("format_id")
        ids = [part.get("format_id") for part in parts]
        if format_id is not None and format_id in ids:
            return ids.index(format_id)
        # Unknown format: count the files started so far.
        name = str(status.get("filename") or status.get("tmpfilename") or "")
        if name not in self._seen:
            self._seen.append(name)
        return self._seen.index(name)


def _part_weight(part: dict[str, Any]) -> float:
    rate = part.get("tbr") or (part.get("vbr") or 0) + (part.get("abr") or 0)
    if rate:
        return float(rate)
    audio_only = part.get("vcodec") == "none"
    return _ASSUMED_AUDIO_KBPS if audio_only else _ASSUMED_VIDEO_KBPS


def _fraction(status: dict[str, Any]) -> float:
    """How far into its own part a yt-dlp progress report is, 0..1."""
    count = status.get("fragment_count")
    if count:
        return max(0.0, min(1.0, (status.get("fragment_index") or 0) / count))
    total = status.get("total_bytes") or status.get("total_bytes_estimate")
    done = status.get("downloaded_bytes") or 0
    return max(0.0, min(1.0, done / total)) if total else 0.0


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


def _player_config(embed: str) -> dict[str, Any] | None:
    """Read ``window.NP_CONFIG = {...}`` without tripping over ``}`` in strings."""
    marker = re.search(r"NP_CONFIG\s*=\s*", embed)
    if not marker:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(embed[marker.end():].lstrip())
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
# Where the helper is defined, not merely mentioned (``if(window.NP_GATE)``).
_GATE_HELPER = re.compile(
    r"""function\s+NP_GATE\b|\bNP_GATE\b(?:["']\s*\])?\s*=(?!=)"""
)
_GATE_CHECK = re.compile(r"\[([0-7])\]\s*>>>\s*(\d+)\s*\)?\s*===?\s*0")
_GATE_BASE = re.compile(r"toString\((\d+)\)")
# The site asks for 12 bits (a few thousand hashes). Each extra bit doubles the
# work; 20 bits take seconds, so anything harder is refused, not attempted.
_GATE_MAX_BITS = 20
_GATE_TIMEOUT = 30.0  # seconds


def _to_base(value: int, base: int) -> str:
    """``value.toString(base)`` as JavaScript writes it, for bases 2 to 36."""
    result = ""
    while value:
        value, remainder = divmod(value, base)
        result = _DIGITS[remainder] + result
    return result or "0"


def _sha256_words(text: str) -> list[int]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [int.from_bytes(digest[i : i + 4], "big") for i in range(0, 32, 4)]


def _gate_salt(code: str) -> str:
    match = re.search(r"String\.fromCharCode\(([\d,\s]+)\)", code)
    if match:
        values = [int(value) for value in re.findall(r"\d+", match.group(1))]
        return "".join(chr(value) for value in values if 0 <= value <= 0x10FFFF)
    match = re.search(r"""_torn\s*=\s*(?:"([^"]*)"|'([^']*)')""", code)
    return (match.group(1) or match.group(2) or "") if match else ""


def _solve_gate(prefix: str, word: int, bits: int, base: int) -> str:
    """The first counter whose hash has ``bits`` leading zeros in ``word``."""
    if not 1 <= bits <= _GATE_MAX_BITS:
        raise RuntimeError(f"Unsupported player gate difficulty ({bits} bits)")
    shift = 32 - bits
    deadline = time.monotonic() + _GATE_TIMEOUT
    for counter in itertools.count():
        candidate = _to_base(counter, base)
        if _sha256_words(prefix + candidate)[word] >> shift == 0:
            return candidate
        if counter % 4096 == 4095 and time.monotonic() > deadline:
            break
    raise RuntimeError("Solving the player gate took too long")


def _gate_proof(gate: dict[str, Any], embed: str) -> str:
    """Solve the player's proof-of-work gate; ``&p=<proof>`` unlocks its URLs.

    Newer NP players carry ``gate: {n, b}``. The inline ``NP_GATE`` helper
    hashes ``n:<salt>:<counter in base 36>`` until the top 12 bits of one word
    are zero; without that helper the player falls back to ``n:<counter>``
    with ``b`` leading zero bits.

    Raises ``RuntimeError`` when the helper is there but can't be read: a
    guessed proof would only surface later, as a stream that won't open.
    """
    nonce = str(gate["n"])
    helper = _GATE_HELPER.search(embed)
    if helper:
        code = embed[helper.start() : helper.start() + 4000]
        salt = _gate_salt(code)
        check = _GATE_CHECK.search(code)
        base_match = _GATE_BASE.search(code)
        base = int(base_match.group(1)) if base_match else 0
        if not salt or not check or not 2 <= base <= 36:
            raise RuntimeError("The player gate has changed and can't be solved")
        word, shift = int(check.group(1)), int(check.group(2))
        return _solve_gate(f"{nonce}:{salt}:", word, 32 - shift, base)
    try:
        bits = int(gate.get("b") or 12)
    except (TypeError, ValueError):
        bits = 12
    return _solve_gate(f"{nonce}:", 0, bits, 10)


def _apply_gate(config: dict[str, Any], embed: str) -> None:
    """Append the solved gate proof to the NP config's source and subtitle URLs."""
    gate = config.get("gate")
    if not isinstance(gate, dict) or not gate.get("n"):
        return
    suffix = f"&p={_gate_proof(gate, embed)}"
    for source in config.get("sources") or []:
        if isinstance(source, dict) and isinstance(source.get("master"), str):
            source["master"] += suffix
    for subtitle in config.get("subtitles") or []:
        if isinstance(subtitle, dict) and isinstance(subtitle.get("url"), str):
            subtitle["url"] += suffix


def _open_player_source(
    embed: str, embed_url: str
) -> tuple[str, list[Subtitle]] | None:
    """Resolve the older ``openPlayer``/``source2.php`` player layout."""
    call = re.search(r"openPlayer\(\s*(['\"])(.*?)\1", embed, re.S)
    if not call:
        return None

    token = call.group(2)
    source_url = "{}?{}".format(
        urllib.parse.urljoin(embed_url, "source2.php"),
        urllib.parse.urlencode({"v": token}),
    )
    try:
        payload = json.loads(_http(source_url, headers={"referer": embed_url}))
    except (ValueError, OSError):
        return None
    if not isinstance(payload, dict):
        return None

    subtitles = find_subtitles(payload, source_url)
    for entry in payload.get("playlist") or []:
        for source in entry.get("sources") or []:
            file_url = source.get("file")
            if file_url:
                return file_url.replace("m.php", "master.m3u8"), subtitles
    return None


def _open_player_master(embed: str, embed_url: str) -> str | None:
    """The master playlist of the older ``openPlayer`` player layout."""
    source = _open_player_source(embed, embed_url)
    return source[0] if source else None


class DiziwatchConnector(SeriesConnector):
    name = "diziwatch"

    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        # Subtitles found while resolving a stream, kept only until ``stream``
        # or a download takes them, so the cache is small and bounded.
        self._resolved_subtitles: dict[str, list[Subtitle]] = {}
        self._subtitles_lock = threading.Lock()

    def _remember_subtitles(self, page_url: str, subtitles: list[Subtitle]) -> None:
        with self._subtitles_lock:
            if len(self._resolved_subtitles) >= 32:
                self._resolved_subtitles.pop(next(iter(self._resolved_subtitles)))
            self._resolved_subtitles[page_url] = list(subtitles)

    def _take_subtitles(self, page_url: str) -> list[Subtitle]:
        with self._subtitles_lock:
            return self._resolved_subtitles.pop(page_url, [])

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

        if query.startswith(("http://", "https://")):
            return [self._series_from_page(_absolute(query))]

        series = self._search_catalog(query, limit)
        if not series:
            # The catalog search can miss titles that only exist as an
            # alternative name; the legacy search endpoint knows those.
            return self._search_api(query, limit)
        return series

    def _search_catalog(self, query: str, limit: int) -> list[Series]:
        """Search through ``findSeries``: uncapped and paginated."""
        series: list[Series] = []
        seen: set[str] = set()
        page = 1
        try:
            while len(series) < limit:
                body = _find(query, page=page)
                for item in _rows_series(body.get("result")):
                    if item.id not in seen:
                        seen.add(item.id)
                        series.append(item)
                pagination = body.get("pagination") or {}
                if not pagination.get("hasMore"):
                    break
                page += 1
        except Exception:  # noqa: BLE001 - the legacy search is the fallback
            return []
        return series[:limit]

    def _search_api(self, query: str, limit: int) -> list[Series]:
        result = _api(SEARCH_ACTION, [query])
        entries = result if isinstance(result, list) else []
        series: list[Series] = []
        for entry in entries:
            if not entry:
                continue
            if str(entry.get("used_type") or "").lower() != "series":
                continue
            slug = entry.get("used_slug")
            if not slug:
                continue
            series.append(
                Series(
                    id=_absolute(slug),
                    title=(
                        entry.get("object_name")
                        or entry.get("object_name_alternative")
                        or entry.get("used_slug")
                    ),
                    year=entry.get("object_release_year"),
                    poster=_image_url(entry.get("object_poster_url")),
                    description=entry.get("object_categories") or None,
                    released=_release_date(entry.get("object_release_date")),
                )
            )
            if len(series) >= limit:
                break
        return series

    # ----------------------------------------------------------------- catalog
    def browse(
        self,
        page: int = 1,
        page_size: int = 100,
        *,
        kind: str = "",
        genre: str = "",
        country: str = "",
        year: int | None = None,
        query: str = "",
        min_imdb: int = -1,
        sort: str = "date_desc",
    ) -> CatalogPage:
        """One page of the full catalog, newest first, with totals (see _find_params).

        ``kind`` is a :data:`CATALOG_KINDS` key ("" for everything),
        ``genre`` and ``country`` ids from :meth:`catalog_filters` and
        ``year`` an exact release year.
        """
        if kind and kind not in _CONTENT_TYPES:
            raise ValueError(f"Unknown kind: {kind}")
        body = _find(
            query,
            page=page,
            page_size=page_size,
            year=-1 if year is None else year,
            year_end=-1 if year is None else year,
            min_imdb=min_imdb,
            country=country,
            category=genre,
            sort=sort,
            content_type=_CONTENT_TYPES.get(kind, 0),
        )
        pagination = body.get("pagination") or {}
        return CatalogPage(
            series=_rows_series(body.get("result")),
            page=page,
            total=int(pagination.get("total") or 0),
            has_more=bool(pagination.get("hasMore")),
        )

    def catalog_filters(self) -> CatalogFilters:
        """Kinds, plus the archive page's genres and countries (A-Z) and year range."""
        data = _flight_data(_http(ARCHIVE_URL))
        first = _archive_year(data, "yearMin") or FIRST_YEAR
        last = _archive_year(data, "yearMax") or date.today().year
        return CatalogFilters(
            kinds=[FilterOption(key, label) for key, label, _type in CATALOG_KINDS],
            genres=_archive_options(data, "genres"),
            countries=_archive_options(data, "countries"),
            years=list(range(last, first - 1, -1)),
        )

    def browse_all(
        self,
        on_page: Callable[[CatalogPage], bool | None],
        *,
        page_size: int = 100,
        cancel: threading.Event | None = None,
        **filters: Any,
    ) -> None:
        """Walk the whole catalog, handing ``on_page`` each ``CatalogPage``.

        ``on_page`` runs on the caller's thread; returning ``False`` stops the
        walk early (a GUI closing or changing its mind). ``cancel`` aborts the
        next page fetch.
        """
        page = 1
        while cancel is None or not cancel.is_set():
            result = self.browse(page=page, page_size=page_size, **filters)
            if not result.series:
                return
            if on_page(result) is False:
                return
            if not result.has_more:
                return
            page += 1

    def _series_from_page(self, url: str) -> Series:
        data = _flight_data(_http(url))
        title = data.find('"mjSeries":')
        name = _flight_value(data, "mjSeries") if title >= 0 else url
        return Series(id=url, title=name.strip() or url)

    # ----------------------------------------------------------------- details
    def details(self, series: Series) -> Series:
        """Fill the synopsis, year, poster, type and country from the series page.

        The release date only comes from the search API, so a show opened
        some other way (Yeni bölümler, a pasted URL) is looked up there.
        """
        data = _flight_data(_http(series.id))
        page = None
        # ``"slots"`` also names the ad-slot block; the mj* keys are the show.
        for marker in ('"mjOverview"', '"mjPoster"', '"mjTitle"'):
            page = _page_data(data, marker)
            if page is not None:
                break
        if page is None:
            return series
        slots = page.get("slots") or {}

        year = series.year
        raw_year = slots.get("mjYear")
        if raw_year:
            match = re.search(r"\d{4}", str(raw_year))
            if match:
                year = int(match.group())
        title = str(page.get("title") or slots.get("mjTitle") or series.title).strip()
        genres = [
            str(genre.get("label") or "").strip()
            for genre in slots.get("mjGenres") or []
            if isinstance(genre, dict)
        ]
        country = _slot_text(slots.get("mjCountry"))
        flag = _slot_text(slots.get("mjFlag"))
        return Series(
            id=series.id,
            title=title,
            year=year,
            poster=_image_url(slots.get("mjPoster")) or series.poster,
            description=slots.get("mjOverview") or series.description,
            kind=_series_kind(genres, country),
            released=series.released or self._release_date_of(series.id, title),
            country=country,
            flag=flag if flag and _FLAG.match(flag) else None,
            genres=_genre_names(genres) or list(series.genres),
        )

    def _release_date_of(self, url: str, title: str) -> date | None:
        try:
            body = _find(title)
        except Exception:  # noqa: BLE001 - the date is a nicety
            return None
        for entry in body.get("result") or []:
            if (
                isinstance(entry, dict)
                and _absolute(str(entry.get("used_slug") or "")) == url
            ):
                return _release_date(entry.get("release_date"))
        return None

    # ---------------------------------------------------------------- episodes
    def episodes(self, series: Series) -> list[Episode]:
        data = _flight_data(_http(series.id))
        try:
            seasons = _flight_value(data, "seasons")
        except KeyError as exc:
            raise RuntimeError("No seasons found on this page") from exc

        episodes: list[Episode] = []
        for season in seasons or []:
            number = int(season.get("no") or 1)
            for entry in season.get("episodes") or []:
                href = entry.get("href")
                if not href:
                    continue
                episodes.append(
                    Episode(
                        id=str(entry.get("id") or href),
                        series_id=series.id,
                        series_title=series.title,
                        season=number,
                        episode=int(entry.get("n") or len(episodes) + 1),
                        title=entry.get("title") or None,
                        url=_absolute(href),
                    )
                )
        return episodes

    # ------------------------------------------------------------ new episodes
    def new_episodes(self, limit: int = 24) -> list[NewEpisode]:
        """The site's latest anime and series episodes, newest first."""
        pages = run_batch(_http, (EPISODES_URL, SERIES_EPISODES_URL), 2, "diziwatch-new")
        entries: dict[str, dict[str, Any]] = {}
        for html in pages:
            page = _page_data(_flight_data(html), '"view"')
            if page is None:
                continue
            for day in page.get("days") or []:
                for entry in day.get("items") or []:
                    href = entry.get("href")
                    if href:
                        entries.setdefault(str(entry.get("id") or href), entry)

        ordered = sorted(entries.values(), key=_episode_time, reverse=True)
        episodes = map(self._new_episode, ordered[:limit])
        return [item for item in episodes if item is not None]

    def _new_episode(self, entry: dict[str, Any]) -> NewEpisode | None:
        raw_href = str(entry.get("href") or "").strip()
        title = str(entry.get("t") or "").strip()
        if not raw_href or not title:
            return None
        href = _absolute(raw_href)
        season, number = _episode_numbers(href)
        series = Series(
            id=_series_url(href),
            title=title,
            poster=_image_url(entry.get("img") or entry.get("wide")),
        )
        episode = Episode(
            id=href,  # matches Episode.url, so the GUI can select it
            series_id=series.id,
            series_title=series.title,
            season=season,
            episode=number,
            url=href,
        )
        return NewEpisode(
            series=series,
            episode=episode,
            added=str(entry.get("when") or "").strip() or None,
        )

    # ---------------------------------------------------------------- images
    def fetch_image(self, url: str) -> bytes:
        return super().fetch_image(_image_url(url) or url)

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
            "diziwatch",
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
        page_url = episode.url or episode.id
        Path(item.dest).parent.mkdir(parents=True, exist_ok=True)

        try:
            master_url = self.resolve_stream(page_url)
        except DownloadCancelled:
            return None
        except Exception as exc:  # noqa: BLE001 - reported per episode
            return DownloadResult(episode.id, error=str(exc) or exc.__class__.__name__)
        stream = Stream(
            master_url,
            {"Referer": _origin(master_url)},
            subtitles=self._take_subtitles(page_url),
        )

        # The download goes through the player's proxy, so it gets what the
        # player gets: cleaned playlists, unwrapped segments, and the
        # subtitle tracks the master playlist names, from one fetch of it.
        proxy = StreamProxy()
        try:
            return self._download_stream(item, proxy, proxy.url_for(stream), on_progress, cancel)
        finally:
            proxy.close()

    def _download_stream(
        self,
        item: DownloadItem,
        proxy: StreamProxy,
        entry: str,
        on_progress: ProgressCallback,
        cancel: threading.Event,
    ) -> DownloadResult | None:
        episode = item.episode
        dest = Path(item.dest)
        audio_language = self.settings.audio_language if self.settings else ""
        subtitle_language = self.settings.subtitle_language if self.settings else ""

        has_ffmpeg = shutil.which("ffmpeg") is not None
        audio = AudioChoice(audio_language, "bv*+ba/b") if has_ffmpeg else None
        tracker = _PartProgress(audio.parts if audio is not None else list)

        def progress_hook(status: dict[str, Any]) -> None:
            if cancel.is_set():
                raise DownloadCancelled()
            if status.get("status") == "downloading":
                on_progress(
                    episode.id,
                    tracker.update(status),
                    _format_speed(status.get("speed")),
                    _format_eta(status.get("eta")),
                )

        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "ignoreerrors": False,
            "noplaylist": True,
            "outtmpl": str(dest.with_suffix("")) + ".%(ext)s",
            # The proxy is on this machine; a system-wide one mustn't get in between.
            "proxy": "",
            "progress_hooks": [progress_hook],
        }
        if audio is not None:
            options["format"] = audio
            options["merge_output_format"] = dest.suffix.lstrip(".") or "mkv"
        else:
            options["format"] = "b"

        try:
            from yt_dlp import YoutubeDL

            with YoutubeDL(options) as ydl:
                if audio is not None:
                    audio.ydl = ydl
                info = ydl.extract_info(entry, download=True)
        except DownloadCancelled:
            return None
        except Exception as exc:  # noqa: BLE001 - reported per episode
            if cancel.is_set():
                return None
            return DownloadResult(episode.id, error=str(exc) or exc.__class__.__name__)

        if cancel.is_set():
            return None

        path = None
        downloads = (info or {}).get("requested_downloads") or []
        if downloads:
            filepath = downloads[0].get("filepath")
            path = Path(filepath) if filepath else None
        if path is None and info and info.get("filepath"):
            path = Path(info["filepath"])
        if path is None or not path.exists():
            return DownloadResult(
                episode.id, error="yt-dlp finished but no file was written"
            )

        if has_ffmpeg:
            keep_one_audio(path, audio_language)
        _save_subtitle(proxy, entry, path, subtitle_language)
        on_progress(episode.id, 1.0, "", "")
        return DownloadResult(episode.id, path=path)

    # ----------------------------------------------------------------- player
    def stream(self, episode: Episode) -> Stream:
        """Return the provider's HLS master playlist for a player to open."""
        page_url = episode.url or episode.id
        master_url = self.resolve_stream(page_url)
        return Stream(
            master_url,
            {"Referer": _origin(master_url)},
            subtitles=self._take_subtitles(page_url),
        )

    def resolve_stream(self, page_url: str) -> str:
        """Turn an episode page URL into the provider's HLS master playlist."""
        return self._resolve_stream(page_url)[0]

    def _resolve_stream(self, page_url: str) -> tuple[str, list[Subtitle]]:
        page = _http(page_url)
        player = _flight_value(_flight_data(page), "player")
        enc = player.get("enc")
        key = player.get("k")
        if not enc or not key:
            copyright_info = player.get("copyright")
            if isinstance(copyright_info, dict) and copyright_info.get("text"):
                raise RuntimeError(str(copyright_info["text"]))
            raise RuntimeError("No playable source for this episode")

        iframe_url = _absolute(_decrypt_iframe(enc, key))
        embed = _http(iframe_url, headers={"referer": f"{BASE_URL}/"})

        config = _player_config(embed)
        if config is not None:
            _apply_gate(config, embed)
            subtitles = find_subtitles(config, iframe_url)
            sources = [s for s in config.get("sources") or [] if s.get("master")]
            if sources:
                master = sources[0]["master"]
                self._remember_subtitles(page_url, subtitles)
                return master, subtitles
        else:
            subtitles = []

        source = _open_player_source(embed, iframe_url)
        if source:
            master, player_subtitles = source
            subtitles = subtitles or player_subtitles
            self._remember_subtitles(page_url, subtitles)
            return master, subtitles

        if config is None and "openPlayer" not in embed:
            raise RuntimeError("Player configuration not found")
        raise RuntimeError("No stream source for this episode")
