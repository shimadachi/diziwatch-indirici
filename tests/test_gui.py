from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QColor, QImage, QPalette
from PySide6.QtWidgets import QApplication, QLabel

from conftest import BlockingConnector, FakeConnector
from series_dl.config import load_settings, queue_path, save_settings
from series_dl.gui import theme as themes
from series_dl.gui.widgets import (
    EpisodeModel,
    description_text,
    percent,
    status_text,
    strip_ansi,
)
from series_dl.gui.window import (
    DISCOVER_EMPTY,
    DISCOVER_HERO,
    DISCOVER_RESULTS,
    PAGE_DISCOVER,
    PAGE_DOWNLOADS,
    PAGE_SHOW,
    MainWindow,
)
from series_dl.models import (
    DownloadJob,
    DownloadResult,
    Episode,
    JobStatus,
    NewEpisode,
    Series,
    Settings,
)


def png_bytes(color: str = "#3070e0") -> bytes:
    image = QImage(30, 45, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data)


class PosterConnector(FakeConnector):
    """Two results with posters; counts image fetches."""

    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        self.series = [
            Series(
                id="s1",
                title="Test Show",
                year=2020,
                poster="https://img/1.png",
                description="Dram",
            ),
            Series(id="s2", title="Other Show", poster="https://img/2.png"),
        ]
        self.fetched: list[str] = []
        self._lock = threading.Lock()

    def fetch_image(self, url: str) -> bytes:
        with self._lock:
            self.fetched.append(url)
        return png_bytes()


class TwoSeasonConnector(FakeConnector):
    def episodes(self, series):
        self.calls.append(("episodes", series.id))
        return [
            Episode(id=f"{season}-{number}", series_id=series.id, series_title=series.title,
                    season=season, episode=number, title=f"Bölüm {number}")
            for season in (1, 2)
            for number in (1, 2, 3)
        ]


class NewEpisodesConnector(TwoSeasonConnector):
    """Lists one new episode: season 2, episode 3 of Test Show."""

    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        self.new_calls = 0
        self.fail_new = False

    def new_episodes(self, limit: int = 24) -> list[NewEpisode]:
        self.new_calls += 1
        if self.fail_new:
            raise RuntimeError("offline")
        series = Series(id="s1", title="Test Show", poster="https://img/1.png")
        episode = Episode(
            id="2-3", series_id="s1", series_title="Test Show", season=2, episode=3,
            title="Bölüm 3",
        )
        return [NewEpisode(series=series, episode=episode, added="Bugün")]

    def fetch_image(self, url: str) -> bytes:
        return png_bytes()


class DetailsConnector(FakeConnector):
    def details(self, series: Series) -> Series:
        return Series(
            id=series.id,
            title=series.title,
            year=series.year,
            description="Uzun bir açıklama.\n\nİkinci paragraf.",
            kind="Anime",
            released=date(2026, 10, 8),
            country="Japonya",
            flag="🇯🇵",
        )


class BrokenDetailsConnector(FakeConnector):
    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        self.series = [Series(id="s1", title="Test Show", description="Dram")]

    def details(self, series: Series) -> Series:
        raise RuntimeError("no page")


class BrokenEpisodesConnector(FakeConnector):
    def episodes(self, series):
        raise RuntimeError("site down")


class BrokenSearchConnector(FakeConnector):
    def search(self, query, limit=20):
        raise RuntimeError("offline")


class FailingConnector(FakeConnector):
    error = "\x1b[0;31mERROR:\x1b[0m " + "çok uzun bir hata mesajı " * 6

    def download(self, items, on_progress, cancel):
        self.calls.append(("download", len(items)))
        return [DownloadResult(item.episode.id, error=self.error) for item in items]


class GatedConnector(FakeConnector):
    """Downloads wait for ``gate``; ``started`` counts the ones waiting."""

    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        self.gate = threading.Event()
        self.started = 0
        self._count = threading.Lock()

    def download(self, items, on_progress, cancel):
        with self._count:
            self.started += 1
        self.gate.wait(5)
        return super().download(items, on_progress, cancel)


def make_window(qtbot, settings: Settings, config_file: Path, connector=None) -> MainWindow:
    window = MainWindow(
        settings=settings,
        connector=connector or FakeConnector(settings),
        config_file=config_file,
    )
    qtbot.addWidget(window)
    window.show()
    return window


@pytest.fixture
def window(qtbot, settings: Settings, config_file: Path) -> MainWindow:
    return make_window(qtbot, settings, config_file)


def search(qtbot, window: MainWindow, text: str = "test") -> None:
    window.search_input.setText(text)
    qtbot.keyClick(window.search_input, Qt.Key.Key_Return)


def open_show(qtbot, window: MainWindow) -> None:
    """FakeConnector has one result, which opens straight away."""
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.episode_model.rowCount() == 2)


def wait_all(qtbot, window: MainWindow, status: JobStatus) -> None:
    qtbot.waitUntil(
        lambda: window.manager.jobs and all(job.status is status for job in window.manager.jobs)
    )


# ----------------------------------------------------------------- layout
def test_window_opens_on_the_search_hero(window: MainWindow) -> None:
    assert window.pages.count() == 7  # six pages and the player
    assert window.pages.currentIndex() == PAGE_DISCOVER
    assert window.discover_stack.currentIndex() == DISCOVER_HERO
    assert window.search_input.property("compact") is False
    assert window.nav_discover.isChecked()
    assert window.download_dir.text() == str(window.settings.download_dir)
    assert window.concurrency.value() == 2
    assert window.include_title.isChecked()
    assert window.downloads_stack.currentIndex() == 1  # empty state
    assert not window.windowIcon().isNull()


def test_sidebar_status_only_shows_while_downloading(qtbot, settings, config_file) -> None:
    connector = GatedConnector(settings)
    window = make_window(qtbot, settings, config_file, connector)
    assert window.mini_status.isHidden()
    open_show(qtbot, window)
    window._download_selected()
    assert not window.mini_status.isHidden()
    assert window.mini_title.text() == "2 bölüm iniyor"
    connector.gate.set()
    wait_all(qtbot, window, JobStatus.DONE)
    qtbot.waitUntil(window.mini_status.isHidden)


def test_about_shows_only_version_and_config_path(
    window: MainWindow, config_file: Path
) -> None:
    assert window.settings_info.text() == f"Ayarlar dosyası: {config_file}"
    labels = [label.text() for label in window.pages.widget(3).findChildren(QLabel)]
    assert not any("Kaynak" in text for text in labels)
    assert not any("dizileri bulur" in text for text in labels)
    assert not any("iznin olan" in text for text in labels)


def test_bundled_fonts_are_registered(window: MainWindow) -> None:
    from PySide6.QtGui import QFontDatabase

    families = QFontDatabase.families()
    for family in (themes.DISPLAY_FAMILY, themes.HEADING_FAMILY, themes.UI_FAMILY):
        assert family in families


# ----------------------------------------------------------------- search
def test_search_shows_a_poster_grid(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, PosterConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.series_model.rowCount() == 2)
    assert window.discover_stack.currentIndex() == DISCOVER_RESULTS
    assert window.results_title.text() == "“test” için 2 dizi"
    assert window.search_input.property("compact") is True
    assert window.pages.currentIndex() == PAGE_DISCOVER


def test_single_result_opens_the_show(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    assert window.pages.currentIndex() == PAGE_SHOW
    assert window.show_title.text() == "Test Show"
    assert window.show_meta.text() == "2020"
    assert not window.show_kind.isVisibleTo(window)
    assert window.episodes_count.text() == "2 bölüm"
    assert window.download_button.text() == "2 bölümü indir"
    assert window.download_button.isEnabled()
    assert window.nav_discover.isChecked()
    assert ("search", "test") in window.connector.calls  # type: ignore[attr-defined]


def test_empty_search_warns(qtbot, window: MainWindow) -> None:
    qtbot.keyClick(window.search_input, Qt.Key.Key_Return)
    assert window.last_notification == ("Aramak için bir dizi adı yaz", "warning")
    assert window.connector.calls == []  # type: ignore[attr-defined]


def test_no_results_explains_what_to_try(qtbot, settings, config_file) -> None:
    connector = FakeConnector(settings)
    connector.series = []
    window = make_window(qtbot, settings, config_file, connector)
    search(qtbot, window, "yok")
    qtbot.waitUntil(lambda: window.discover_stack.currentIndex() == DISCOVER_EMPTY)
    assert window.empty_title.text() == "“yok” bulunamadı"
    assert "bağlantısını" in window.empty_text.text()


def test_search_failure_is_reported(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, BrokenSearchConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.discover_stack.currentIndex() == DISCOVER_EMPTY)
    assert window.empty_title.text() == "Arama yapılamadı"
    assert window.last_notification == ("Arama yapılamadı: offline", "error")


def test_stale_search_results_are_dropped(window: MainWindow) -> None:
    window._search_token = 5
    window._show_series(4, [Series(id="old", title="Old")])
    assert window.series_model.rowCount() == 0


def test_clicking_a_poster_opens_the_show_and_esc_goes_back(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, PosterConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.series_model.rowCount() == 2)

    rect = window.results.visualRect(window.series_model.index(1))
    qtbot.mouseClick(window.results.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    assert window.pages.currentIndex() == PAGE_SHOW
    assert window.show_title.text() == "Other Show"
    assert window.back_button.text() == "Sonuçlar"
    assert not window.show_meta.isVisibleTo(window)

    window.go_back()
    assert window.pages.currentIndex() == PAGE_DISCOVER
    assert window.discover_stack.currentIndex() == DISCOVER_RESULTS
    # Keşfet in the sidebar returns to the results, not the hero.
    window._nav_clicked(PAGE_DOWNLOADS)
    window._nav_clicked(PAGE_DISCOVER)
    assert window.pages.currentIndex() == PAGE_DISCOVER


def test_keşfet_returns_to_the_open_show(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    window._nav_clicked(PAGE_DOWNLOADS)
    window._nav_clicked(PAGE_DISCOVER)
    assert window.pages.currentIndex() == PAGE_SHOW


# ------------------------------------------------------------ new episodes
def test_new_episodes_stay_hidden_when_the_source_has_none(qtbot, window: MainWindow) -> None:
    qtbot.wait(50)
    assert window.new_section.isHidden()
    assert not window.hero_logo.isHidden()


def test_new_episodes_show_on_keşfet(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, NewEpisodesConnector(settings))
    qtbot.waitUntil(lambda: window.new_model.rowCount() == 1)
    assert not window.new_section.isHidden()
    assert window.hero_logo.isHidden()  # the posters get the room
    qtbot.waitUntil(lambda: "https://img/1.png" in window._posters)
    item = window.new_model.item_at(0)
    assert (item.series.title, item.episode.id, item.added) == ("Test Show", "2-3", "Bugün")


def test_clicking_a_new_episode_selects_just_that_episode(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, NewEpisodesConnector(settings))
    qtbot.waitUntil(lambda: window.new_model.rowCount() == 1)
    rect = window.new_episodes.visualRect(window.new_model.index(0))
    qtbot.mouseClick(window.new_episodes.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())

    assert window.pages.currentIndex() == PAGE_SHOW
    assert window.back_button.text() == "Keşfet"
    qtbot.waitUntil(lambda: window.episode_model.selected == {"2-3"})
    assert window.season_switch.current() == 2
    assert window.episode_model.episode_at(window.episodes.currentIndex().row()).id == "2-3"
    assert window.download_button.text() == "1 bölümü indir"

    # Opening it again from Keşfet re-selects it, without reloading the show.
    window.toggle_all()
    window.go_back()
    window._new_episode_clicked(window.new_model.index(0))
    assert window.episode_model.selected == {"2-3"}
    assert window.connector.calls.count(("episodes", "s1")) == 1  # type: ignore[attr-defined]


def test_new_episodes_failing_at_startup_is_quiet(qtbot, settings, config_file) -> None:
    connector = NewEpisodesConnector(settings)
    connector.fail_new = True
    window = make_window(qtbot, settings, config_file, connector)
    qtbot.waitUntil(window.refresh_new_button.isEnabled)
    assert window.new_section.isHidden()
    assert window.last_notification is None


def test_refresh_keeps_the_old_list_when_it_fails(qtbot, settings, config_file) -> None:
    connector = NewEpisodesConnector(settings)
    window = make_window(qtbot, settings, config_file, connector)
    qtbot.waitUntil(lambda: window.new_model.rowCount() == 1)
    connector.fail_new = True
    qtbot.mouseClick(window.refresh_new_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.last_notification is not None)
    assert connector.new_calls == 2
    assert window.last_notification == (
        "Yeni bölümler yenilenemedi; eski liste gösteriliyor",
        "error",
    )
    assert window.new_model.rowCount() == 1


def test_empty_search_and_second_keşfet_click_go_back_to_the_start(
    qtbot, settings, config_file
) -> None:
    window = make_window(qtbot, settings, config_file, PosterConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.discover_stack.currentIndex() == DISCOVER_RESULTS)
    window.search_input.clear()
    qtbot.keyClick(window.search_input, Qt.Key.Key_Return)
    assert window.discover_stack.currentIndex() == DISCOVER_HERO
    assert window.search_input.property("compact") is False

    search(qtbot, window)
    qtbot.waitUntil(lambda: window.discover_stack.currentIndex() == DISCOVER_RESULTS)
    window._nav_clicked(PAGE_DISCOVER)
    assert window.discover_stack.currentIndex() == DISCOVER_HERO
    assert window.search_input.text() == ""
    assert window.series_model.rowCount() == 0


# ------------------------------------------------------- description & poster
def test_posters_are_fetched_once_and_colour_the_show(qtbot, settings, config_file) -> None:
    connector = PosterConnector(settings)
    window = make_window(qtbot, settings, config_file, connector)
    search(qtbot, window)
    qtbot.waitUntil(lambda: len(window._posters) == 2)
    assert sorted(connector.fetched) == ["https://img/1.png", "https://img/2.png"]

    window._open_series(0)
    assert window.poster_view.has_poster
    assert window.hero.image is not None
    default = window.palette_.color("accent")
    assert window.show_accent.name() != default.name()
    # The blue poster sets a blue accent.
    assert 190 <= window.show_accent.hslHue() <= 240

    window.go_back()
    window._open_series(1)
    window.go_back()
    window._open_series(0)
    assert sorted(connector.fetched) == ["https://img/1.png", "https://img/2.png"]


def test_series_without_poster_uses_the_default_accent(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    assert not window.poster_view.has_poster
    assert window.show_accent.name() == window.palette_.color("accent").name()


def test_details_hook_fills_in_description(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, DetailsConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(
        lambda: window.show_description.text() == "Uzun bir açıklama.\nİkinci paragraf."
    )
    assert window.series_model.series_at(0).description.startswith("Uzun")
    assert window.show_kind.text() == "Anime"
    assert window.show_kind.isVisibleTo(window)
    assert window.show_meta.text() == "8 Ekim 2026  ·  🇯🇵 Japonya"


def test_details_failure_keeps_search_data(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, BrokenDetailsConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.episode_model.rowCount() == 2)
    assert window.show_description.text() == "Dram"
    assert window.last_notification is None


def test_long_descriptions_are_shortened_and_can_be_shown_in_full(qtbot, settings, config_file):
    connector = FakeConnector(settings)
    long_text = "kelime " * 120
    connector.series = [Series(id="s1", title="Uzun", description=long_text)]
    window = make_window(qtbot, settings, config_file, connector)
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.pages.currentIndex() == PAGE_SHOW)
    assert window.show_description.text().endswith("…")
    assert len(window.show_description.text()) <= 360
    assert window.description_toggle.isVisibleTo(window)
    assert window.description_toggle.text() == "Devamını göster"
    short_height = window.show_description.height()

    qtbot.mouseClick(window.description_toggle, Qt.MouseButton.LeftButton)
    assert window.show_description.text() == long_text.strip()
    assert window.description_toggle.text() == "Daha az göster"
    # Every line gets room; nothing is clipped at the bottom.
    label = window.show_description
    qtbot.waitUntil(lambda: label.height() >= label.heightForWidth(label.width()))
    assert label.height() > short_height

    qtbot.mouseClick(window.description_toggle, Qt.MouseButton.LeftButton)
    assert window.show_description.text().endswith("…")
    assert window.description_toggle.text() == "Devamını göster"


def test_short_descriptions_have_no_show_more(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    assert not window.description_toggle.isVisibleTo(window)


def test_titles_and_descriptions_are_plain_text(qtbot, settings, config_file) -> None:
    connector = FakeConnector(settings)
    connector.series = [Series(id="s1", title="<b>Bold</b>", description="<img src=x>")]
    window = make_window(qtbot, settings, config_file, connector)
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.pages.currentIndex() == PAGE_SHOW)
    assert window.show_title.textFormat() == Qt.TextFormat.PlainText
    assert window.show_description.textFormat() == Qt.TextFormat.PlainText
    assert window.show_description.text() == "<img src=x>"


def test_episode_errors_are_reported(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, BrokenEpisodesConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.last_notification is not None)
    assert window.last_notification == ("Bölümler yüklenemedi: site down", "error")
    assert window.episodes_message.isVisible()
    assert "site down" in window.episodes_message.text()
    assert not window.episodes_progress.isVisible()
    assert not window.download_button.isEnabled()


# -------------------------------------------------------------- selection
def test_everything_starts_selected_and_space_toggles(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    assert window.episode_model.selected == {"e1", "e2"}
    window.episodes.setFocus()
    window.episodes.setCurrentIndex(window.episode_model.index(0))
    qtbot.keyClick(window.episodes, Qt.Key.Key_Space)
    assert window.episode_model.selected == {"e2"}
    assert window.episodes.currentIndex().row() == 0
    assert window.download_button.text() == "1 bölümü indir"


def test_focus_accepts_the_episode_page_url() -> None:
    """New-episode tiles carry a URL; the series page carries numeric ids."""
    model = EpisodeModel()
    model.set_episodes(
        [
            Episode(id="10", series_title="Show", season=1, episode=1),
            Episode(
                id="20",
                series_title="Show",
                season=2,
                episode=3,
                url="https://diziwatch.app/dizi/show/sezon-2/bolum-3",
            ),
        ]
    )

    row = model.focus("https://diziwatch.app/dizi/show/sezon-2/bolum-3")

    assert row == 0
    assert model.selected == {"20"}
    assert model.season == 2


def test_clicking_a_row_toggles_it(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    rect = window.episodes.visualRect(window.episode_model.index(1))
    qtbot.mouseClick(window.episodes.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    assert window.episode_model.selected == {"e1"}


def test_ctrl_a_toggles_all(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    window.episodes.setFocus()
    qtbot.keyClick(window.episodes, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert window.episode_model.selected == set()
    assert window.download_button.text() == "Bölüm seç"
    assert not window.download_button.isEnabled()
    assert window.select_toggle.text() == "Tümünü seç"
    qtbot.mouseClick(window.select_toggle, Qt.MouseButton.LeftButton)
    assert window.episode_model.selected == {"e1", "e2"}
    assert window.select_toggle.text() == "Seçimi temizle"


def test_seasons_split_the_list_and_keep_the_selection(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, TwoSeasonConnector(settings))
    search(qtbot, window)
    qtbot.waitUntil(lambda: window.episode_model.rowCount() == 3)
    assert window.season_switch.isVisible()
    assert window.episodes_count.text() == "6 bölüm, 2 sezon"
    assert {e.season for e in window.episode_model.visible} == {1}

    window.toggle_all()  # clears season 1 only
    assert window.download_button.text() == "3 bölümü indir"
    window.season_switch.select(2)
    assert {e.season for e in window.episode_model.visible} == {2}
    assert window.season_switch.current() == 2
    assert window.select_toggle.text() == "Seçimi temizle"


# -------------------------------------------------------------- downloads
def test_download_button_queues_and_starts(qtbot, window: MainWindow) -> None:
    open_show(qtbot, window)
    qtbot.mouseClick(window.download_button, Qt.MouseButton.LeftButton)
    assert len(window.manager.jobs) == 2
    assert window.last_notification == ("2 bölüm indiriliyor", "information")
    wait_all(qtbot, window, JobStatus.DONE)
    qtbot.waitUntil(lambda: window.download_summary.text() == "2 bölüm indirildi")
    for job in window.manager.jobs:
        assert job.dest.exists()
    assert window.nav_downloads.badge == 0
    assert window.overall_progress.value() == 1000
    assert not window.clear_button.isHidden()
    assert window.start_button.isHidden()

    window.show_page(PAGE_DOWNLOADS)
    qtbot.mouseClick(window.clear_button, Qt.MouseButton.LeftButton)
    assert window.manager.jobs == []
    assert window.downloads_stack.currentIndex() == 1


def test_episodes_added_while_downloading_use_free_slots(qtbot, settings, config_file) -> None:
    connector = GatedConnector(settings)
    window = make_window(qtbot, settings, config_file, connector)
    open_show(qtbot, window)
    window.toggle_all()
    window._toggle_episode_at(0)
    window._download_selected()
    assert window.manager.is_running

    window.toggle_all()  # select both
    window._toggle_episode_at(0)  # just the second one
    window._download_selected()
    assert window.last_notification == ("1 bölüm sıraya eklendi", "information")
    # Concurrency is 2, so the second episode starts without waiting.
    qtbot.waitUntil(lambda: connector.started == 2)

    connector.gate.set()
    wait_all(qtbot, window, JobStatus.DONE)
    assert connector.calls.count(("download", 1)) == 2
    qtbot.waitUntil(window.cancel_button.isHidden)


def test_failure_shows_full_error_without_ansi(qtbot, settings, config_file) -> None:
    connector = FailingConnector(settings)
    window = make_window(qtbot, settings, config_file, connector)
    open_show(qtbot, window)
    window._download_selected()
    wait_all(qtbot, window, JobStatus.FAILED)
    qtbot.waitUntil(lambda: not window.retry_button.isHidden())
    assert window.download_summary.text() == "2 bölüm indirilemedi"

    window.show_page(PAGE_DOWNLOADS)
    window.downloads.setCurrentIndex(window.job_model.index(0))
    assert window.error_box.isVisible()
    assert window.error_title.text() == "Test Show, 1. bölüm neden indirilemedi"
    assert window.error_text.toPlainText() == strip_ansi(FailingConnector.error).strip()
    assert "\x1b" not in window.error_text.toPlainText()

    qtbot.mouseClick(window.retry_button, Qt.MouseButton.LeftButton)
    assert window.last_notification == ("2 bölüm yeniden indiriliyor", "information")
    qtbot.waitUntil(lambda: connector.calls.count(("download", 1)) == 4)
    wait_all(qtbot, window, JobStatus.FAILED)


def test_start_with_nothing_queued_warns(window: MainWindow) -> None:
    window._start_downloads()
    assert window.last_notification == ("Sırada bekleyen bölüm yok", "warning")


def test_cancel_stops_the_batch(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, BlockingConnector(settings))
    open_show(qtbot, window)
    window._download_selected()
    assert not window.cancel_button.isHidden()
    window.show_page(PAGE_DOWNLOADS)
    qtbot.mouseClick(window.cancel_button, Qt.MouseButton.LeftButton)
    wait_all(qtbot, window, JobStatus.CANCELLED)
    qtbot.waitUntil(window.cancel_button.isHidden)
    assert window.start_button.isHidden()  # nothing left queued


def test_closing_mid_download_resumes_next_launch(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file, BlockingConnector(settings))
    open_show(qtbot, window)
    window._download_selected()
    window.close()

    saved = json.loads(queue_path(config_file).read_text(encoding="utf-8"))
    assert saved["resume"] is True
    assert len(saved["jobs"]) == 2

    window.manager.wait(2)
    reopened = make_window(qtbot, settings, config_file)
    wait_all(qtbot, reopened, JobStatus.DONE)
    assert reopened.last_notification == ("Yarım kalan indirmeler sürüyor", "information")


def test_unstarted_queue_is_restored_without_starting(qtbot, settings, config_file) -> None:
    window = make_window(qtbot, settings, config_file)
    open_show(qtbot, window)
    window.manager.add_episodes(window.episode_model.chosen())
    window._save_queue()
    window.close()

    reopened = make_window(qtbot, settings, config_file)
    qtbot.wait(50)
    assert [job.status for job in reopened.manager.jobs] == [JobStatus.QUEUED] * 2
    assert not reopened.manager.is_running
    assert reopened.download_summary.text() == "2 bölüm başlamayı bekliyor"
    assert reopened.nav_downloads.badge == 2
    assert not reopened.start_button.isHidden()
    assert reopened.mini_title.text() == "2 bölüm bekliyor"


def test_background_results_after_close_are_ignored(qtbot, window: MainWindow) -> None:
    called = threading.Event()
    window.close()
    window._dispatch(called.set)
    qtbot.wait(20)
    assert not called.is_set()


# --------------------------------------------------------------- settings
def test_download_dir_saves_when_edited(window: MainWindow, config_file: Path, tmp_path) -> None:
    target = tmp_path / "new" / "place"
    window.download_dir.setText(str(target))
    window.download_dir.editingFinished.emit()
    assert target.is_dir()
    assert load_settings(config_file).download_dir == target
    assert window.manager.settings.download_dir == target
    assert window.last_notification == (f"Yeni bölümler {target} klasörüne inecek", "information")


def test_empty_download_dir_is_rejected_and_restored(window: MainWindow, config_file) -> None:
    previous = window.download_dir.text()
    window.download_dir.setText("   ")
    window.download_dir.editingFinished.emit()
    assert window.last_notification[1] == "error"
    assert window.download_dir.text() == previous
    assert not config_file.exists()


def test_concurrency_and_title_switch_save_themselves(qtbot, window: MainWindow, config_file):
    window.concurrency.setValue(4)
    assert window.concurrency_value.text() == "4 bölüm"
    qtbot.waitUntil(lambda: config_file.exists() and load_settings(config_file).concurrency == 4)

    window.include_title.click()
    assert load_settings(config_file).include_episode_title is False
    assert window.filename_preview.text() == "Örnek: Dizi Adı - S01E02.mkv"


def test_theme_change_is_applied_and_saved(window: MainWindow, config_file: Path) -> None:
    window.theme_switch.select(themes.LIGHT)
    assert window.palette_.name == themes.LIGHT
    assert load_settings(config_file).theme == themes.LIGHT
    palette = QApplication.instance().palette()
    assert palette.color(QPalette.ColorRole.Window).name() == themes.GUNDUZ.bg


def test_audio_and_subtitle_languages_default_and_save(
    qtbot, window: MainWindow, config_file: Path
) -> None:
    assert window.audio_switch.current() == "ja"
    assert window.subtitle_switch.current() == "tr"

    window.audio_switch.select("")
    window.subtitle_switch.select("en")
    saved = load_settings(config_file)
    assert (saved.audio_language, saved.subtitle_language) == ("", "en")

    # A language picked in the player shows up in settings too.
    window.player_view.subtitle_language_chosen.emit("ko")
    assert window.subtitle_switch.current() == "ko"
    assert load_settings(config_file).subtitle_language == "ko"


@pytest.mark.parametrize(
    ("saved", "expected"),
    [("monokai", themes.DARK), ("gece", themes.DARK), ("light", themes.LIGHT)],
)
def test_saved_theme_names_map_without_being_overwritten(
    qtbot, tmp_path: Path, config_file: Path, saved: str, expected: str
) -> None:
    settings = Settings(download_dir=tmp_path / "dl", theme=saved)
    window = make_window(qtbot, settings, config_file)
    assert window.palette_.name == expected
    assert window.theme_switch.current() == expected
    assert window.settings.theme == saved
    assert not config_file.exists()


def test_window_remembers_download_path(qtbot, tmp_path: Path, config_file: Path) -> None:
    save_settings(Settings(download_dir=tmp_path / "remembered"), config_file)
    window = MainWindow(connector=FakeConnector(), config_file=config_file)
    qtbot.addWidget(window)
    assert window.download_dir.text() == str(tmp_path / "remembered")


# ------------------------------------------------------------------ units
def test_strip_ansi() -> None:
    assert strip_ansi("\x1b[0;31mERROR:\x1b[0m boom") == "ERROR: boom"


def test_description_text_accepts_lists_and_tidies_whitespace() -> None:
    assert description_text(["Dram", "", "Gizem"]) == "Dram, Gizem"
    assert description_text("  a   b \n\n  c ") == "a b\nc"
    assert description_text(None) == ""


def test_turkish_percent_and_status_text(tmp_path: Path) -> None:
    from series_dl.models import DownloadItem

    assert percent(0.456) == "%46"
    episode = Episode(id="e", series_title="S", season=1, episode=1)
    job = DownloadJob(item=DownloadItem(episode=episode, dest=tmp_path / "x.mkv"))
    assert status_text(job) == "Sırada"
    job.status, job.progress, job.speed, job.eta = JobStatus.RUNNING, 0.5, "2MiB/s", "00:10"
    assert status_text(job) == "%50  2MiB/s, 00:10 kaldı"


def test_poster_accent_follows_the_poster(qtbot) -> None:
    red = QImage(20, 30, QImage.Format.Format_RGB32)
    red.fill(QColor("#c0182a"))
    accent = themes.poster_accent(red, themes.GECE)
    assert accent.hslHue() <= 10 or accent.hslHue() >= 350
    assert accent.lightnessF() == pytest.approx(0.68, abs=0.02)
    grey = QImage(20, 30, QImage.Format.Format_RGB32)
    grey.fill(QColor("#808080"))
    assert themes.poster_accent(grey, themes.GECE).name() == themes.GECE.accent
    assert themes.on_color(QColor("#f2b544")).name() == "#16121d"
    assert themes.on_color(QColor("#5a1a8a")).name() == "#ffffff"
