"""Favoriler: shows saved from their page, kept across launches, as a poster grid."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt

from conftest import FakeConnector
from series_dl.config import favorites_path, load_favorites, save_favorites
from series_dl.gui.window import (
    FAVORITES_EMPTY,
    FAVORITES_GRID,
    PAGE_DISCOVER,
    PAGE_FAVORITES,
    PAGE_SHOW,
    MainWindow,
)
from series_dl.models import Series, Settings


class DetailConnector(FakeConnector):
    """Search finds a bare show; details fill in the poster and genres."""

    def details(self, series: Series) -> Series:
        return Series(
            id=series.id,
            title=series.title,
            year=series.year,
            poster="https://img/s1.png",
            genres=["Dram"],
            released=date(2020, 3, 1),
        )


def make_window(qtbot, settings: Settings, config_file: Path, connector=None) -> MainWindow:
    window = MainWindow(
        settings=settings,
        connector=connector or FakeConnector(settings),
        config_file=config_file,
    )
    qtbot.addWidget(window)
    window.show()
    return window


def open_show(qtbot, window: MainWindow) -> None:
    window.search_input.setText("test")
    qtbot.keyClick(window.search_input, Qt.Key.Key_Return)
    # The search's own result: a show opened earlier can already be on screen.
    qtbot.waitUntil(lambda: window.series_model.rowCount() == 1)
    qtbot.waitUntil(lambda: window.pages.currentIndex() == PAGE_SHOW)
    qtbot.waitUntil(lambda: window.episode_model.rowCount() == 2)


def test_favorites_round_trip(tmp_path: Path) -> None:
    target = tmp_path / "favorites.json"
    shows = [
        Series(id="a", title="A", released=date(2021, 5, 4), genres=["Dram"], flag="🇹🇷"),
        Series(id="b", title="B", year=2019, poster="https://img/b.png"),
    ]
    save_favorites(shows, target)
    assert load_favorites(target) == shows


def test_favorites_file_sits_next_to_the_config(config_file: Path) -> None:
    assert favorites_path(config_file) == config_file.with_name("favorites.json")


def test_corrupt_or_odd_favorites_load_what_they_can(tmp_path: Path) -> None:
    target = tmp_path / "favorites.json"
    assert load_favorites(target) == []  # missing
    target.write_text("{not json", encoding="utf-8")
    assert load_favorites(target) == []
    target.write_text(
        json.dumps(
            {
                "series": [
                    {"id": "a", "title": "A", "unknown": 1},
                    {"title": "no id"},
                    {"id": "a", "title": "duplicate"},
                    {"id": "b", "title": "B", "released": "not a date"},
                    "junk",
                ]
            }
        ),
        encoding="utf-8",
    )
    assert load_favorites(target) == [Series(id="a", title="A")]


def test_empty_favorites_page_explains_how_to_add(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    qtbot.mouseClick(window.nav_favorites, Qt.MouseButton.LeftButton)
    assert window.pages.currentIndex() == PAGE_FAVORITES
    assert window.nav_favorites.isChecked()
    assert window.favorites_stack.currentIndex() == FAVORITES_EMPTY
    assert window.favorites_summary.isHidden()


def test_heart_adds_the_show_and_it_survives_a_restart(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    assert not window.favorite_button.isChecked()
    assert window.favorite_button.text() == "Favorilere ekle"

    qtbot.mouseClick(window.favorite_button, Qt.MouseButton.LeftButton)
    assert window.favorite_button.isChecked()
    assert window.favorite_button.text() == "Favorilerde"
    assert [s.id for s in window.favorites] == ["s1"]
    assert window.favorites_model.rowCount() == 1
    assert window.favorites_stack.currentIndex() == FAVORITES_GRID
    assert window.favorites_summary.text() == "1 dizi"
    assert window.last_notification == ("Test Show favorilere eklendi", "information")
    assert [s.id for s in load_favorites(favorites_path(config_file))] == ["s1"]

    reopened = make_window(qtbot, settings, config_file)
    assert [s.title for s in reopened.favorites] == ["Test Show"]
    assert reopened.favorites_model.rowCount() == 1


def test_heart_again_removes_the_show(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.toggle_favorite()
    window.toggle_favorite()
    assert window.favorites == []
    assert not window.favorite_button.isChecked()
    assert window.favorites_stack.currentIndex() == FAVORITES_EMPTY
    assert load_favorites(favorites_path(config_file)) == []


def test_ctrl_b_toggles_only_on_a_show_page(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    window._favorite_shortcut()  # Keşfet: nothing open
    assert window.favorites == []
    open_show(qtbot, window)
    window._favorite_shortcut()
    assert [s.id for s in window.favorites] == ["s1"]


def test_newest_favorite_comes_first(qtbot, settings, config_file) -> None:
    save_favorites([Series(id="old", title="Old")], favorites_path(config_file))
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.toggle_favorite()
    assert [s.id for s in window.favorites] == ["s1", "old"]


def test_opening_a_favorite_comes_back_to_favoriler(qtbot, settings, config_file) -> None:
    save_favorites([Series(id="s1", title="Test Show")], favorites_path(config_file))
    window = make_window(qtbot, settings, config_file)
    window._nav_clicked(PAGE_FAVORITES)
    window._favorite_clicked(window.favorites_model.index(0))
    assert window.pages.currentIndex() == PAGE_SHOW
    assert window.nav_favorites.isChecked()
    assert window.back_button.text() == "Favoriler"
    assert window.favorite_button.isChecked()

    # Another section and back: Favoriler remembers the open show.
    window._nav_clicked(PAGE_DISCOVER)
    assert window.pages.currentIndex() == PAGE_DISCOVER
    window._nav_clicked(PAGE_FAVORITES)
    assert window.pages.currentIndex() == PAGE_SHOW

    window.go_back()
    assert window.pages.currentIndex() == PAGE_FAVORITES


def test_show_opened_elsewhere_releases_favoriler(qtbot, settings, config_file) -> None:
    save_favorites([Series(id="s1", title="Test Show")], favorites_path(config_file))
    window = make_window(qtbot, settings, config_file)
    window._nav_clicked(PAGE_FAVORITES)
    window._favorite_clicked(window.favorites_model.index(0))
    open_show(qtbot, window)  # same show, now from Keşfet
    assert window.nav_discover.isChecked()
    window._nav_clicked(PAGE_FAVORITES)
    assert window.pages.currentIndex() == PAGE_FAVORITES


def test_delete_key_removes_the_current_favorite(qtbot, settings, config_file) -> None:
    save_favorites(
        [Series(id="a", title="A"), Series(id="b", title="B")], favorites_path(config_file)
    )
    window = make_window(qtbot, settings, config_file)
    window._nav_clicked(PAGE_FAVORITES)
    window.favorites_view.setCurrentIndex(window.favorites_model.index(1))
    qtbot.keyClick(window.favorites_view, Qt.Key.Key_Delete)
    assert [s.id for s in window.favorites] == ["a"]
    assert window.last_notification == ("B favorilerden çıkarıldı", "information")


def test_details_refresh_a_saved_favorite(qtbot, settings, config_file) -> None:
    save_favorites([Series(id="s1", title="Test Show")], favorites_path(config_file))
    window = make_window(qtbot, settings, config_file, DetailConnector(settings))
    open_show(qtbot, window)
    qtbot.waitUntil(lambda: window.favorites[0].poster == "https://img/s1.png")
    saved = load_favorites(favorites_path(config_file))
    assert saved[0].genres == ["Dram"]
    assert saved[0].released == date(2020, 3, 1)


def test_favorites_nav_follows_catalog_in_the_sidebar(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    layout = window.sidebar.layout()
    widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
    expected = [window.nav_catalog, window.nav_favorites, window.nav_downloads]
    assert [w for w in widgets if w in expected] == expected
    assert window.nav_favorites.toolTip() == "Ctrl+3"
    assert window.nav_downloads.toolTip() == "Ctrl+4"
    assert window.nav_settings.toolTip() == "Ctrl+5"
