"""Tüm diziler: the whole catalog as a poster grid, filtered by type, country and year."""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt

from conftest import FakeConnector
from series_dl.gui import window as window_module
from series_dl.gui.window import (
    CATALOG_GRID,
    CATALOG_MESSAGE,
    PAGE_CATALOG,
    PAGE_DISCOVER,
    PAGE_SHOW,
    MainWindow,
    _thousands,
)
from series_dl.models import CatalogFilters, CatalogPage, FilterOption, Series, Settings

KINDS = [FilterOption("dizi", "Yabancı diziler"), FilterOption("anime", "Anime")]
GENRES = [FilterOption("9", "Aksiyon"), FilterOption("4", "Komedi")]
COUNTRIES = [FilterOption("13", "Almanya"), FilterOption("12", "Japonya")]
YEARS = [2026, 2025, 2024]


class CatalogConnector(FakeConnector):
    """A browsable catalog of ``total`` shows, ``per_page`` at a time."""

    def __init__(self, settings: Settings | None = None, total: int = 5, per_page: int = 2) -> None:
        super().__init__(settings)
        self.total = total
        self.per_page = per_page
        self.browsed: list[dict] = []
        self.filter_calls = 0
        self.fail_browse = False
        self.fail_filters = False
        self._lock = threading.Lock()

    def catalog_filters(self) -> CatalogFilters:
        with self._lock:
            self.filter_calls += 1
        if self.fail_filters:
            raise RuntimeError("no filters")
        return CatalogFilters(
            kinds=list(KINDS), genres=list(GENRES), countries=list(COUNTRIES), years=list(YEARS)
        )

    def browse(
        self, page=1, page_size=100, *, kind="", genre="", country="", year=None
    ) -> CatalogPage:
        with self._lock:
            self.browsed.append(
                {
                    "page": page,
                    "page_size": page_size,
                    "kind": kind,
                    "genre": genre,
                    "country": country,
                    "year": year,
                }
            )
        if self.fail_browse:
            raise RuntimeError("offline")
        # Filtering to Japan narrows the catalog to one show.
        total = 1 if country == "12" else self.total
        start = (page - 1) * self.per_page
        rows = [
            Series(id=f"c{number}", title=f"Show {number}", year=2024, genres=["Komedi", "Dram"])
            for number in range(start, min(total, start + self.per_page))
        ]
        return CatalogPage(series=rows, page=page, total=total, has_more=start + len(rows) < total)


def make_window(qtbot, settings: Settings, config_file: Path, connector) -> MainWindow:
    window = MainWindow(settings=settings, connector=connector, config_file=config_file)
    qtbot.addWidget(window)
    window.show()
    return window


def open_catalog(qtbot, window: MainWindow) -> None:
    qtbot.mouseClick(window.nav_catalog, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.catalog_country.has_options())
    qtbot.waitUntil(lambda: not window._catalog_loading and window.catalog_model.rowCount() > 0)


def wait_settled(qtbot, window: MainWindow, connector: CatalogConnector) -> None:
    """Until every page has loaded (each short page asks for the next)."""
    qtbot.waitUntil(lambda: not window._catalog_has_more and not window._catalog_loading)


def wait_idle(qtbot, window: MainWindow, connector: CatalogConnector) -> None:
    """Until the grid has filled the window and stopped asking for pages."""
    seen = -1

    def idle() -> bool:
        nonlocal seen
        settled = not window._catalog_loading and len(connector.browsed) == seen
        seen = len(connector.browsed)
        return settled

    qtbot.waitUntil(idle, timeout=5000)


def scroll_to_end(window: MainWindow) -> None:
    bar = window.catalog_view.verticalScrollBar()
    bar.setValue(bar.maximum())


# ----------------------------------------------------------------- sidebar
def test_sources_without_a_catalog_hide_tum_diziler(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, FakeConnector(settings))

    assert window.nav_catalog.isHidden()
    window._nav_clicked(PAGE_CATALOG)  # Ctrl+2 does nothing either
    assert window.pages.currentIndex() == PAGE_DISCOVER


def test_catalog_loads_only_when_first_opened(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings)
    window = make_window(qtbot, settings, config_file, connector)

    assert not window.nav_catalog.isHidden()
    assert connector.browsed == []
    assert connector.filter_calls == 0

    open_catalog(qtbot, window)

    assert window.pages.currentIndex() == PAGE_CATALOG
    assert window.nav_catalog.isChecked()
    assert connector.filter_calls == 1
    assert connector.browsed[0] == {
        "page": 1,
        "page_size": window_module.CATALOG_PAGE_SIZE,
        "kind": "",
        "genre": "",
        "country": "",
        "year": None,
    }


# ------------------------------------------------------------------ paging
def test_short_pages_keep_loading_until_the_grid_fills(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=5, per_page=2)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    wait_settled(qtbot, window, connector)

    assert [call["page"] for call in connector.browsed] == [1, 2, 3]
    assert [s.id for s in window.catalog_model.series] == [f"c{n}" for n in range(5)]
    assert window.catalog_summary.text() == "5 dizi"
    assert window.catalog_stack.currentIndex() == CATALOG_GRID


def test_scrolling_to_the_end_loads_the_next_page(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=200, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    wait_idle(qtbot, window, connector)
    asked = len(connector.browsed)
    assert window._catalog_has_more  # the window is full; the rest waits

    scroll_to_end(window)

    qtbot.waitUntil(lambda: len(connector.browsed) > asked)
    assert connector.browsed[-1]["page"] == asked + 1


def test_a_hidden_catalog_does_not_keep_paging(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=200, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    wait_idle(qtbot, window, connector)
    asked = len(connector.browsed)

    window.show_page(PAGE_DISCOVER)
    scroll_to_end(window)
    window._catalog_scrolled()
    qtbot.wait(100)
    assert len(connector.browsed) == asked

    window._nav_clicked(PAGE_CATALOG)  # still at the end: the next page comes
    qtbot.waitUntil(lambda: len(connector.browsed) > asked)


def test_the_summary_counts_the_whole_catalog() -> None:
    assert _thousands(7035) == "7.035"
    assert _thousands(1234567) == "1.234.567"
    assert _thousands(42) == "42"


# ----------------------------------------------------------------- filters
def test_filters_come_from_the_source(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, CatalogConnector(settings))
    open_catalog(qtbot, window)

    combo = window.catalog_country
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "Tüm ülkeler",
        "Almanya",
        "Japonya",
    ]
    years = window.catalog_year
    assert [years.itemText(i) for i in range(years.count())] == [
        "Tüm yıllar",
        "2026",
        "2025",
        "2024",
    ]
    genres = window.catalog_genre
    assert [genres.itemText(i) for i in range(genres.count())] == [
        "Tüm türler",
        "Aksiyon",
        "Komedi",
    ]
    assert window.catalog_kind.current() == ""
    assert window.catalog_reset.isHidden()


def test_choosing_filters_reloads_from_page_one(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=3, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)

    window.catalog_kind.select("anime")
    window.catalog_genre.setCurrentIndex(window.catalog_genre.findData("4"))
    window.catalog_country.setCurrentIndex(window.catalog_country.findData("12"))
    window.catalog_year.setCurrentIndex(window.catalog_year.findData(2025))
    qtbot.waitUntil(lambda: connector.browsed[-1]["year"] == 2025)
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() == 1)

    assert connector.browsed[-1] == {
        "page": 1,
        "page_size": window_module.CATALOG_PAGE_SIZE,
        "kind": "anime",
        "genre": "4",
        "country": "12",
        "year": 2025,
    }
    assert window.catalog_filter_values() == {
        "kind": "anime",
        "genre": "4",
        "country": "12",
        "year": 2025,
    }
    assert window.catalog_summary.text() == "1 dizi"
    assert not window.catalog_reset.isHidden()
    assert window.catalog_country.property("active") is True


def test_clearing_filters_shows_everything_again(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=3, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    window.catalog_country.setCurrentIndex(window.catalog_country.findData("12"))
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() == 1)

    qtbot.mouseClick(window.catalog_reset, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() == 3)

    assert connector.browsed[-1]["country"] == ""
    assert window.catalog_filter_values() == {"kind": "", "genre": "", "country": "", "year": None}
    assert window.catalog_reset.isHidden()
    assert window.catalog_country.property("active") is False


def test_choosing_the_same_type_again_does_not_reload(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=3, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    asked = len(connector.browsed)

    window.catalog_kind.select("")  # "Tümü" is already chosen

    assert len(connector.browsed) == asked
    assert window.catalog_model.rowCount() == 3


def test_a_stale_page_from_old_filters_is_dropped(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=3, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    old = window._catalog_token

    window.catalog_country.setCurrentIndex(window.catalog_country.findData("12"))
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() == 1)
    window._catalog_loaded(old, CatalogPage(series=[Series(id="x", title="Old")], total=9))

    assert [s.id for s in window.catalog_model.series] == ["c0"]


def test_nothing_matching_says_so(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=0)
    window = make_window(qtbot, settings, config_file, connector)
    qtbot.mouseClick(window.nav_catalog, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.catalog_stack.currentIndex() == CATALOG_MESSAGE)
    qtbot.waitUntil(lambda: window.catalog_country.has_options())

    assert window.catalog_message_title.text() == "Katalog boş"
    window.catalog_year.setCurrentIndex(window.catalog_year.findData(2024))
    qtbot.waitUntil(lambda: window.catalog_message_title.text() == "Bu filtrelere uyan dizi yok")
    assert window.catalog_retry.isHidden()


def test_filters_failing_still_shows_the_catalog(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings)
    connector.fail_filters = True
    window = make_window(qtbot, settings, config_file, connector)
    qtbot.mouseClick(window.nav_catalog, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() > 0)
    qtbot.waitUntil(lambda: window.last_notification is not None)

    assert window.last_notification[1] == "warning"
    assert not window.catalog_country.isEnabled()

    # The next visit asks again.
    connector.fail_filters = False
    window.show_page(PAGE_DISCOVER)
    window._nav_clicked(PAGE_CATALOG)
    qtbot.waitUntil(lambda: window.catalog_country.has_options())
    assert window.catalog_country.isEnabled()


# ----------------------------------------------------------------- failure
def test_a_failed_first_page_offers_a_retry(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=2, per_page=10)
    connector.fail_browse = True
    window = make_window(qtbot, settings, config_file, connector)
    qtbot.mouseClick(window.nav_catalog, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.catalog_stack.currentIndex() == CATALOG_MESSAGE)

    assert window.catalog_message_title.text() == "Diziler yüklenemedi"
    assert "offline" in window.catalog_message_text.text()
    assert not window.catalog_retry.isHidden()

    connector.fail_browse = False
    qtbot.mouseClick(window.catalog_retry, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() == 2)
    assert window.catalog_stack.currentIndex() == CATALOG_GRID


def test_a_failed_later_page_keeps_the_grid_and_pauses(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=200, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    wait_idle(qtbot, window, connector)
    connector.fail_browse = True
    scroll_to_end(window)
    qtbot.waitUntil(lambda: window._catalog_paused)
    asked = len(connector.browsed)

    window._catalog_scrolled()

    assert len(connector.browsed) == asked  # no retry storm while paused
    assert window.catalog_model.rowCount() >= 2
    assert window.catalog_stack.currentIndex() == CATALOG_GRID
    assert window.last_notification[1] == "error"


# -------------------------------------------------------------------- shows
def test_a_show_opened_from_the_catalog_goes_back_there(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=2, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)

    window._catalog_clicked(window.catalog_model.index(1))
    qtbot.waitUntil(lambda: window.episode_model.rowCount() == 2)

    assert window.pages.currentIndex() == PAGE_SHOW
    assert window.show_title.text() == "Show 1"
    assert window.back_button.text() == "Tüm diziler"
    assert window.nav_catalog.isChecked()

    # Keşfet is still where it was; Tüm diziler comes back to the show.
    window._nav_clicked(PAGE_DISCOVER)
    assert window.pages.currentIndex() == PAGE_DISCOVER
    window._nav_clicked(PAGE_CATALOG)
    assert window.pages.currentIndex() == PAGE_SHOW

    window.go_back()
    assert window.pages.currentIndex() == PAGE_CATALOG
    assert window.nav_catalog.isChecked()


def test_a_show_from_search_belongs_to_keşfet_again(qtbot, settings, config_file) -> None:
    connector = CatalogConnector(settings, total=2, per_page=10)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    window._catalog_clicked(window.catalog_model.index(0))

    window.search_input.setText("test")
    window._start_search()  # FakeConnector's single result opens straight away
    qtbot.waitUntil(lambda: window.show_title.text() == "Test Show")

    assert window.nav_discover.isChecked()
    assert window.back_button.text() != "Tüm diziler"
    window._nav_clicked(PAGE_CATALOG)
    assert window.pages.currentIndex() == PAGE_CATALOG


# --------------------------------------------------------------------- tags
class TaggedConnector(CatalogConnector):
    """Details add genres, as the diziwatch series page does."""

    def details(self, series: Series) -> Series:
        return Series(id=series.id, title=series.title, genres=["Aksiyon", "Komedi", " ", "Bilim"])


def tag_texts(window: MainWindow) -> list[str]:
    return [button.text() for button in window.show_tag_buttons()]


def test_a_show_lists_its_genres_as_tags(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, TaggedConnector(settings, total=2))
    open_catalog(qtbot, window)
    window._catalog_clicked(window.catalog_model.index(0))

    assert tag_texts(window) == ["Komedi", "Dram"]  # from the catalog row at once
    qtbot.waitUntil(lambda: tag_texts(window) == ["Aksiyon", "Komedi", "Bilim"])  # details
    assert not window.show_tags.isHidden()


def test_a_show_without_genres_has_no_tags(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, FakeConnector(settings))
    window.search_input.setText("test")
    window._start_search()
    qtbot.waitUntil(lambda: window.pages.currentIndex() == PAGE_SHOW)

    assert tag_texts(window) == []
    assert window.show_tags.isHidden()


def test_clicking_a_tag_shows_every_show_of_that_genre(qtbot, settings, config_file) -> None:
    connector = TaggedConnector(settings, total=2)
    window = make_window(qtbot, settings, config_file, connector)
    open_catalog(qtbot, window)
    window.catalog_country.setCurrentIndex(window.catalog_country.findData("12"))
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() == 1)
    window._catalog_clicked(window.catalog_model.index(0))
    qtbot.waitUntil(lambda: "Aksiyon" in tag_texts(window))

    qtbot.mouseClick(window.show_tag_buttons()[0], Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: connector.browsed[-1]["genre"] == "9")

    assert window.pages.currentIndex() == PAGE_CATALOG
    # The other filters are cleared: every action show, not just Japanese ones.
    assert window.catalog_filter_values() == {"kind": "", "genre": "9", "country": "", "year": None}
    assert connector.browsed[-1]["page"] == 1
    qtbot.waitUntil(lambda: window.catalog_model.rowCount() == 2)


def test_a_tag_clicked_before_the_catalog_opened_waits_for_genres(
    qtbot, settings, config_file
) -> None:
    connector = TaggedConnector(settings, total=2)
    window = make_window(qtbot, settings, config_file, connector)
    window._open_show(Series(id="s9", title="Elsewhere", genres=["Komedi"]))

    window.show_tag_buttons()[0].click()
    qtbot.waitUntil(lambda: window.catalog_genre.value() == "4")
    qtbot.waitUntil(lambda: connector.browsed and connector.browsed[-1]["genre"] == "4")

    assert window.pages.currentIndex() == PAGE_CATALOG
    assert window._pending_genre is None


def test_an_unknown_tag_opens_the_catalog_and_says_so(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, TaggedConnector(settings, total=2))
    open_catalog(qtbot, window)

    window.filter_catalog_by_genre("Bilim")

    assert window.pages.currentIndex() == PAGE_CATALOG
    assert window.catalog_genre.value() is None
    assert window.last_notification == ("“Bilim” türüne göre süzülemiyor", "warning")


def test_tags_do_nothing_without_a_catalog(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, FakeConnector(settings))
    window._open_show(Series(id="s1", title="Test Show", genres=["Komedi"]))

    tag = window.show_tag_buttons()[0]
    tag.click()

    assert window.pages.currentIndex() == PAGE_SHOW
    assert tag.toolTip() == ""
