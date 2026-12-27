from __future__ import annotations

import base64
import functools
import hashlib
import json
import shutil
import subprocess
import threading
from datetime import date
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yt_dlp

from series_dl.connectors import diziwatch
from series_dl.connectors.diziwatch import DiziwatchConnector
from series_dl.models import CatalogPage, DownloadItem, Episode, Series, Settings, Stream, Subtitle

DATA = Path(__file__).parent / "data"
needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="needs ffmpeg and ffprobe",
)


def flight(*payloads: object) -> str:
    return "".join(
        f"<script>self.__next_f.push({json.dumps([1, json.dumps(payload)])})</script>"
        for payload in payloads
    )


def make_enc(url: str, password: str) -> dict[str, str]:
    from yt_dlp.aes import aes_cbc_encrypt_bytes

    salt = bytes(range(32))
    iv = bytes(range(16))
    key = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 999, dklen=32)
    data = url.encode()
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    ciphertext = aes_cbc_encrypt_bytes(data, key, iv)
    return {
        "salt": salt.hex(),
        "iv": iv.hex(),
        "ciphertext": base64.b64encode(ciphertext).decode(),
    }


def find_body(rows: list[dict], *, total: int | None = None, has_more: bool = False) -> dict:
    """A ``findSeries`` response body; total mirrors len(rows) unless given."""
    return {
        "ok": True,
        "result": rows,
        "pagination": {"currentPage": 1, "hasMore": has_more, "pageSize": 100, "total": total},
    }


def find_row(slug: str = "dizi/one", **extra: object) -> dict:
    row = {
        "original_title": "One",
        "culture_title": "Bir",
        "imdb_point": 7.5,
        "imdb_id": "tt1",
        "release_year": 2020,
        "release_date": "2020-06-01T00:00:00",
        "poster_url": "https://img/1.jpg",
        "used_slug": slug,
    }
    row.update(extra)
    return row


def test_find_series_results_map_to_series(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    rows = [
        find_row(),
        {"used_type": "Series", "used_slug": "dizi/no-title"},  # culture_title fallback
        {"no": "slug"},
        None,
    ]
    calls: list[tuple[tuple, dict]] = []

    def fake_find(*a, **kw):
        calls.append((a, kw))
        return find_body(rows)

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    results = DiziwatchConnector(settings).search("one")

    assert results == [
        Series(
            id="https://diziwatch.app/dizi/one",
            title="One",
            year=2020,
            poster="https://img/1.jpg",
            released=date(2020, 6, 1),
            rating=7.5,
        ),
        Series(id="https://diziwatch.app/dizi/no-title", title="dizi/no-title"),
    ]
    assert calls[0][0][0] == "one"  # the query goes in the params, not the URL


def test_search_respects_the_limit_within_one_page(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    calls: list[dict] = []

    def fake_find(*args, **kwargs):
        calls.append(kwargs)
        return find_body([find_row(str(n)) for n in range(5)])

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    results = DiziwatchConnector(settings).search("one", limit=2)

    assert len(results) == 2
    assert len(calls) == 1  # hasMore False: no second page


def test_search_walks_pages_until_the_limit(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    calls: list[dict] = []

    def fake_find(*args, **kwargs):
        calls.append(kwargs)
        if kwargs["page"] == 1:
            return find_body([find_row("dizi/one"), find_row("dizi/two")], total=4, has_more=True)
        return find_body([find_row("dizi/three"), find_row("dizi/four")], total=4)

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    results = DiziwatchConnector(settings).search("one", limit=3)

    assert [s.id for s in results] == [
        "https://diziwatch.app/dizi/one",
        "https://diziwatch.app/dizi/two",
        "https://diziwatch.app/dizi/three",
    ]
    assert len(calls) == 2
    assert calls[0]["page"] == 1 and calls[1]["page"] == 2


def test_search_falls_back_to_search_content_on_a_find_error(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    rows = [
        {
            "used_type": "Series",
            "used_slug": "dizi/one",
            "object_name": "One",
            "object_release_year": 2020,
            "object_poster_url": "https://img/1.jpg",
            "object_categories": "Dram",
        },
        {"used_type": "Cast", "used_slug": "oyuncu/x", "object_name": "X"},
        {
            "used_type": "Series",
            "used_slug": "dizi/two",
            "object_name": "Two",
            "object_release_year": 2021,
        },
    ]

    def boom(*args, **kwargs):
        raise RuntimeError("kapalı")

    monkeypatch.setattr(diziwatch, "_find", boom)
    monkeypatch.setattr(diziwatch, "_api", lambda action, params: rows)

    results = DiziwatchConnector(settings).search("q", limit=1)

    assert results == [
        Series(
            id="https://diziwatch.app/dizi/one",
            title="One",
            year=2020,
            poster="https://img/1.jpg",
            description="Dram",
        )
    ]


def test_search_falls_back_when_the_catalog_search_is_empty(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """Alternative titles (object_alternative_name) are only searchable through
    the legacy search endpoint; findSeries can return nothing for them."""
    monkeypatch.setattr(diziwatch, "_find", lambda *a, **kw: find_body([], total=0))
    monkeypatch.setattr(
        diziwatch,
        "_api",
        lambda action, params: [
            {
                "used_type": "Series",
                "used_slug": "dizi/original",
                "object_name": "Original",
                "object_name_alternative": "Yerli Adı",
                "object_release_year": 2019,
            }
        ],
    )

    results = DiziwatchConnector(settings).search("yerli")

    assert results == [
        Series(id="https://diziwatch.app/dizi/original", title="Original", year=2019)
    ]


def test_search_empty_query(settings: Settings) -> None:
    assert DiziwatchConnector(settings).search("   ") == []


def test_browse_maps_the_catalog_page(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    captured: list[list] = []

    def fake_find(query: str, **kwargs: object) -> dict:
        captured.append(list(kwargs.get("params") or []))  # type: ignore[arg-type]
        return find_body([find_row("dizi/two"), find_row("dizi/one")], total=5034, has_more=True)

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    page = DiziwatchConnector(settings).browse(
        page=2, min_imdb=7, year=2026, country="29", sort="imdb_desc"
    )

    assert page.total == 5034
    assert page.has_more is True
    assert [s.id for s in page.series] == [
        "https://diziwatch.app/dizi/two",
        "https://diziwatch.app/dizi/one",
    ]


def test_find_params_put_the_year_range_in_its_slots() -> None:
    params = diziwatch._find_params("x", year=2020, year_end=2021, content_type=3)

    assert params[0] == 2020
    assert params[1] == 2021
    assert params[10] == "x"
    assert params[11] == 3


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({}, {"year": -1, "year_end": -1, "country": "", "content_type": 0}),
        (
            {"kind": "anime", "country": "12", "year": 2024},
            {"year": 2024, "year_end": 2024, "country": "12", "content_type": 3},
        ),
        ({"kind": "dizi"}, {"content_type": 1}),
        ({"genre": "4"}, {"category": "4", "content_type": 0}),
        ({"kind": "asya"}, {"content_type": 2}),
    ],
)
def test_browse_turns_filters_into_find_series_slots(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, filters: dict, expected: dict
) -> None:
    """A year is exact (first and last year), a kind is a content type, none is all."""
    seen: list[dict] = []

    def fake_find(query: str, **kwargs: object) -> dict:
        seen.append(kwargs)
        return find_body([])

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    DiziwatchConnector(settings).browse(page=3, page_size=60, **filters)

    assert seen[0]["page"] == 3
    assert seen[0]["page_size"] == 60
    for key, value in expected.items():
        assert seen[0][key] == value


def test_browse_rejects_an_unknown_kind(settings: Settings) -> None:
    with pytest.raises(ValueError):
        DiziwatchConnector(settings).browse(kind="film")


def archive_html(countries: list[dict] | None = None) -> str:
    """The parts of /dizi-arsivi's flight payload the filters come from."""
    return flight(
        {
            "lock": {"cats": [], "countries": [], "year": None},
            "filters": {"cats": [], "countries": [], "yearStart": None},
            "genres": [{"id": 15, "name": "Aile"}, {"id": 4, "name": "Komedi"}],
            "countries": countries
            if countries is not None
            else [{"id": 13, "name": "Almanya"}, {"id": 12, "name": " Japonya "}, {"id": 9}],
            "yearMin": 2020,
            "yearMax": 2023,
        }
    )


def test_catalog_filters_read_the_archive_page(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    urls: list[str] = []

    def fake_http(url: str, **_kwargs: object) -> str:
        urls.append(url)
        return archive_html()

    monkeypatch.setattr(diziwatch, "_http", fake_http)

    filters = DiziwatchConnector(settings).catalog_filters()

    assert urls == [diziwatch.ARCHIVE_URL]
    assert [(o.value, o.label) for o in filters.kinds] == [
        ("dizi", "Yabancı diziler"),
        ("asya", "Asya dizileri"),
        ("anime", "Anime"),
    ]
    # The empty selected-filter lists are skipped; nameless entries too.
    assert [(o.value, o.label) for o in filters.countries] == [("13", "Almanya"), ("12", "Japonya")]
    assert [(o.value, o.label) for o in filters.genres] == [("15", "Aile"), ("4", "Komedi")]
    assert filters.years == [2023, 2022, 2021, 2020]


def test_catalog_rows_carry_their_genres(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    rows = [find_row("dizi/a", categories="Suç, Komedi,,Suç"), find_row("dizi/b", categories=None)]
    monkeypatch.setattr(diziwatch, "_find", lambda *a, **kw: find_body(rows))

    page = DiziwatchConnector(settings).browse()

    assert [s.genres for s in page.series] == [["Suç", "Komedi"], []]


def test_catalog_filters_without_a_country_list_or_years(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setattr(diziwatch, "_http", lambda *a, **kw: flight({"title": "Dizi Arşivi"}))

    filters = DiziwatchConnector(settings).catalog_filters()

    assert filters.countries == []
    assert filters.genres == []
    assert filters.years[0] == date.today().year
    assert filters.years[-1] == diziwatch.FIRST_YEAR


def test_browse_all_walks_pages(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    pages: list[CatalogPage] = []

    def fake_find(*args, **kwargs):
        if kwargs["page"] <= 2:
            return find_body([find_row(f"dizi/p{kwargs['page']}")], total=2, has_more=kwargs["page"] == 1)
        raise AssertionError("should not ask for page 3")

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    DiziwatchConnector(settings).browse_all(pages.append, year=2020)

    assert [p.page for p in pages] == [1, 2]
    assert all(p.total == 2 for p in pages)


def test_browse_all_stops_when_the_callback_says_stop(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    def fake_find(*args, **kwargs):
        return find_body([find_row()], total=2, has_more=True)

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    seen: list[CatalogPage] = []
    DiziwatchConnector(settings).browse_all(lambda page: seen.append(page) or False)

    assert len(seen) == 1


def test_browse_all_stops_on_cancel(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    def fake_find(*args, **kwargs):
        raise AssertionError("cancel was set; nothing should be fetched")

    monkeypatch.setattr(diziwatch, "_find", fake_find)

    cancel = threading.Event()
    cancel.set()
    DiziwatchConnector(settings).browse_all(lambda page: None, cancel=cancel)


def test_release_date_of_uses_find_series(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    rows = [find_row("dizi/other", release_date=None), find_row("dizi/one")]
    monkeypatch.setattr(diziwatch, "_find", lambda *a, **kw: find_body(rows))

    connector = DiziwatchConnector(settings)
    assert connector._release_date_of("https://diziwatch.app/dizi/one", "One") == date(2020, 6, 1)
    assert connector._release_date_of("https://diziwatch.app/dizi/missing", "One") is None


def test_amp_image_urls_use_the_origin() -> None:
    assert (
        diziwatch._image_url(
            "https://images-macellan-online.cdn.ampproject.org/i/s/images.macellan.online"
            "/images/tv/poster/f/f/100/b47b8ee77885p78a1162b07a5.jpg"
        )
        == "https://images.macellan.online/images/tv/poster/f/f/100/"
        "b47b8ee77885p78a1162b07a5.jpg"
    )
    # Older cache layout, without the /s/ segment.
    assert (
        diziwatch._image_url(
            "https://images-macellan-online.cdn.ampproject.org/i/images.macellan.online/x.jpg"
        )
        == "https://images.macellan.online/x.jpg"
    )
    assert diziwatch._image_url("https://img/1.jpg") == "https://img/1.jpg"
    assert diziwatch._image_url("") is None
    assert diziwatch._image_url(None) is None


def test_search_unwraps_amp_poster_urls(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    rows = [
        find_row(
            "dizi/rent-a-girlfriend",
            original_title="Rent-a-Girlfriend",
            **{"poster_url": "https://images-macellan-online.cdn.ampproject.org/i/s/"
            "images.macellan.online/images/tv/poster/f/f/100/x.jpg"},
        )
    ]
    monkeypatch.setattr(diziwatch, "_find", lambda *a, **kw: find_body(rows))

    results = DiziwatchConnector(settings).search("rent")

    assert results[0].poster == "https://images.macellan.online/images/tv/poster/f/f/100/x.jpg"


def test_search_url_reads_series_name(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    html = flight({"slots": {"mjSeries": "Test Show"}})
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: html)

    result = DiziwatchConnector(settings).search("https://diziwatch.app/dizi/test-show")

    assert result == [Series(id="https://diziwatch.app/dizi/test-show", title="Test Show")]


def test_episodes_parses_seasons(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    seasons = [
        {
            "no": 1,
            "episodes": [
                {"id": 10, "n": 1, "title": "Pilot", "href": "/dizi/show/sezon-1/bolum-1"},
                {"id": 11, "n": 2, "title": "Second", "href": "/dizi/show/sezon-1/bolum-2"},
            ],
        },
        {
            "no": 2,
            "episodes": [
                {"id": 20, "n": 1, "title": "Return", "href": "/dizi/show/sezon-2/bolum-1"},
            ],
        },
    ]
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight({"seasons": seasons}))

    series = Series(id="https://diziwatch.app/dizi/show", title="Show")
    episodes = DiziwatchConnector(settings).episodes(series)

    assert [(e.id, e.season, e.episode, e.title) for e in episodes] == [
        ("10", 1, 1, "Pilot"),
        ("11", 1, 2, "Second"),
        ("20", 2, 1, "Return"),
    ]
    assert episodes[0].url == "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
    assert all(e.series_title == "Show" for e in episodes)


def test_details_reads_synopsis_year_and_poster(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    page = {
        "data": {
            "id": 6370,
            "title": "Rent-a-Girlfriend",
            "slots": {
                "mjTitle": "Rent-a-Girlfriend",
                "mjYear": "2020",
                "mjOverview": "Kiralık kız arkadaş.",
                "mjPoster": (
                    "https://images-macellan-online.cdn.ampproject.org/i/s/"
                    "images.macellan.online/images/tv/poster/384/576/85/x.jpg"
                ),
            },
        }
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight(page))

    series = Series(id="https://diziwatch.app/dizi/rent-a-girlfriend", title="RAG")
    detailed = DiziwatchConnector(settings).details(series)

    assert detailed == Series(
        id=series.id,
        title="Rent-a-Girlfriend",
        year=2020,
        poster="https://images.macellan.online/images/tv/poster/384/576/85/x.jpg",
        description="Kiralık kız arkadaş.",
        kind="Dizi",
    )


def test_details_reads_type_and_country(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    page = {
        "data": {
            "title": "Tetsuryo!",
            "slots": {
                "mjOverview": "Misaki yolculuğa çıkar.",
                "mjYear": "2026",
                "mjFlag": "🇯🇵 ",
                "mjCountry": "Japonya",
                "mjGenres": [
                    {"label": "Komedi", "href": "/komedi"},
                    {"label": "Animasyon", "href": "/animasyon"},
                ],
            },
        }
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight(page))
    monkeypatch.setattr(diziwatch, "_api", lambda action, params: [])

    detailed = DiziwatchConnector(settings).details(Series(id="x", title="T"))

    assert detailed.kind == "Anime"
    assert detailed.country == "Japonya"
    assert detailed.flag == "🇯🇵"
    assert detailed.released is None
    assert detailed.genres == ["Komedi", "Animasyon"]


def test_details_keep_the_row_genres_when_the_page_has_none(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    page = {"data": {"title": "T", "slots": {"mjOverview": "Bir dizi."}}}
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight(page))
    monkeypatch.setattr(diziwatch, "_find", lambda *a, **kw: find_body([]))

    detailed = DiziwatchConnector(settings).details(Series(id="x", title="T", genres=["Dram"]))

    assert detailed.genres == ["Dram"]


def test_details_without_country_or_a_real_flag(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    page = {
        "data": {
            "slots": {
                "mjOverview": "Bir dizi.",
                "mjCountry": "–",
                "mjFlag": "XX",
                "mjGenres": [{"label": "Animasyon"}],
            }
        }
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight(page))
    monkeypatch.setattr(diziwatch, "_api", lambda action, params: [])

    detailed = DiziwatchConnector(settings).details(Series(id="x", title="T"))

    assert detailed.kind == "Animasyon"
    assert detailed.country is None
    assert detailed.flag is None


def test_search_reads_the_release_date(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    rows = [
        find_row("dizi/one-piece", original_title="One Piece", release_date="2023-08-31T00:00:00"),
        find_row("dizi/naruto", original_title="Naruto", release_year=2002, release_date=None),
    ]
    monkeypatch.setattr(diziwatch, "_find", lambda *a, **kw: find_body(rows))

    found = DiziwatchConnector(settings).search("one")

    assert [s.released for s in found] == [date(2023, 8, 31), None]


def test_details_keeps_the_search_date_or_looks_it_up(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    page = {"data": {"title": "One Piece", "slots": {"mjOverview": "Korsanlar."}}}
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight(page))
    lookups: list[str] = []

    def find(query, **kwargs):
        lookups.append(query)
        return find_body(
            [
                find_row("dizi/one-piece-1"),
                find_row("dizi/one-piece"),
            ]
        )

    monkeypatch.setattr(diziwatch, "_find", find)
    connector = DiziwatchConnector(settings)
    url = "https://diziwatch.app/dizi/one-piece"

    searched = Series(id=url, title="One Piece", released=date(2023, 8, 31))
    assert connector.details(searched).released == date(2023, 8, 31)
    assert lookups == []  # already known from search

    # Opened from Yeni bölümler: no date yet, so the API is asked by title.
    assert connector.details(Series(id=url, title="?")).released == date(2020, 6, 1)
    assert lookups == ["One Piece"]


def test_details_without_page_data_keeps_search_data(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight({"window": 1}))

    series = Series(id="https://diziwatch.app/dizi/show", title="Show", description="Dram")
    assert DiziwatchConnector(settings).details(series) is series


def _episode_page(*days: dict) -> str:
    return flight({"data": {"view": "Bolumler", "days": list(days)}})


def test_new_episodes_merges_anime_and_series_newest_first(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    anime = _episode_page(
        {
            "items": [
                {
                    "id": "e1",
                    "t": "Anime A",
                    "href": "/dizi/anime-a/sezon-2/bolum-5",
                    "img": "https://file.macellan.online/a.jpg",
                    "when": "1 saat önce",
                    "_t": 300,
                }
            ]
        }
    )
    series = _episode_page(
        {
            "items": [
                {
                    "id": "e2",
                    "t": "Show B",
                    "href": "/dizi/show-b/sezon-1/bolum-3",
                    "img": "https://file.macellan.online/b.jpg",
                    "when": "2 saat önce",
                    "_t": 200,
                },
                {
                    "id": "e3",
                    "t": "Show C",
                    "href": "/dizi/show-c/sezon-4/bolum-1",
                    "wide": "https://file.macellan.online/c-wide.jpg",
                    "when": "3 saat önce",
                    "_t": 100,
                },
            ]
        }
    )
    pages = {diziwatch.EPISODES_URL: anime, diziwatch.SERIES_EPISODES_URL: series}
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: pages[url])

    items = DiziwatchConnector(settings).new_episodes()

    assert [item.episode.id for item in items] == [
        "https://diziwatch.app/dizi/anime-a/sezon-2/bolum-5",
        "https://diziwatch.app/dizi/show-b/sezon-1/bolum-3",
        "https://diziwatch.app/dizi/show-c/sezon-4/bolum-1",
    ]
    assert [
        (item.series.id, item.series.title, item.series.poster, item.added)
        for item in items
    ] == [
        (
            "https://diziwatch.app/dizi/anime-a",
            "Anime A",
            "https://file.macellan.online/a.jpg",
            "1 saat önce",
        ),
        (
            "https://diziwatch.app/dizi/show-b",
            "Show B",
            "https://file.macellan.online/b.jpg",
            "2 saat önce",
        ),
        (
            "https://diziwatch.app/dizi/show-c",
            "Show C",
            "https://file.macellan.online/c-wide.jpg",
            "3 saat önce",
        ),
    ]
    assert [(item.episode.season, item.episode.episode) for item in items] == [
        (2, 5),
        (1, 3),
        (4, 1),
    ]


def test_new_episodes_dedupes_and_honours_the_limit(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    shared = {
        "id": "e1",
        "t": "Show",
        "href": "/dizi/show/sezon-1/bolum-1",
        "img": "https://file.macellan.online/s.jpg",
        "_t": 10,
    }
    another = {
        "id": "e2",
        "t": "Other",
        "href": "/dizi/other/sezon-1/bolum-2",
        "img": "https://file.macellan.online/o.jpg",
        "_t": 20,
    }
    pages = {
        diziwatch.EPISODES_URL: _episode_page({"items": [shared]}),
        diziwatch.SERIES_EPISODES_URL: _episode_page({"items": [another, shared]}),
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: pages[url])

    items = DiziwatchConnector(settings).new_episodes(limit=1)

    assert [item.episode.id for item in items] == [
        "https://diziwatch.app/dizi/other/sezon-1/bolum-2"
    ]


def test_new_episodes_empty_when_pages_have_no_list(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: flight({"window": 1}))

    assert DiziwatchConnector(settings).new_episodes() == []


def test_decrypt_iframe_round_trip() -> None:
    enc = make_enc("https://four.example/iframe.php?v=abc", "secret")
    assert diziwatch._decrypt_iframe(enc, "secret") == "https://four.example/iframe.php?v=abc"


def test_resolve_stream(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    enc = make_enc("//four.example/iframe.php?v=abc", "secret")
    page = flight({"player": {"enc": enc, "k": "secret"}})
    embed = '<script>window.NP_CONFIG = {"sources":[{"master":"https://cdn/master.m3u8"}]};</script>'
    responses = {
        "https://diziwatch.app/dizi/show/sezon-1/bolum-1": page,
        "https://four.example/iframe.php?v=abc": embed,
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: responses[url])

    assert (
        DiziwatchConnector(settings).resolve_stream(
            "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
        )
        == "https://cdn/master.m3u8"
    )


def test_resolve_stream_np_config_with_braces_in_string(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    enc = make_enc("//four.example/iframe.php?v=abc", "secret")
    page = flight({"player": {"enc": enc, "k": "secret"}})
    config = {"title": "Show }; subtitle", "sources": [{"master": "https://cdn/master.m3u8"}]}
    embed = f"<script>window.NP_CONFIG = {json.dumps(config)};</script>"
    responses = {
        "https://diziwatch.app/dizi/show/sezon-1/bolum-1": page,
        "https://four.example/iframe.php?v=abc": embed,
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: responses[url])

    assert (
        DiziwatchConnector(settings).resolve_stream(
            "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
        )
        == "https://cdn/master.m3u8"
    )


def test_resolve_stream_open_player_layout(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    enc = make_enc("//four.example/iframe.php?v=abc", "secret")
    page = flight({"player": {"enc": enc, "k": "secret"}})
    embed = "<script>window.openPlayer('token', '', '');</script>"
    source = json.dumps(
        {
            "playlist": [
                {
                    "sources": [
                        {"file": "https://four.example/m.php?v=stream"},
                        {"file": "https://four.example/m.php?v=backup"},
                    ]
                }
            ]
        }
    )
    responses = {
        "https://diziwatch.app/dizi/show/sezon-1/bolum-1": page,
        "https://four.example/iframe.php?v=abc": embed,
        "https://four.example/source2.php?v=token": source,
    }
    requested: list[str] = []

    def fake_http(url: str, **kwargs) -> str:
        requested.append(url)
        return responses[url]

    monkeypatch.setattr(diziwatch, "_http", fake_http)

    assert (
        DiziwatchConnector(settings).resolve_stream(
            "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
        )
        == "https://four.example/master.m3u8?v=stream"
    )
    assert requested[-1] == "https://four.example/source2.php?v=token"


def test_resolve_stream_missing_config(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    enc = make_enc("//four.example/iframe.php?v=abc", "secret")
    page = flight({"player": {"enc": enc, "k": "secret"}})
    responses = {
        "https://diziwatch.app/dizi/show/sezon-1/bolum-1": page,
        "https://four.example/iframe.php?v=abc": "<html>nothing here</html>",
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: responses[url])

    with pytest.raises(RuntimeError, match="Player configuration not found"):
        DiziwatchConnector(settings).resolve_stream(
            "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
        )


def test_stream_returns_master_and_its_origin_as_referer(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    connector = DiziwatchConnector(settings)
    monkeypatch.setattr(
        connector, "resolve_stream", lambda url: "https://cdn.example/master.m3u8"
    )
    episode = Episode(
        id="e1",
        series_title="Show",
        season=1,
        episode=1,
        url="https://diziwatch.app/dizi/show/sezon-1/bolum-1",
    )

    assert connector.stream(episode) == Stream(
        "https://cdn.example/master.m3u8", {"Referer": "https://cdn.example/"}
    )
    assert connector.can_stream() is True


def test_stream_falls_back_to_episode_id(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    connector = DiziwatchConnector(settings)
    requested: list[str] = []
    monkeypatch.setattr(
        connector,
        "resolve_stream",
        lambda url: requested.append(url) or "https://cdn.example/master.m3u8",
    )
    episode = Episode(id="https://diziwatch.app/e1", series_title="Show", season=1, episode=1)

    connector.stream(episode)

    assert requested == ["https://diziwatch.app/e1"]


def test_stream_finds_subtitles_in_the_player_config(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    enc = make_enc("//four.example/iframe.php?v=abc", "secret")
    page = flight({"player": {"enc": enc, "k": "secret"}})
    config = {
        "sources": [{"master": "https://cdn/master.m3u8"}],
        "subtitles": [
            {"label": "Türkçe", "lang": "tr", "forced": False, "url": "/nsub.php?v=tr"},
            {"label": "İngilizce Forced", "lang": "en", "forced": True, "url": "/nsub.php?v=en"},
        ],
    }
    embed = f"<script>window.NP_CONFIG = {json.dumps(config, ensure_ascii=False)};</script>"
    episode_url = "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
    responses = {
        episode_url: page,
        "https://four.example/iframe.php?v=abc": embed,
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: responses[url])
    episode = Episode(
        id="e1", series_title="Show", season=1, episode=1, url=episode_url
    )

    stream = DiziwatchConnector(settings).stream(episode)

    assert stream.url == "https://cdn/master.m3u8"
    assert [(s.url, s.language, s.label) for s in stream.subtitles] == [
        ("https://four.example/nsub.php?v=tr", "tr", "Türkçe"),
        ("https://four.example/nsub.php?v=en", "en", "İngilizce Forced"),
    ]


def test_stream_failure_is_raised(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    connector = DiziwatchConnector(settings)

    def boom(url: str) -> str:
        raise RuntimeError("no source")

    monkeypatch.setattr(connector, "resolve_stream", boom)
    episode = Episode(id="e1", series_title="Show", season=1, episode=1)

    with pytest.raises(RuntimeError, match="no source"):
        connector.stream(episode)


class FakeYDL:
    calls: list[tuple[str, dict]] = []

    def __init__(self, options: dict) -> None:
        self.options = options

    def __enter__(self) -> "FakeYDL":
        return self

    def __exit__(self, *exc) -> None:
        return None

    def extract_info(self, url: str, download: bool = False) -> dict:
        FakeYDL.calls.append((url, self.options))
        for hook in self.options["progress_hooks"]:
            hook(
                {
                    "status": "downloading",
                    "downloaded_bytes": 50,
                    "total_bytes": 100,
                    "speed": 1024 * 1024,
                    "eta": 3,
                }
            )
        path = Path(self.options["outtmpl"].replace("%(ext)s", "mp4"))
        path.write_bytes(b"video")
        return {"requested_downloads": [{"filepath": str(path)}]}


@pytest.fixture
def fake_ydl(monkeypatch: pytest.MonkeyPatch) -> type[FakeYDL]:
    FakeYDL.calls = []
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    return FakeYDL


def _item(tmp_path: Path) -> DownloadItem:
    episode = Episode(
        id="e1",
        series_title="Show",
        season=1,
        episode=1,
        url="https://diziwatch.app/dizi/show/sezon-1/bolum-1",
    )
    return DownloadItem(episode=episode, dest=tmp_path / "out" / "Show - S01E01.mkv")


def test_download_success(
    fake_ydl: type[FakeYDL],
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    tmp_path: Path,
) -> None:
    connector = DiziwatchConnector(settings)
    monkeypatch.setattr(connector, "resolve_stream", lambda url: "https://cdn/master.m3u8")
    monkeypatch.setattr(diziwatch, "_save_subtitle", lambda *args: None)
    progress: list[tuple] = []

    results = connector.download(
        [_item(tmp_path)], lambda *args: progress.append(args), threading.Event()
    )

    assert results[0].ok
    assert results[0].path == tmp_path / "out" / "Show - S01E01.mp4"
    # Through the player's proxy, which fetches the master playlist itself.
    url = fake_ydl.calls[0][0]
    assert url.startswith("http://127.0.0.1:") and "https%3A%2F%2Fcdn%2Fmaster.m3u8" in url
    assert ("e1", 0.5, "1.0MiB/s", "00:03") in progress
    assert ("e1", 1.0, "", "") in progress


def test_download_resolve_failure(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    connector = DiziwatchConnector(settings)

    def boom(url: str) -> str:
        raise RuntimeError("no source")

    monkeypatch.setattr(connector, "resolve_stream", boom)

    results = connector.download([_item(tmp_path)], lambda *a: None, threading.Event())

    assert not results[0].ok
    assert "no source" in results[0].error


def test_download_cancelled_returns_nothing(settings: Settings, tmp_path: Path) -> None:
    cancel = threading.Event()
    cancel.set()
    results = DiziwatchConnector(settings).download([_item(tmp_path)], lambda *a: None, cancel)
    assert results == []


def test_download_cancel_mid_progress(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    tmp_path: Path,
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

    connector = DiziwatchConnector(settings)
    monkeypatch.setattr(connector, "resolve_stream", lambda url: "https://cdn/master.m3u8")
    monkeypatch.setattr(yt_dlp, "YoutubeDL", CancelOnSecondHook)

    results = connector.download([_item(tmp_path)], on_progress, cancel)
    assert results == []


# ------------------------------------------------- real downloads, local HLS
class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def served():
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=DATA))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def audio_streams(path: Path) -> list[dict]:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=sample_rate:stream_tags=language", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(probe.stdout)["streams"]


def download_from(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, url: str
) -> Path:
    connector = DiziwatchConnector(settings)
    monkeypatch.setattr(connector, "resolve_stream", lambda page: url)
    [result] = connector.download([_item(tmp_path)], lambda *a: None, threading.Event())
    assert result.ok, result.error
    return result.path


@needs_ffmpeg
def test_download_keeps_the_preferred_audio_and_subtitle(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, served: str
) -> None:
    # Japanese audio and Turkish subtitles by default; the master playlist
    # lists English first for both, and names the others without a LANGUAGE.
    path = download_from(monkeypatch, settings, tmp_path, f"{served}/multi-hls/master.m3u8")

    assert [s["sample_rate"] for s in audio_streams(path)] == ["48000"]  # ja.ts
    sidecars = sorted(p.name for p in path.parent.glob("*.srt"))
    assert sidecars == ["Show - S01E01.tr.srt"]
    text = (path.parent / sidecars[0]).read_text(encoding="utf-8")
    assert "00:00:00,100 --> 00:00:01,000" in text and "Merhaba dünya" in text


@needs_ffmpeg
def test_download_follows_changed_language_settings(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, served: str
) -> None:
    settings.audio_language = "en"
    settings.subtitle_language = "en"
    path = download_from(monkeypatch, settings, tmp_path, f"{served}/multi-hls/master.m3u8")

    assert [s["sample_rate"] for s in audio_streams(path)] == ["22050"]  # en.ts
    assert sorted(p.name for p in path.parent.glob("*.srt")) == ["Show - S01E01.en.srt"]


@needs_ffmpeg
def test_download_without_subtitles_when_turned_off(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, served: str
) -> None:
    settings.subtitle_language = ""
    path = download_from(monkeypatch, settings, tmp_path, f"{served}/multi-hls/master.m3u8")
    assert list(path.parent.glob("*.srt")) == []


@needs_ffmpeg
def test_download_takes_a_lone_subtitle_in_any_language(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, served: str
) -> None:
    settings.subtitle_language = "en"  # the stream only has Turkish
    path = download_from(monkeypatch, settings, tmp_path, f"{served}/hls/master-subs.m3u8")
    assert sorted(p.name for p in path.parent.glob("*.srt")) == ["Show - S01E01.tr.srt"]


@needs_ffmpeg
def test_download_saves_a_subtitle_file_the_player_config_lists(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, served: str
) -> None:
    connector = DiziwatchConnector(settings)

    def resolve(page_url: str) -> str:
        # As NP_CONFIG lists them: a forced English track and the Turkish one.
        connector._remember_subtitles(page_url, [
            Subtitle(f"{served}/multi-hls/en.vtt", "en", "İngilizce Forced"),
            Subtitle(f"{served}/hls/tr.vtt", "tr", "Türkçe"),
        ])
        return f"{served}/hls/master.m3u8"

    monkeypatch.setattr(connector, "resolve_stream", resolve)
    [result] = connector.download([_item(tmp_path)], lambda *a: None, threading.Event())
    assert result.ok, result.error
    sidecar = result.path.with_name("Show - S01E01.tr.srt")
    assert "Merhaba dünya" in sidecar.read_text(encoding="utf-8")
    assert sorted(p.name for p in result.path.parent.glob("*.srt")) == [sidecar.name]


@needs_ffmpeg
def test_download_of_a_stream_carrying_two_audio_tracks_keeps_one(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, served: str
) -> None:
    path = download_from(monkeypatch, settings, tmp_path, f"{served}/dual-hls/media.m3u8")
    assert len(audio_streams(path)) == 1


@needs_ffmpeg
def test_download_progress_runs_once_across_video_and_audio(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, served: str
) -> None:
    # yt-dlp fetches the video and the chosen audio rendition one after the
    # other, each reporting 0..100%; the episode's bar must not start over.
    connector = DiziwatchConnector(settings)
    monkeypatch.setattr(
        connector, "resolve_stream", lambda page: f"{served}/multi-hls/master.m3u8"
    )
    progress: list[float] = []
    [result] = connector.download(
        [_item(tmp_path)], lambda _id, value, *_: progress.append(value), threading.Event()
    )
    assert result.ok, result.error
    assert progress and progress[-1] == 1.0
    assert progress == sorted(progress), progress


NP_GATE_SCRIPT = (
    "window.NP_GATE=function(_wc,_igf){var _torn=String.fromCharCode("
    "111,50,79,121,106,54,69,119,71,80);for(var _vq=0;_vq<1e8;_vq++){"
    "var _lcd=_vq.toString(36);if((_igf(_wc+':'+_torn+':'+_lcd)[3]>>>20)===0)"
    "return _lcd;}return \"\";};"
)


def test_resolve_stream_appends_the_player_gate_proof_to_sources_and_subtitles(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    enc = make_enc("//four.example/iframe.php?v=abc", "secret")
    page = flight({"player": {"enc": enc, "k": "secret"}})
    config = {
        "gate": {"n": "test123", "b": 12},
        "sources": [{"master": "https://cdn/master.m3u8"}],
        "subtitles": [
            {"label": "Türkçe", "lang": "tr", "url": "https://four.example/nsub.php?v=tr"}
        ],
    }
    embed = (
        f"<script>{NP_GATE_SCRIPT}\n"
        f"window.NP_CONFIG = {json.dumps(config, ensure_ascii=False)};</script>"
    )
    episode_url = "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
    responses = {
        episode_url: page,
        "https://four.example/iframe.php?v=abc": embed,
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: responses[url])
    episode = Episode(id="e1", series_title="Show", season=1, episode=1, url=episode_url)

    stream = DiziwatchConnector(settings).stream(episode)

    assert stream.url == "https://cdn/master.m3u8&p=35v"
    assert [s.url for s in stream.subtitles] == [
        "https://four.example/nsub.php?v=tr&p=35v"
    ]


def test_resolve_stream_falls_back_to_the_gate_bits_without_np_gate(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    enc = make_enc("//four.example/iframe.php?v=abc", "secret")
    page = flight({"player": {"enc": enc, "k": "secret"}})
    config = {
        "gate": {"n": "abc", "b": 8},
        "sources": [{"master": "https://cdn/master.m3u8"}],
    }
    embed = f"<script>window.NP_CONFIG = {json.dumps(config)};</script>"
    responses = {
        "https://diziwatch.app/dizi/show/sezon-1/bolum-1": page,
        "https://four.example/iframe.php?v=abc": embed,
    }
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: responses[url])

    assert (
        DiziwatchConnector(settings).resolve_stream(
            "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
        )
        == "https://cdn/master.m3u8&p=181"
    )


def test_resolve_stream_reports_a_copyright_removal(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    page = flight(
        {
            "player": {
                "enc": None,
                "k": None,
                "sources": [],
                "copyright": {"text": "Telif nedeniyle bu içerik kaldırılmıştır."},
            }
        }
    )
    monkeypatch.setattr(diziwatch, "_http", lambda url, **kwargs: page)

    with pytest.raises(RuntimeError, match="Telif nedeniyle"):
        DiziwatchConnector(settings).resolve_stream(
            "https://diziwatch.app/dizi/show/sezon-1/bolum-1"
        )


def test_gate_proof_finds_the_helper_after_an_earlier_mention() -> None:
    gate = {"n": "test123", "b": 12}
    embed = "if(window.NP_GATE){start();}" + " " * 5000 + NP_GATE_SCRIPT

    assert diziwatch._gate_proof(gate, embed) == "35v"


@pytest.mark.parametrize(
    "script",
    [
        NP_GATE_SCRIPT.replace(
            "_torn=String.fromCharCode(111,50,79,121,106,54,69,119,71,80)",
            "_salt='o2Oyj6EwGP'",
        ),
        NP_GATE_SCRIPT.replace("[3]>>>20)===0", "[3]&4095)===0"),
        NP_GATE_SCRIPT.replace("toString(36)", "toString()"),
    ],
    ids=["salt", "check", "base"],
)
def test_gate_proof_rejects_a_helper_it_cannot_read(script: str) -> None:
    assert script != NP_GATE_SCRIPT

    with pytest.raises(RuntimeError, match="gate has changed"):
        diziwatch._gate_proof({"n": "test123", "b": 12}, script)


@pytest.mark.parametrize("bits", ["0", -1, 21, 32, 40])
def test_gate_proof_refuses_an_unreasonable_difficulty(
    monkeypatch: pytest.MonkeyPatch, bits: object
) -> None:
    def no_hashing(text: str) -> list[int]:
        raise AssertionError("should be refused before hashing")

    monkeypatch.setattr(diziwatch, "_sha256_words", no_hashing)

    with pytest.raises(RuntimeError, match="difficulty"):
        diziwatch._gate_proof({"n": "abc", "b": bits}, "")


def test_gate_proof_refuses_an_unreasonable_helper_difficulty() -> None:
    script = NP_GATE_SCRIPT.replace(">>>20", ">>>0")

    with pytest.raises(RuntimeError, match="difficulty"):
        diziwatch._gate_proof({"n": "test123", "b": 12}, script)


def test_gate_proof_gives_up_after_the_time_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diziwatch, "_GATE_TIMEOUT", 0.0)
    monkeypatch.setattr(diziwatch, "_sha256_words", lambda text: [0xFFFFFFFF] * 8)

    with pytest.raises(RuntimeError, match="too long"):
        diziwatch._gate_proof({"n": "abc", "b": 12}, "")
