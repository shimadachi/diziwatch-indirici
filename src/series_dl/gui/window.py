from __future__ import annotations

import sys
import threading
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QDesktopServices,
    QFont,
    QGuiApplication,
    QImage,
    QKeySequence,
    QResizeEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from series_dl import __version__
from series_dl.config import (
    config_path,
    favorites_path,
    load_favorites,
    load_queue,
    load_settings,
    queue_path,
    save_favorites,
    save_queue,
    save_settings,
)
from series_dl.connectors.base import SeriesConnector
from series_dl.connectors.registry import get_connector
from series_dl.downloader import DownloadManager
from series_dl.gui import icons
from series_dl.gui.player import find_player, launch, open_with_system, stream_command
from series_dl.gui.playerview import PlayerView
from series_dl.gui.streamproxy import StreamProxy
from series_dl.gui.subtitles import (
    SubtitleTrack,
    language_label,
    load_sidecars,
    normalize_language,
)
from series_dl.gui import theme as themes
from series_dl.gui.theme import (
    Palette,
    argb,
    display_font,
    heading_font,
    mix,
    on_color,
    ui_font,
    with_emoji,
)
from series_dl.gui.widgets import (
    SEMIBOLD,
    EpisodeDelegate,
    FilterCombo,
    EpisodeModel,
    episode_code,
    episode_label,
    JobDelegate,
    JobModel,
    NavButton,
    NewEpisodeDelegate,
    NewEpisodesModel,
    PosterDelegate,
    PosterView,
    Segmented,
    SeriesGridModel,
    ShowHero,
    Toast,
    ToggleSwitch,
    WrappingLabel,
    date_text,
    description_text,
    logo_icon,
    logo_pixmap,
    plain_label,
    strip_ansi,
)
from series_dl.models import (
    CatalogFilters,
    CatalogPage,
    DownloadJob,
    Episode,
    JobStatus,
    NewEpisode,
    Series,
    Settings,
    Stream,
)
from series_dl.naming import dest_path

APP_NAME = "diziwatch-indirici"
HERO_TEXT = "Dizinin adını yaz ya da diziwatch.app'teki dizi sayfasının bağlantısını yapıştır."

POSTER_CACHE_SIZE = 200
VIDEO_EXTENSIONS = (".mkv", ".mp4", ".webm", ".m4v", ".ts")
POSTER_WORKERS = 4
POSTER_MAX_HEIGHT = 600
# The connector's own default is a conservative 20; a diziwatch search page is
# already 100 series wide, so show it all.
SEARCH_RESULT_LIMIT = 100
DESCRIPTION_LIMIT = 360
SHOW_TAG_LIMIT = 6  # genre tags on a show page
MAX_CONCURRENCY = 8
# Languages offered in settings, besides "off" / the source's own.
AUDIO_CHOICES = ("ja", "tr", "en")
SUBTITLE_CHOICES = ("tr", "en")
TOAST_TIMEOUT_MS = {"information": 3500, "warning": 5000, "error": 9000}
SIDEBAR_WIDTH = 236
PAGE_MARGIN = 40
UNLIMITED = 16777215  # QWIDGETSIZE_MAX

(
    PAGE_DISCOVER,
    PAGE_SHOW,
    PAGE_DOWNLOADS,
    PAGE_SETTINGS,
    PAGE_PLAYER,
    PAGE_CATALOG,
    PAGE_FAVORITES,
) = range(7)
FAVORITES_GRID, FAVORITES_EMPTY = range(2)
DISCOVER_HERO, DISCOVER_RESULTS, DISCOVER_LOADING, DISCOVER_EMPTY = range(4)
CATALOG_GRID, CATALOG_MESSAGE = range(2)
# Series per Tüm diziler request; the next page loads as the grid nears its end.
CATALOG_PAGE_SIZE = 60
# Start the next page this many tile rows before the end of the grid.
CATALOG_PREFETCH_ROWS = 2
# After a later page fails, wait this long before scrolling tries it again.
CATALOG_RETRY_MS = 5000


class _Bridge(QObject):
    """Carries callbacks from worker threads onto the UI thread."""

    call = Signal(object, object)


class MainWindow(QMainWindow):
    """Discover, show, downloads and settings pages. Source logic lives in a connector."""

    def __init__(
        self,
        settings: Settings | None = None,
        connector: SeriesConnector | None = None,
        manager: DownloadManager | None = None,
        config_file: Path | None = None,
    ) -> None:
        super().__init__()
        self._config_file = config_file
        self.settings = settings or load_settings(config_file)
        self.connector = connector or get_connector(self.settings.connector, self.settings)
        self.manager = manager or DownloadManager(
            self.connector, self.settings, on_update=self._job_updated
        )
        self._queue_file = queue_path(config_file)
        saved_jobs, self._resume_downloads = load_queue(self._queue_file)
        self.manager.restore(saved_jobs)
        self._favorites_file = favorites_path(config_file)
        self.favorites: list[Series] = load_favorites(self._favorites_file)

        self._posters: OrderedDict[str, QImage] = OrderedDict()
        self._posters_in_flight: set[str] = set()
        self._poster_slots = threading.BoundedSemaphore(POSTER_WORKERS)
        self._series_posters: dict[str, str] = {}  # series id -> poster url
        self._show: Series | None = None
        self._last_query = ""
        self._discover_page = PAGE_DISCOVER  # where Keşfet takes you back to
        self._catalog_page = PAGE_CATALOG  # where Tüm diziler takes you back to
        self._favorites_page = PAGE_FAVORITES  # where Favoriler takes you back to
        self._show_origin = PAGE_DISCOVER  # the section the open show belongs to
        # Tüm diziler: the last page loaded and whether more follow.
        self._catalog_token = 0
        self._catalog_loaded_page = 0
        self._catalog_has_more = True
        self._catalog_loading = False
        self._catalog_started = False
        self._catalog_filters_state = "idle"  # idle, loading or ready
        self._catalog_paused = False  # after a failed page, until a short wait passes
        self._catalog_query: dict[str, object] | None = None  # filters on screen
        self._pending_genre: str | None = None  # a tag clicked before genres loaded
        self._search_compact: bool | None = None
        self._loading_episodes = False
        # Bumped per request; a reply whose token is stale is dropped.
        self._search_token = 0
        self._series_token = 0
        self._new_token = 0
        # Opening a show from Yeni bölümler selects just that episode.
        self._pending_focus: str | None = None
        # Playback: what's on, where the player was opened from, its stream.
        self._playing: Episode | None = None
        self._play_token = 0
        self._page_before_player = PAGE_DISCOVER
        self._last_stream: Stream | None = None
        self._proxy: StreamProxy | None = None
        self._was_maximized = False
        self._closed = False
        self.last_notification: tuple[str, str] | None = None

        self._bridge = _Bridge()
        self._bridge.call.connect(self._run_call, Qt.ConnectionType.QueuedConnection)

        self.palette_: Palette = themes.apply(QApplication.instance(), self.settings.theme)
        self.show_accent = self.palette_.color("accent")

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(logo_icon())
        self.resize(1240, 820)
        self.setMinimumSize(940, 640)

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        self.content = QWidget()
        self.content.setObjectName("content")
        self.content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        content_layout = QVBoxLayout(self.content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_discover_page())
        self.pages.addWidget(self._build_show_page())
        self.pages.addWidget(self._build_downloads_page())
        self.pages.addWidget(self._build_settings_page())
        self.pages.addWidget(self._build_player())
        self.pages.addWidget(self._build_catalog_page())
        self.pages.addWidget(self._build_favorites_page())
        content_layout.addWidget(self.pages)
        root.addWidget(self.content, 1)
        self.setCentralWidget(central)
        self.toast = Toast(self.content)

        # The slider saves once it settles rather than on every step.
        self._settings_timer = QTimer(self, singleShot=True, interval=350)
        self._settings_timer.timeout.connect(lambda: self._save_settings(quiet=True))

        self._bind_shortcuts()
        self._apply_palette()
        self._load_settings_into_form()
        self._refresh_downloads()
        self.show_page(PAGE_DISCOVER)
        self._load_new_episodes()
        QTimer.singleShot(0, self._resume)

    # ============================================================== layout
    def _build_sidebar(self) -> QWidget:
        sidebar = self.sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(SIDEBAR_WIDTH)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(14, 20, 14, 14)
        layout.setSpacing(4)

        brand = QHBoxLayout()
        brand.setContentsMargins(8, 0, 0, 0)
        brand.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(logo_pixmap(30))
        wordmark = QLabel(APP_NAME)
        wordmark.setObjectName("wordmark")
        brand.addWidget(logo)
        brand.addWidget(wordmark, 1)
        layout.addLayout(brand)
        layout.addSpacing(26)

        self.nav_discover = NavButton("Keşfet", "search")
        self.nav_catalog = NavButton("Tüm diziler", "grid")
        self.nav_favorites = NavButton("Favoriler", "heart")
        self.nav_downloads = NavButton("İndirilenler", "download")
        self.nav_settings = NavButton("Ayarlar", "settings")
        self._nav_group = QButtonGroup(self)
        for page, button, key in (
            (PAGE_DISCOVER, self.nav_discover, "Ctrl+1"),
            (PAGE_CATALOG, self.nav_catalog, "Ctrl+2"),
            (PAGE_FAVORITES, self.nav_favorites, "Ctrl+3"),
            (PAGE_DOWNLOADS, self.nav_downloads, "Ctrl+4"),
            (PAGE_SETTINGS, self.nav_settings, "Ctrl+5"),
        ):
            self._nav_group.addButton(button, page)
            button.setToolTip(key)
            layout.addWidget(button)
        self._nav_group.idClicked.connect(self._nav_clicked)
        # Sources without a browsable catalog only offer search.
        self.nav_catalog.setVisible(self.connector.can_browse())
        layout.addStretch(1)

        self.mini_status = QPushButton()
        self.mini_status.setObjectName("mini-status")
        self.mini_status.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mini_status.clicked.connect(lambda: self.show_page(PAGE_DOWNLOADS))
        mini = QVBoxLayout(self.mini_status)
        mini.setContentsMargins(12, 10, 12, 10)
        mini.setSpacing(6)
        self.mini_title = QLabel()
        self.mini_title.setFont(ui_font(13, SEMIBOLD))
        self.mini_bar = QProgressBar()
        self.mini_bar.setRange(0, 1000)
        self.mini_bar.setTextVisible(False)
        self.mini_detail = plain_label("", "small")
        for widget in (self.mini_title, self.mini_bar, self.mini_detail):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            mini.addWidget(widget)
        self.mini_status.setMinimumHeight(76)
        layout.addWidget(self.mini_status)
        return sidebar

    # ------------------------------------------------------------ discover
    def _build_discover_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(PAGE_MARGIN, 28, PAGE_MARGIN, 0)
        layout.setSpacing(0)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("search")
        self.search_input.setPlaceholderText("Dizi ara ya da bağlantı yapıştır")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.returnPressed.connect(self._start_search)
        self._search_icon = self.search_input.addAction(
            icons.icon("search", self.palette_.muted), QLineEdit.ActionPosition.LeadingPosition
        )

        self.discover_bar_widget = QWidget()
        self.discover_bar = QHBoxLayout(self.discover_bar_widget)
        self.discover_bar.setContentsMargins(0, 0, 0, 24)
        self.discover_bar.addStretch(1)
        layout.addWidget(self.discover_bar_widget)

        self.discover_stack = QStackedWidget()
        layout.addWidget(self.discover_stack, 1)

        # Hero: the first thing anyone sees, and the whole job of this page.
        hero = QWidget()
        hero_layout = self.hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(0, 0, 0, 60)
        hero_layout.addStretch(2)
        holder = QWidget()
        holder.setMaximumWidth(660)
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        hero_logo = self.hero_logo = QLabel()
        hero_logo.setPixmap(logo_pixmap(56))
        subline = plain_label(HERO_TEXT, "muted")
        subline.setFont(ui_font(16))
        subline.setWordWrap(True)
        self.hero_search_slot = QVBoxLayout()
        column.addWidget(hero_logo)
        column.addSpacing(24)
        column.addWidget(subline)
        column.addSpacing(30)
        column.addLayout(self.hero_search_slot)
        hero_layout.addWidget(holder)
        hero_layout.addWidget(self._build_new_episodes())
        hero_layout.addStretch(3)
        self.discover_stack.addWidget(hero)

        # Results: a poster grid.
        results = QWidget()
        results_layout = QVBoxLayout(results)
        results_layout.setContentsMargins(0, 0, 0, 0)
        results_layout.setSpacing(18)
        self.results_title = plain_label()
        self.results_title.setFont(display_font(28))
        results_layout.addWidget(self.results_title)
        self.series_model = SeriesGridModel(self._posters, self)
        self.results = QListView()
        self.results.setObjectName("results")
        self.results.setModel(self.series_model)
        self.results.setItemDelegate(PosterDelegate(lambda: self.palette_, self.results))
        self.results.setViewMode(QListView.ViewMode.IconMode)
        self.results.setResizeMode(QListView.ResizeMode.Adjust)
        self.results.setMovement(QListView.Movement.Static)
        self.results.setUniformItemSizes(True)
        self.results.setGridSize(PosterDelegate.tile_size())
        self.results.setMouseTracking(True)
        self.results.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.results.verticalScrollBar().setSingleStep(24)
        self.results.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results.setCursor(Qt.CursorShape.PointingHandCursor)
        self.results.clicked.connect(self._series_clicked)
        self.results.activated.connect(self._series_clicked)
        results_layout.addWidget(self.results, 1)
        self.discover_stack.addWidget(results)

        # Loading.
        loading = QWidget()
        loading_layout = QVBoxLayout(loading)
        loading_layout.setContentsMargins(0, 40, 0, 0)
        self.loading_label = plain_label("", "muted")
        self.loading_label.setFont(ui_font(16))
        self.search_progress = QProgressBar()
        self.search_progress.setRange(0, 0)
        self.search_progress.setTextVisible(False)
        self.search_progress.setFixedWidth(240)
        loading_layout.addWidget(self.loading_label)
        loading_layout.addSpacing(14)
        loading_layout.addWidget(self.search_progress)
        loading_layout.addStretch(1)
        self.discover_stack.addWidget(loading)

        # Nothing found, or the search failed.
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(0, 40, 0, 0)
        self.empty_title = plain_label()
        self.empty_title.setFont(display_font(28))
        self.empty_title.setWordWrap(True)
        self.empty_text = plain_label("", "muted")
        self.empty_text.setFont(ui_font(15))
        self.empty_text.setWordWrap(True)
        self.empty_text.setMaximumWidth(560)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addSpacing(10)
        empty_layout.addWidget(self.empty_text)
        empty_layout.addStretch(1)
        self.discover_stack.addWidget(empty)

        self._set_discover_state(DISCOVER_HERO)
        return page

    def _build_new_episodes(self) -> QWidget:
        self.new_section = QWidget()
        layout = QVBoxLayout(self.new_section)
        layout.setContentsMargins(0, 40, 0, 0)
        layout.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel("Yeni bölümler")
        title.setProperty("role", "section")
        self.refresh_new_button = QPushButton("Yenile")
        self.refresh_new_button.setProperty("kind", "ghost")
        self.refresh_new_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_new_button.setToolTip("Yeni bölümleri yeniden yükle")
        self.refresh_new_button.clicked.connect(self._load_new_episodes)
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(self.refresh_new_button)
        layout.addLayout(header)

        self.new_model = NewEpisodesModel(self._posters, self)
        self.new_episodes = QListView()
        self.new_episodes.setObjectName("new-episodes")
        self.new_episodes.setModel(self.new_model)
        self.new_episodes.setItemDelegate(NewEpisodeDelegate(lambda: self.palette_, self))
        self.new_episodes.setViewMode(QListView.ViewMode.IconMode)
        self.new_episodes.setResizeMode(QListView.ResizeMode.Adjust)
        self.new_episodes.setMovement(QListView.Movement.Static)
        self.new_episodes.setUniformItemSizes(True)
        self.new_episodes.setGridSize(NewEpisodeDelegate.tile_size())
        self.new_episodes.setMouseTracking(True)
        self.new_episodes.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.new_episodes.verticalScrollBar().setSingleStep(24)
        self.new_episodes.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.new_episodes.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_episodes.clicked.connect(self._new_episode_clicked)
        self.new_episodes.activated.connect(self._new_episode_clicked)
        layout.addWidget(self.new_episodes, 1)
        self.new_section.hide()
        return self.new_section

    # ---------------------------------------------------------------- show
    def _build_show_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.hero = ShowHero()
        self.hero.setMinimumHeight(360)
        hero_layout = QVBoxLayout(self.hero)
        hero_layout.setContentsMargins(PAGE_MARGIN - 10, 18, PAGE_MARGIN, 26)
        self.back_button = QPushButton("Sonuçlar")
        self.back_button.setProperty("kind", "ghost")
        self.back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_button.setToolTip("Geri dön (Esc)")
        self.back_button.clicked.connect(self.go_back)
        hero_layout.addWidget(self.back_button, 0, Qt.AlignmentFlag.AlignLeft)
        hero_layout.addStretch(1)

        row = QHBoxLayout()
        row.setContentsMargins(10, 0, 0, 0)
        row.setSpacing(30)
        self.poster_view = PosterView(QSize(168, 252))
        row.addWidget(self.poster_view, 0, Qt.AlignmentFlag.AlignBottom)
        info = QVBoxLayout()
        info.setSpacing(0)
        info.addStretch(1)
        # Type, premiere and country above the title: [Anime]  8 Ekim 2026 · 🇯🇵 Japonya
        meta = QHBoxLayout()
        meta.setSpacing(10)
        self.show_kind = plain_label()
        self.show_kind.setFont(ui_font(12, QFont.Weight.DemiBold))
        self.show_meta = plain_label()
        self.show_meta.setFont(with_emoji(ui_font(14, QFont.Weight.Medium, tabular=True)))
        meta.addWidget(self.show_kind)
        meta.addWidget(self.show_meta)
        meta.addStretch(1)
        self.show_title = plain_label()
        self.show_title.setFont(display_font(42))
        self.show_title.setWordWrap(True)
        # Genre tags; each opens Tüm diziler filtered by it.
        self.show_tags = QWidget()
        self._show_tags_layout = QHBoxLayout(self.show_tags)
        self._show_tags_layout.setContentsMargins(0, 0, 0, 12)
        self._show_tags_layout.setSpacing(6)
        self.show_tags.hide()
        self.show_description = WrappingLabel()
        self.show_description.setFont(ui_font(15))
        self.show_description.setMaximumWidth(660)
        self.show_description.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.description_toggle = QPushButton()
        self.description_toggle.setProperty("kind", "link")
        self.description_toggle.setIconSize(QSize(16, 16))
        # Chevron after the words, not before.
        self.description_toggle.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.description_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.description_toggle.clicked.connect(self._toggle_description)
        self.description_toggle.hide()
        self._description = ""
        self._description_of: str | None = None  # the show it belongs to
        self._description_expanded = False
        self.download_button = QPushButton()
        self.download_button.setIconSize(QSize(20, 20))
        self.download_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_button.setToolTip("Seçili bölümleri indir (Ctrl+D)")
        self.download_button.clicked.connect(self._download_selected)
        info.addLayout(meta)
        info.addSpacing(6)
        info.addWidget(self.show_title)
        info.addSpacing(10)
        info.addWidget(self.show_tags)
        info.addWidget(self.show_description)
        info.addSpacing(4)
        info.addWidget(
            self.description_toggle,
            0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignAbsolute,
        )
        self.favorite_button = QPushButton()
        self.favorite_button.setCheckable(True)
        self.favorite_button.setIconSize(QSize(20, 20))
        self.favorite_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.favorite_button.setToolTip("Favorilere ekle ya da çıkar (Ctrl+B)")
        self.favorite_button.clicked.connect(self.toggle_favorite)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addWidget(self.download_button)
        actions.addWidget(self.favorite_button)
        actions.addStretch(1)
        info.addSpacing(22)
        info.addLayout(actions)
        row.addLayout(info, 1)
        hero_layout.addLayout(row)
        layout.addWidget(self.hero)

        episodes = QWidget()
        episodes_layout = QVBoxLayout(episodes)
        episodes_layout.setContentsMargins(PAGE_MARGIN, 6, PAGE_MARGIN, 24)
        episodes_layout.setSpacing(12)
        header = QHBoxLayout()
        header.setSpacing(14)
        heading = QLabel("Bölümler")
        heading.setProperty("role", "section")
        self.episodes_count = plain_label("", "muted")
        self.season_switch = Segmented()
        self.season_switch.changed.connect(self._season_changed)
        self.season_switch.hide()
        self.select_toggle = QPushButton()
        self.select_toggle.setProperty("kind", "ghost")
        self.select_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_toggle.setToolTip("Ctrl+A")
        self.select_toggle.clicked.connect(self.toggle_all)
        header.addWidget(heading)
        header.addWidget(self.episodes_count)
        header.addStretch(1)
        header.addWidget(self.season_switch)
        header.addWidget(self.select_toggle)
        episodes_layout.addLayout(header)

        self.episodes_progress = QProgressBar()
        self.episodes_progress.setRange(0, 0)
        self.episodes_progress.setTextVisible(False)
        self.episodes_progress.hide()
        episodes_layout.addWidget(self.episodes_progress)

        self.episode_model = EpisodeModel(self)
        self.episodes = QListView()
        self.episodes.setObjectName("episodes")
        self.episodes.setModel(self.episode_model)
        self.episodes.setItemDelegate(
            EpisodeDelegate(lambda: self.palette_, lambda: self.show_accent, self.episodes)
        )
        self.episodes.setMouseTracking(True)
        self.episodes.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.episodes.setUniformItemSizes(True)
        self.episodes.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.episodes.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.episodes.setCursor(Qt.CursorShape.PointingHandCursor)
        self.episodes.clicked.connect(lambda index: self._toggle_episode_at(index.row()))
        self.episodes.installEventFilter(self)
        self.episodes.viewport().installEventFilter(self)
        self.episode_model.can_stream = self._connector_can_stream()
        self.episodes_message = plain_label("", "muted")
        self.episodes_message.setFont(ui_font(15))
        self.episodes_message.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self.episodes_message.setWordWrap(True)
        self.episodes_message.hide()
        episodes_layout.addWidget(self.episodes, 1)
        episodes_layout.addWidget(self.episodes_message, 1)
        layout.addWidget(episodes, 1)
        return page

    # ------------------------------------------------------------- catalog
    def _build_catalog_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(PAGE_MARGIN, 32, PAGE_MARGIN, 0)
        layout.setSpacing(0)

        # Title and count, with the type switch across from them.
        header = QHBoxLayout()
        header.setSpacing(16)
        titles = QVBoxLayout()
        titles.setSpacing(6)
        title = QLabel("Tüm diziler")
        title.setFont(display_font(36))
        self.catalog_summary = plain_label("", "muted")
        self.catalog_summary.setFont(ui_font(15, tabular=True))
        titles.addWidget(title)
        titles.addWidget(self.catalog_summary)
        header.addLayout(titles, 1)
        self.catalog_kind = Segmented()
        self.catalog_kind.changed.connect(lambda _key: self._catalog_filters_changed())
        self.catalog_kind.hide()
        header.addWidget(self.catalog_kind, 0, Qt.AlignmentFlag.AlignBottom)
        layout.addLayout(header)
        layout.addSpacing(20)

        # Genre, country and year as drop-downs.
        bar = QHBoxLayout()
        bar.setSpacing(10)
        self.catalog_genre = FilterCombo("Tüm türler")
        self.catalog_genre.setToolTip("Tür")
        self.catalog_genre.currentIndexChanged.connect(
            lambda _index: self._catalog_filters_changed()
        )
        self.catalog_country = FilterCombo("Tüm ülkeler")
        self.catalog_country.setToolTip("Ülke")
        self.catalog_country.currentIndexChanged.connect(
            lambda _index: self._catalog_filters_changed()
        )
        self.catalog_year = FilterCombo("Tüm yıllar")
        self.catalog_year.setToolTip("Çıkış yılı")
        self.catalog_year.currentIndexChanged.connect(
            lambda _index: self._catalog_filters_changed()
        )
        for combo in self._catalog_combos():
            combo.setEnabled(False)  # until the source reports its options
        self.catalog_reset = QPushButton("Filtreleri temizle")
        self.catalog_reset.setProperty("kind", "ghost")
        self.catalog_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.catalog_reset.clicked.connect(self._reset_catalog_filters)
        self.catalog_reset.hide()
        bar.addWidget(self.catalog_genre)
        bar.addWidget(self.catalog_country)
        bar.addWidget(self.catalog_year)
        bar.addWidget(self.catalog_reset)
        bar.addStretch(1)
        layout.addLayout(bar)
        layout.addSpacing(14)

        # A busy line while a page is on its way; it keeps its room when idle
        # so the grid doesn't jump.
        self.catalog_progress = QProgressBar()
        self.catalog_progress.setRange(0, 0)
        self.catalog_progress.setTextVisible(False)
        policy = self.catalog_progress.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.catalog_progress.setSizePolicy(policy)
        self.catalog_progress.hide()
        layout.addWidget(self.catalog_progress)
        layout.addSpacing(14)

        self.catalog_stack = QStackedWidget()
        self.catalog_model = SeriesGridModel(self._posters, self)
        self.catalog_view = QListView()
        self.catalog_view.setObjectName("catalog")
        self.catalog_view.setModel(self.catalog_model)
        self.catalog_view.setItemDelegate(PosterDelegate(lambda: self.palette_, self.catalog_view))
        self.catalog_view.setViewMode(QListView.ViewMode.IconMode)
        self.catalog_view.setResizeMode(QListView.ResizeMode.Adjust)
        self.catalog_view.setMovement(QListView.Movement.Static)
        self.catalog_view.setUniformItemSizes(True)
        self.catalog_view.setGridSize(PosterDelegate.tile_size())
        self.catalog_view.setMouseTracking(True)
        self.catalog_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.catalog_view.verticalScrollBar().setSingleStep(24)
        self.catalog_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.catalog_view.setCursor(Qt.CursorShape.PointingHandCursor)
        self.catalog_view.clicked.connect(self._catalog_clicked)
        self.catalog_view.activated.connect(self._catalog_clicked)
        self.catalog_view.verticalScrollBar().valueChanged.connect(self._catalog_scrolled)
        self.catalog_view.verticalScrollBar().rangeChanged.connect(
            lambda _low, _high: self._catalog_scrolled()
        )
        self.catalog_stack.addWidget(self.catalog_view)

        # Nothing matches, or the catalog couldn't be loaded.
        message = QWidget()
        message_layout = QVBoxLayout(message)
        message_layout.setContentsMargins(0, 26, 0, 0)
        message_layout.setSpacing(10)
        self.catalog_message_title = plain_label()
        self.catalog_message_title.setFont(display_font(26))
        self.catalog_message_title.setWordWrap(True)
        self.catalog_message_text = plain_label("", "muted")
        self.catalog_message_text.setFont(ui_font(15))
        self.catalog_message_text.setWordWrap(True)
        self.catalog_message_text.setMaximumWidth(560)
        self.catalog_retry = QPushButton("Yeniden dene")
        self.catalog_retry.setCursor(Qt.CursorShape.PointingHandCursor)
        self.catalog_retry.clicked.connect(self._retry_catalog)
        message_layout.addWidget(self.catalog_message_title)
        message_layout.addWidget(self.catalog_message_text)
        message_layout.addSpacing(8)
        message_layout.addWidget(self.catalog_retry, 0, Qt.AlignmentFlag.AlignLeft)
        message_layout.addStretch(1)
        self.catalog_stack.addWidget(message)
        layout.addWidget(self.catalog_stack, 1)

        # Posters load for the tiles on screen once scrolling settles.
        self._catalog_poster_timer = QTimer(self, singleShot=True, interval=120)
        self._catalog_poster_timer.timeout.connect(self._load_visible_catalog_posters)
        return page

    # ----------------------------------------------------------- favorites
    def _build_favorites_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(PAGE_MARGIN, 32, PAGE_MARGIN, 0)
        layout.setSpacing(6)

        title = QLabel("Favoriler")
        title.setFont(display_font(36))
        self.favorites_summary = plain_label("", "muted")
        self.favorites_summary.setFont(ui_font(15, tabular=True))
        layout.addWidget(title)
        layout.addWidget(self.favorites_summary)
        layout.addSpacing(22)

        self.favorites_stack = QStackedWidget()
        self.favorites_model = SeriesGridModel(self._posters, self)
        self.favorites_view = QListView()
        self.favorites_view.setObjectName("favorites")
        self.favorites_view.setModel(self.favorites_model)
        self.favorites_view.setItemDelegate(
            PosterDelegate(lambda: self.palette_, self.favorites_view)
        )
        self.favorites_view.setViewMode(QListView.ViewMode.IconMode)
        self.favorites_view.setResizeMode(QListView.ResizeMode.Adjust)
        self.favorites_view.setMovement(QListView.Movement.Static)
        self.favorites_view.setUniformItemSizes(True)
        self.favorites_view.setGridSize(PosterDelegate.tile_size())
        self.favorites_view.setMouseTracking(True)
        self.favorites_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.favorites_view.verticalScrollBar().setSingleStep(24)
        self.favorites_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.favorites_view.setCursor(Qt.CursorShape.PointingHandCursor)
        self.favorites_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.favorites_view.customContextMenuRequested.connect(self._favorites_menu)
        self.favorites_view.clicked.connect(self._favorite_clicked)
        self.favorites_view.activated.connect(self._favorite_clicked)
        self.favorites_view.installEventFilter(self)
        self.favorites_stack.addWidget(self.favorites_view)

        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(0, 18, 0, 0)
        empty_layout.setSpacing(10)
        self.favorites_empty_icon = QLabel()
        empty_title = QLabel("Henüz favori yok")
        empty_title.setFont(display_font(26))
        empty_text = plain_label(
            "Bir dizinin sayfasındaki kalp düğmesine bas; burada toplanır.", "muted"
        )
        empty_text.setFont(ui_font(15))
        empty_text.setWordWrap(True)
        find = QPushButton("Dizi ara")
        find.setCursor(Qt.CursorShape.PointingHandCursor)
        find.clicked.connect(self.focus_search)
        empty_layout.addWidget(self.favorites_empty_icon)
        empty_layout.addSpacing(6)
        empty_layout.addWidget(empty_title)
        empty_layout.addWidget(empty_text)
        empty_layout.addSpacing(12)
        empty_layout.addWidget(find, 0, Qt.AlignmentFlag.AlignLeft)
        empty_layout.addStretch(1)
        self.favorites_stack.addWidget(empty)
        layout.addWidget(self.favorites_stack, 1)

        self._refresh_favorites()
        return page

    # ----------------------------------------------------------- downloads
    def _build_downloads_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(PAGE_MARGIN, 32, PAGE_MARGIN, 24)
        layout.setSpacing(0)

        header = QHBoxLayout()
        header.setSpacing(6)
        titles = QVBoxLayout()
        titles.setSpacing(6)
        title = QLabel("İndirilenler")
        title.setFont(display_font(36))
        self.download_summary = plain_label("", "muted")
        self.download_summary.setFont(ui_font(15))
        titles.addWidget(title)
        titles.addWidget(self.download_summary)
        header.addLayout(titles, 1)

        self.retry_button = _action_button(
            "Yeniden dene", "retry", "Başarısız olanları yeniden indir"
        )
        self.retry_button.clicked.connect(self._retry_downloads)
        self.clear_button = _action_button(
            "Bitenleri kaldır", "clear", "İndirilen ve durdurulanları listeden kaldır"
        )
        self.clear_button.clicked.connect(self._clear_downloads)
        self.open_dir_button = _action_button("Klasörü aç", "folder", "İndirme klasörünü aç")
        self.open_dir_button.clicked.connect(
            lambda: self._open_folder(Path(self.settings.download_dir))
        )
        self.cancel_button = _action_button("Durdur", "stop", "İndirmeleri durdur (Shift+F5)")
        self.cancel_button.clicked.connect(self._cancel_downloads)
        self.start_button = _action_button("Başlat", "play", "İndirmeleri başlat (F5)")
        self.start_button.clicked.connect(self._start_downloads)
        for button in (self.retry_button, self.clear_button, self.open_dir_button):
            button.setProperty("kind", "ghost")
        for button in (
            self.retry_button,
            self.clear_button,
            self.open_dir_button,
            self.cancel_button,
            self.start_button,
        ):
            header.addWidget(button, 0, Qt.AlignmentFlag.AlignBottom)
        layout.addLayout(header)
        layout.addSpacing(18)

        self.overall_progress = QProgressBar()
        self.overall_progress.setRange(0, 1000)
        self.overall_progress.setTextVisible(False)
        layout.addWidget(self.overall_progress)
        layout.addSpacing(14)

        self.downloads_stack = QStackedWidget()
        self.job_model = JobModel(self._poster_for_job, self)
        self.downloads = QListView()
        self.downloads.setObjectName("jobs")
        self.downloads.setModel(self.job_model)
        self.downloads.setItemDelegate(JobDelegate(lambda: self.palette_, self.downloads))
        self.downloads.setMouseTracking(True)
        self.downloads.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.downloads.setUniformItemSizes(True)
        self.downloads.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.downloads.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.downloads.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.downloads.customContextMenuRequested.connect(self._downloads_menu)
        # Enter or a double-click plays a finished download.
        self.downloads.activated.connect(self._download_activated)
        self.downloads.viewport().installEventFilter(self)
        self.downloads.selectionModel().currentRowChanged.connect(
            lambda _current, _previous: self._show_job_error()
        )
        self.downloads_stack.addWidget(self.downloads)

        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(0, 40, 0, 0)
        empty_layout.setSpacing(10)
        self.downloads_empty_icon = QLabel()
        empty_title = QLabel("Henüz indirme yok")
        empty_title.setFont(display_font(26))
        empty_text = plain_label("Keşfet'te bir dizi aç, bölümlerini seç ve indir.", "muted")
        empty_text.setFont(ui_font(15))
        find = QPushButton("Dizi ara")
        find.setCursor(Qt.CursorShape.PointingHandCursor)
        find.clicked.connect(self.focus_search)
        empty_layout.addWidget(self.downloads_empty_icon)
        empty_layout.addSpacing(6)
        empty_layout.addWidget(empty_title)
        empty_layout.addWidget(empty_text)
        empty_layout.addSpacing(12)
        empty_layout.addWidget(find, 0, Qt.AlignmentFlag.AlignLeft)
        empty_layout.addStretch(1)
        self.downloads_stack.addWidget(empty)
        layout.addWidget(self.downloads_stack, 1)

        self.error_box = QFrame()
        self.error_box.setObjectName("error-box")
        error_layout = QVBoxLayout(self.error_box)
        error_layout.setContentsMargins(16, 12, 16, 12)
        error_layout.setSpacing(4)
        self.error_title = plain_label()
        self.error_title.setFont(ui_font(13, SEMIBOLD))
        self.error_text = QPlainTextEdit()
        self.error_text.setReadOnly(True)
        self.error_text.setMaximumHeight(96)
        self.error_text.setFont(ui_font(13))
        self.error_text.document().setDocumentMargin(0)
        error_layout.addWidget(self.error_title)
        error_layout.addWidget(self.error_text)
        self.error_box.hide()
        layout.addSpacing(12)
        layout.addWidget(self.error_box)
        return page

    # ------------------------------------------------------------ settings
    def _build_settings_page(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        outer = QHBoxLayout(container)
        outer.setContentsMargins(PAGE_MARGIN, 32, PAGE_MARGIN, 32)
        column_widget = QWidget()
        column_widget.setMaximumWidth(640)
        column = QVBoxLayout(column_widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        # The column grows to its maximum width; the spacer takes the rest.
        outer.addWidget(column_widget, 1)
        outer.addStretch(0)

        title = QLabel("Ayarlar")
        title.setFont(display_font(36))
        column.addWidget(title)
        column.addSpacing(6)
        column.addWidget(plain_label("Değişiklikler hemen kaydedilir.", "muted"))
        column.addSpacing(34)

        column.addWidget(_section("İndirme klasörü"))
        column.addSpacing(4)
        column.addWidget(_help("Her dizi burada kendi klasörüne iner."))
        column.addSpacing(12)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.download_dir = QLineEdit()
        self.download_dir.editingFinished.connect(self._download_dir_edited)
        browse = QPushButton("Değiştir")
        browse.setCursor(Qt.CursorShape.PointingHandCursor)
        browse.clicked.connect(self._browse_download_dir)
        row.addWidget(self.download_dir, 1)
        row.addWidget(browse)
        column.addLayout(row)
        column.addSpacing(34)

        column.addWidget(_section("Aynı anda indirilen bölüm"))
        column.addSpacing(4)
        column.addWidget(_help("Bağlantın yavaşsa azalt, hızlıysa artır."))
        column.addSpacing(14)
        row = QHBoxLayout()
        row.setSpacing(18)
        self.concurrency = QSlider(Qt.Orientation.Horizontal)
        self.concurrency.setRange(1, MAX_CONCURRENCY)
        self.concurrency.setPageStep(1)
        self.concurrency.setFixedWidth(300)
        self.concurrency.valueChanged.connect(self._concurrency_changed)
        self.concurrency_value = QLabel()
        self.concurrency_value.setFont(heading_font(17))
        row.addWidget(self.concurrency)
        row.addWidget(self.concurrency_value)
        row.addStretch(1)
        column.addLayout(row)
        column.addSpacing(34)

        column.addWidget(_section("Dosya adları"))
        column.addSpacing(12)
        row = QHBoxLayout()
        toggle_label = QLabel("Bölüm adını dosya adına ekle")
        self.include_title = ToggleSwitch()
        self.include_title.setToolTip("Bölüm adını dosya adına ekle")
        self.include_title.toggled.connect(self._include_title_changed)
        row.addWidget(toggle_label)
        row.addStretch(1)
        row.addWidget(self.include_title)
        column.addLayout(row)
        column.addSpacing(6)
        self.filename_preview = plain_label("", "small")
        self.filename_preview.setWordWrap(True)
        column.addWidget(self.filename_preview)
        column.addSpacing(34)

        column.addWidget(_section("Ses"))
        column.addSpacing(4)
        column.addWidget(_help("Bölümde birden çok ses varsa bu dil seçilir."))
        column.addSpacing(12)
        self.audio_switch = Segmented()
        self.audio_switch.changed.connect(self._audio_language_chosen)
        column.addWidget(self.audio_switch, 0, Qt.AlignmentFlag.AlignLeft)
        column.addSpacing(34)

        column.addWidget(_section("Altyazı"))
        column.addSpacing(4)
        column.addWidget(_help("Bölüm açılınca bu dildeki altyazı gösterilir."))
        column.addSpacing(12)
        self.subtitle_switch = Segmented()
        self.subtitle_switch.changed.connect(self._subtitle_language_chosen)
        column.addWidget(self.subtitle_switch, 0, Qt.AlignmentFlag.AlignLeft)
        column.addSpacing(34)

        column.addWidget(_section("Görünüm"))
        column.addSpacing(12)
        self.theme_switch = Segmented()
        self.theme_switch.set_options(
            [
                (name, themes.THEME_LABELS[name])
                for name in (themes.DARK, themes.LIGHT, themes.SYSTEM)
            ]
        )
        self.theme_switch.changed.connect(self.set_theme)
        column.addWidget(self.theme_switch, 0, Qt.AlignmentFlag.AlignLeft)
        column.addSpacing(44)

        about = QFrame()
        about.setObjectName("about")
        about_layout = QHBoxLayout(about)
        about_layout.setContentsMargins(0, 26, 0, 0)
        about_layout.setSpacing(16)
        logo = QLabel()
        logo.setPixmap(logo_pixmap(44))
        about_layout.addWidget(logo, 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(6)
        name = QLabel(f"{APP_NAME} {__version__}")
        name.setFont(heading_font(16))
        self.settings_info = plain_label("", "small")
        self.settings_info.setWordWrap(True)
        self.settings_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for widget in (name, self.settings_info):
            text.addWidget(widget)
        about_layout.addLayout(text, 1)
        column.addWidget(about)
        column.addStretch(1)

        scroll.setWidget(container)
        return scroll

    def _build_player(self) -> QWidget:
        self.player_view = PlayerView()
        self.player_view.closed.connect(self._player_closed)
        self.player_view.next_requested.connect(self._play_next)
        self.player_view.retry_requested.connect(self._retry_playback)
        self.player_view.external_requested.connect(self._open_externally)
        self.player_view.fullscreen_requested.connect(self._set_fullscreen)
        self.player_view.subtitle_language_chosen.connect(self._subtitle_language_chosen)
        self.player_view.audio_language_chosen.connect(self._audio_language_chosen)
        self.player_view.no_audio_device.connect(
            lambda: self.notify("Ses çıkışı bulunamadı: görüntü oynar ama ses gelmez", "warning")
        )
        return self.player_view

    def _bind_shortcuts(self) -> None:
        bindings = (
            ("Ctrl+1", lambda: self._nav_clicked(PAGE_DISCOVER)),
            ("Ctrl+2", lambda: self._nav_clicked(PAGE_CATALOG)),
            ("Ctrl+3", lambda: self._nav_clicked(PAGE_FAVORITES)),
            ("Ctrl+4", lambda: self.show_page(PAGE_DOWNLOADS)),
            ("Ctrl+5", lambda: self.show_page(PAGE_SETTINGS)),
            ("Ctrl+B", self._favorite_shortcut),
            ("Ctrl+F", self.focus_search),
            ("Ctrl+L", self.focus_search),
            ("Ctrl+D", self._download_selected),
            ("Esc", self.go_back),
            ("Alt+Left", self.go_back),
            ("F5", self._start_downloads),
            ("Shift+F5", self._cancel_downloads),
            ("Ctrl+Q", self.close),
        )
        for key, slot in bindings:
            QShortcut(QKeySequence(key), self, activated=slot)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        # By name: the filter sees events from views built before this one.
        if watched.objectName() == "favorites" and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
                series = self.favorites_model.series_at(self.favorites_view.currentIndex().row())
                if series is not None:
                    self.remove_favorite(series.id)
                return True
        if watched is self.episodes and event.type() == QEvent.Type.KeyPress:
            toggles = (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter)
            if event.key() in toggles and not event.modifiers():
                self._toggle_episode_at(self.episodes.currentIndex().row())
                return True
            if event.key() == Qt.Key.Key_P and not event.modifiers():
                self._play_row(self.episodes.currentIndex().row())
                return True
            if event.matches(QKeySequence.StandardKey.SelectAll):
                self.toggle_all()
                return True
        clicks = (QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick)
        if event.type() in clicks and event.button() == Qt.MouseButton.LeftButton:
            # The play button lives inside the row; a click on it plays and
            # must not also toggle the row or open the job.
            if watched is self.episodes.viewport() and self._hits_episode_play(event):
                if event.type() == QEvent.Type.MouseButtonRelease:
                    self._play_row(self.episodes.indexAt(event.position().toPoint()).row())
                return True
            if watched is self.downloads.viewport() and self._hits_job_play(event):
                if event.type() == QEvent.Type.MouseButtonRelease:
                    index = self.downloads.indexAt(event.position().toPoint())
                    self._play_job(self.job_model.job_at(index.row()))
                return True
        return super().eventFilter(watched, event)

    def _hits_episode_play(self, event) -> bool:
        point = event.position()
        index = self.episodes.indexAt(point.toPoint())
        if not index.isValid() or not self.episode_model.playable(index.row()):
            return False
        return EpisodeDelegate.play_rect(self.episodes.visualRect(index)).contains(point)

    def _hits_job_play(self, event) -> bool:
        point = event.position()
        index = self.downloads.indexAt(point.toPoint())
        job = self.job_model.job_at(index.row())
        if job is None or job.status is not JobStatus.DONE:
            return False
        return JobDelegate.play_rect(self.downloads.visualRect(index)).contains(point)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        if self.toast.isVisible():
            self.toast.reposition()

    def _resume(self) -> None:
        if self._resume_downloads and not self._closed:
            self.notify("Yarım kalan indirmeler sürüyor")
            self._start_downloads()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt API
        if not self._closed:
            if self._settings_timer.isActive():
                self._settings_timer.stop()
                self._save_settings(quiet=True)
            # Saved while downloads are still running, so it resumes next launch.
            # Later updates from the stopping downloads must not overwrite it.
            self._closed = True
            self.player_view.stop()
            if self._proxy is not None:
                self._proxy.close()
            self._save_queue()
            # Workers otherwise keep working through the whole queue
            # and hold the process open after the window is gone.
            self.manager.cancel()
        event.accept()

    # ============================================================= palette
    def _apply_palette(self) -> None:
        p = self.palette_
        for widget in (self.hero, self.poster_view, self.include_title):
            widget.palette_ = p
            widget.update()
        for button in (
            self.nav_discover,
            self.nav_catalog,
            self.nav_favorites,
            self.nav_downloads,
            self.nav_settings,
        ):
            button.set_palette(p)
        for combo in self._catalog_combos():
            combo.set_palette(p)
        self._search_icon.setIcon(icons.icon("search", p.muted))
        self.back_button.setIcon(icons.icon("back", p.muted))
        for button in (self.retry_button, self.clear_button, self.open_dir_button):
            button.setIcon(icons.icon(button.icon_name, p.muted))
        self.cancel_button.setIcon(icons.icon("stop", p.text, 16))
        accent = p.color("accent")
        self.start_button.setIcon(icons.icon("play", on_color(accent), 16))
        self.start_button.setStyleSheet(_accent_style(accent, p))
        self.downloads_empty_icon.setPixmap(icons.pixmap("film", p.muted, 40))
        self.favorites_empty_icon.setPixmap(icons.pixmap("heart", p.muted, 40))
        self.theme_switch.set_current(themes.canonical(self.settings.theme))
        self._refresh_show_accent()
        self._refresh_mini_status()
        for view in (
            self.results,
            self.catalog_view,
            self.favorites_view,
            self.new_episodes,
            self.episodes,
            self.downloads,
        ):
            view.viewport().update()

    def _refresh_show_accent(self) -> None:
        """The show page takes its colour from the poster."""
        image = self._posters.get(self._show.poster or "") if self._show else None
        self.show_accent = themes.poster_accent(image, self.palette_)
        self.download_button.setStyleSheet(
            _accent_style(self.show_accent, self.palette_, large=True)
        )
        self.download_button.setIcon(icons.icon("download", on_color(self.show_accent)))
        accent = self.show_accent.name()
        text = self.palette_.text
        self.description_toggle.setStyleSheet(
            f"QPushButton {{ color: {accent}; }} QPushButton:hover {{ color: {text}; }}"
        )
        self._refresh_description_toggle_icon()
        self._refresh_favorite_button()
        # Tags pick up the poster's colour on hover.
        self.show_tags.setStyleSheet(
            f'QPushButton[kind="tag"]:hover {{ color: {accent};'
            f" border-color: {argb(self.show_accent, 0.7)}; }}"
        )
        self.show_kind.setStyleSheet(
            f"QLabel {{ color: {accent}; background: {argb(self.show_accent, 0.14)};"
            f" border: 1px solid {argb(self.show_accent, 0.45)}; border-radius: 6px;"
            " padding: 1px 7px; }"
        )
        self.episodes.viewport().update()

    def set_theme(self, name: str) -> None:
        self.palette_ = themes.apply(QApplication.instance(), name)
        if name != self.settings.theme:
            self.settings.theme = name
            self._persist_settings()
        self._apply_palette()

    # ============================================================ dispatch
    def _dispatch(self, callback, *args) -> None:
        """Run a UI callback on the UI thread; safe to call from any thread."""
        if self._closed:
            # A background call finished after quit; the widgets are going away.
            return
        try:
            self._bridge.call.emit(callback, args)
        except RuntimeError:
            pass  # the bridge was already deleted with the window

    def _run_call(self, callback, args) -> None:
        if not self._closed:
            callback(*args)

    def _in_background(self, target, *args) -> None:
        """Run a blocking connector call off the UI thread.

        Daemon threads don't hold up quitting while a slow request is still in
        flight.
        """
        threading.Thread(target=target, args=args, daemon=True).start()

    def notify(self, message: str, severity: str = "information") -> None:
        self.last_notification = (message, severity)
        self.toast.show_message(
            message, severity, self.palette_, TOAST_TIMEOUT_MS.get(severity, 4000)
        )

    # ========================================================== navigation
    def show_page(self, page: int) -> None:
        if self.pages.currentIndex() == PAGE_PLAYER and page != PAGE_PLAYER:
            self._leave_player()
        self.pages.setCurrentIndex(page)
        # The player has the whole window; everything else has the sidebar.
        self.sidebar.setVisible(page != PAGE_PLAYER)
        if page == PAGE_PLAYER:
            self.player_view.setFocus()
            return
        # A show belongs to the section it was opened from, which remembers it.
        nav = self._show_origin if page == PAGE_SHOW else page
        if nav == PAGE_DISCOVER:
            self._discover_page = page
        elif nav == PAGE_CATALOG:
            self._catalog_page = page
        elif nav == PAGE_FAVORITES:
            self._favorites_page = page
        self._nav_group.button(nav).setChecked(True)
        if page == PAGE_CATALOG:
            self._start_catalog()
            QTimer.singleShot(0, self._catalog_scrolled)  # resume paging, posters
        elif page == PAGE_FAVORITES:
            self._load_favorite_posters()
        # Focus the page's main list or field; a focused button would wear a
        # focus ring nobody asked for.
        if page == PAGE_DISCOVER:
            target = self.results if self._discover_has_results() else self.search_input
        elif page == PAGE_CATALOG and self.catalog_model.rowCount():
            target = self.catalog_view
        elif page == PAGE_FAVORITES and self.favorites_model.rowCount():
            target = self.favorites_view
        elif page == PAGE_SHOW:
            target = self.episodes
        elif page == PAGE_DOWNLOADS and self.manager.jobs:
            target = self.downloads
        else:
            target = self.pages.currentWidget()
        target.setFocus()

    def _nav_clicked(self, page: int) -> None:
        if page == PAGE_DISCOVER and self.pages.currentIndex() == PAGE_DISCOVER:
            self._go_home()  # a second click on Keşfet starts over
        elif page == PAGE_DISCOVER:
            # Keşfet returns to wherever discovery was left: results or a show.
            self.show_page(self._discover_page)
        elif page == PAGE_CATALOG:
            if not self.connector.can_browse():
                return
            # Like Keşfet: back to the show opened from here, then the grid.
            on_catalog = self.pages.currentIndex() == PAGE_CATALOG
            self.show_page(PAGE_CATALOG if on_catalog else self._catalog_page)
        elif page == PAGE_FAVORITES:
            on_favorites = self.pages.currentIndex() == PAGE_FAVORITES
            self.show_page(PAGE_FAVORITES if on_favorites else self._favorites_page)
        else:
            self.show_page(page)

    def _go_home(self) -> None:
        """Back to the search hero and the new episodes."""
        self._search_token += 1  # drop any search still on its way
        self.search_input.clear()
        self.series_model.set_series([])
        self._set_discover_state(DISCOVER_HERO)
        self.show_page(PAGE_DISCOVER)

    def go_back(self) -> None:
        if self.pages.currentIndex() == PAGE_PLAYER:
            self.player_view.escape()  # full screen first, then the player
        elif self.pages.currentIndex() == PAGE_SHOW:
            self.show_page(self._show_origin)

    def focus_search(self) -> None:
        self.show_page(PAGE_DISCOVER)
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _discover_has_results(self) -> bool:
        return self.discover_stack.currentIndex() == DISCOVER_RESULTS

    def _set_discover_state(self, state: int) -> None:
        self.discover_stack.setCurrentIndex(state)
        compact = state != DISCOVER_HERO
        self.discover_bar_widget.setVisible(compact)
        if compact == self._search_compact:
            return
        # One search box: centred in the hero, then a toolbar above results.
        self._search_compact = compact
        if compact:
            self.discover_bar.insertWidget(0, self.search_input, 1)
            self.search_input.setMaximumWidth(560)
        else:
            self.hero_search_slot.addWidget(self.search_input)
            self.search_input.setMaximumWidth(UNLIMITED)
        self.search_input.setProperty("compact", compact)
        self.search_input.style().unpolish(self.search_input)
        self.search_input.style().polish(self.search_input)

    # ============================================================== search
    def _start_search(self) -> None:
        query = self.search_input.text().strip()
        if not query:
            if self.discover_stack.currentIndex() != DISCOVER_HERO:
                self._go_home()
            else:
                self.notify("Aramak için bir dizi adı yaz", "warning")
            return
        self._search_token += 1
        self._last_query = query
        self.loading_label.setText(f"“{query}” aranıyor")
        self._set_discover_state(DISCOVER_LOADING)
        self.search_input.setFocus()
        self._in_background(self._run_search, self._search_token, query)

    def _run_search(self, token: int, query: str) -> None:
        try:
            series = self.connector.search(query, limit=SEARCH_RESULT_LIMIT)
        except NotImplementedError as exc:
            self._dispatch(self._search_failed, token, f"Bu kaynak arama yapamıyor: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            self._dispatch(self._search_failed, token, f"Arama yapılamadı: {exc}")
            return
        self._dispatch(self._show_series, token, series)

    def _search_failed(self, token: int, message: str) -> None:
        if token != self._search_token:
            return
        self.empty_title.setText("Arama yapılamadı")
        self.empty_text.setText(f"{message}\n\nİnternet bağlantını kontrol edip yeniden ara.")
        self._set_discover_state(DISCOVER_EMPTY)
        self.notify(message, "error")

    def _show_series(self, token: int, series: list[Series]) -> None:
        if token != self._search_token:
            return  # a newer search is on its way
        series = list(series)
        self.series_model.set_series(series)
        if not series:
            self.empty_title.setText(f"“{self._last_query}” bulunamadı")
            self.empty_text.setText(
                "Başka bir yazımı dene ya da dizinin diziwatch.app'teki sayfasının "
                "bağlantısını yapıştır."
            )
            self._set_discover_state(DISCOVER_EMPTY)
            return
        count = len(series)
        self.results_title.setText(
            f"“{self._last_query}” için {count} dizi" if count > 1 else f"“{self._last_query}”"
        )
        self._set_discover_state(DISCOVER_RESULTS)
        for item in series:
            if item.poster:
                self._series_posters[item.id] = item.poster
                self._load_poster(item.poster)
        self.results.setCurrentIndex(self.series_model.index(0))
        if count == 1:
            # A pasted link, or the only match: straight to the show.
            self._open_series(0)
        else:
            self.results.setFocus()

    def _series_clicked(self, index: QModelIndex) -> None:
        self._open_series(index.row())

    # ========================================================= new episodes
    def _load_new_episodes(self) -> None:
        self._new_token += 1
        self.refresh_new_button.setEnabled(False)
        self._in_background(self._fetch_new_episodes, self._new_token)

    def _fetch_new_episodes(self, token: int) -> None:
        try:
            items = list(self.connector.new_episodes())
        except Exception:  # noqa: BLE001 - Keşfet works without the section
            items = None
        self._dispatch(self._show_new_episodes, token, items)

    def _show_new_episodes(self, token: int, items: list[NewEpisode] | None) -> None:
        if token != self._new_token:
            return
        self.refresh_new_button.setEnabled(True)
        if items is None:
            if self.new_model.items:
                self.notify("Yeni bölümler yenilenemedi; eski liste gösteriliyor", "error")
            return
        items = [item for item in items if isinstance(item, NewEpisode)]
        self.new_model.set_items(items)
        for item in items:
            if item.series.poster:
                self._series_posters[item.series.id] = item.series.poster
                self._load_poster(item.series.poster)
        self._layout_hero(bool(items))

    def _layout_hero(self, has_new: bool) -> None:
        """Centre the search on its own; move it up when new episodes follow."""
        self.new_section.setVisible(has_new)
        # The sidebar already shows the logo; give the posters its room.
        self.hero_logo.setVisible(not has_new)
        top, section, bottom = (0, 1, 0) if has_new else (2, 0, 3)
        self.hero_layout.setStretch(0, top)
        self.hero_layout.setStretch(2, section)
        self.hero_layout.setStretch(3, bottom)
        self.hero_layout.setContentsMargins(0, 8 if has_new else 0, 0, 0 if has_new else 60)

    def _new_episode_clicked(self, index: QModelIndex) -> None:
        item = self.new_model.item_at(index.row())
        if item is not None:
            self._open_show(item.series, focus=item.episode.id)

    # ============================================================= catalog
    def _start_catalog(self) -> None:
        """Load the filters and the first page the first time Tüm diziler opens."""
        if self._catalog_filters_state == "idle":
            self._catalog_filters_state = "loading"
            self._in_background(self._fetch_catalog_filters)
        if not self._catalog_started:
            self._catalog_started = True
            self._reload_catalog()

    def _fetch_catalog_filters(self) -> None:
        try:
            filters = self.connector.catalog_filters()
        except Exception:  # noqa: BLE001 - the grid works unfiltered
            filters = None
        self._dispatch(self._catalog_filters_ready, filters)

    def _catalog_filters_ready(self, filters: CatalogFilters | None) -> None:
        if not isinstance(filters, CatalogFilters):
            # Try again the next time the page opens.
            self._catalog_filters_state = "idle"
            self._pending_genre = None
            self.notify("Filtreler yüklenemedi; tüm diziler gösteriliyor", "warning")
            return
        self._catalog_filters_state = "ready"
        if filters.kinds:
            current = self.catalog_kind.current()
            self.catalog_kind.set_options(
                [("", "Tümü"), *((option.value, option.label) for option in filters.kinds)]
            )
            self.catalog_kind.set_current(current if current is not None else "")
        self.catalog_kind.setVisible(bool(filters.kinds))
        self.catalog_genre.set_options([(option.value, option.label) for option in filters.genres])
        self.catalog_country.set_options(
            [(option.value, option.label) for option in filters.countries]
        )
        self.catalog_year.set_options([(year, str(year)) for year in filters.years])
        for combo in self._catalog_combos():
            combo.setEnabled(combo.has_options())
            combo.setVisible(combo.has_options())
        if self._pending_genre is not None:
            # A show's tag was clicked before the genres were known.
            label, self._pending_genre = self._pending_genre, None
            self.filter_catalog_by_genre(label)

    def _catalog_combos(self) -> tuple[FilterCombo, ...]:
        return (self.catalog_genre, self.catalog_country, self.catalog_year)

    def catalog_filter_values(self) -> dict[str, object]:
        """The chosen filters as :meth:`SeriesConnector.browse` keywords."""
        return {
            "kind": self.catalog_kind.current() or "",
            "genre": self.catalog_genre.value() or "",
            "country": self.catalog_country.value() or "",
            "year": self.catalog_year.value(),
        }

    def _catalog_filters_changed(self) -> None:
        values = self.catalog_filter_values()
        self.catalog_reset.setVisible(any(values.values()))
        if values != self._catalog_query:  # e.g. clicking the chosen type again
            self._reload_catalog()

    def _reset_catalog_filters(self, genre: object = None) -> None:
        """Clear every filter; with ``genre``, show just that genre."""
        for combo in self._catalog_combos():
            combo.blockSignals(True)
            combo.set_value(None)
            combo.blockSignals(False)
        if genre is not None:
            self.catalog_genre.blockSignals(True)
            self.catalog_genre.set_value(genre)
            self.catalog_genre.blockSignals(False)
        self.catalog_kind.set_current("")
        self._catalog_filters_changed()

    def filter_catalog_by_genre(self, label: str) -> None:
        """Open Tüm diziler showing every show tagged ``label`` (a show page tag)."""
        if not self.connector.can_browse():
            return
        self._catalog_page = PAGE_CATALOG
        if self._catalog_filters_state != "ready":
            # Applied when the genres arrive; meanwhile the grid loads as usual.
            self._pending_genre = label
            self.show_page(PAGE_CATALOG)
            return
        index = self.catalog_genre.findText(label)
        if index <= 0:
            self.notify(f"“{label}” türüne göre süzülemiyor", "warning")
            self.show_page(PAGE_CATALOG)
            return
        # Starting fresh: the first load would otherwise fetch everything first.
        self._catalog_started = True
        self._reset_catalog_filters(self.catalog_genre.itemData(index))
        self.catalog_view.scrollToTop()
        self.show_page(PAGE_CATALOG)

    def _reload_catalog(self) -> None:
        """Start over from page one with the current filters."""
        self._catalog_token += 1  # drop pages still on their way
        self._catalog_paused = False
        self._catalog_query = self.catalog_filter_values()
        self._catalog_loaded_page = 0
        self._catalog_has_more = True
        self._catalog_loading = False
        self.catalog_model.set_series([])
        self.catalog_summary.setText("Yükleniyor…")
        self.catalog_stack.setCurrentIndex(CATALOG_GRID)
        self._fetch_catalog_page()

    def _retry_catalog(self) -> None:
        if self.catalog_model.rowCount():
            self._fetch_catalog_page()
        else:
            self._reload_catalog()

    def _fetch_catalog_page(self) -> None:
        if self._catalog_loading or not self._catalog_has_more:
            return
        self._catalog_loading = True
        self.catalog_progress.show()
        self._in_background(
            self._run_catalog,
            self._catalog_token,
            self._catalog_loaded_page + 1,
            self.catalog_filter_values(),
        )

    def _run_catalog(self, token: int, page: int, filters: dict[str, object]) -> None:
        try:
            result = self.connector.browse(page=page, page_size=CATALOG_PAGE_SIZE, **filters)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            self._dispatch(self._catalog_failed, token, f"Diziler yüklenemedi: {exc}")
            return
        self._dispatch(self._catalog_loaded, token, result)

    def _catalog_failed(self, token: int, message: str) -> None:
        if token != self._catalog_token:
            return
        self._catalog_loading = False
        self.catalog_progress.hide()
        if self.catalog_model.rowCount():
            # Keep what's shown; scrolling to the end tries again after a pause.
            self.notify(message, "error")
            self._catalog_paused = True
            QTimer.singleShot(CATALOG_RETRY_MS, self._unpause_catalog)
            return
        self.catalog_summary.setText("")
        self.catalog_message_title.setText("Diziler yüklenemedi")
        self.catalog_message_text.setText(
            f"{message}\n\nİnternet bağlantını kontrol edip yeniden dene."
        )
        self.catalog_retry.show()
        self.catalog_stack.setCurrentIndex(CATALOG_MESSAGE)

    def _catalog_loaded(self, token: int, result: CatalogPage) -> None:
        if token != self._catalog_token:
            return  # the filters changed while it was on its way
        self._catalog_loading = False
        self.catalog_progress.hide()
        self._catalog_loaded_page = result.page
        # Pages shift when the source adds a show mid-scroll; skip repeats.
        known = {series.id for series in self.catalog_model.series}
        fresh = [series for series in result.series if series.id not in known]
        self._catalog_has_more = bool(result.has_more and result.series)
        self.catalog_model.append_series(fresh)
        for series in fresh:
            if series.poster:
                self._series_posters[series.id] = series.poster
        count = self.catalog_model.rowCount()
        total = max(result.total, count)
        self.catalog_summary.setText(f"{_thousands(total)} dizi" if total else "")
        if not count:
            filtered = any(self.catalog_filter_values().values())
            self.catalog_message_title.setText(
                "Bu filtrelere uyan dizi yok" if filtered else "Katalog boş"
            )
            self.catalog_message_text.setText(
                "Başka bir ülke, yıl ya da tür seç." if filtered else ""
            )
            self.catalog_retry.hide()
            self.catalog_stack.setCurrentIndex(CATALOG_MESSAGE)
            return
        self.catalog_stack.setCurrentIndex(CATALOG_GRID)
        if result.page == 1 and self.pages.currentIndex() == PAGE_CATALOG:
            self.catalog_view.setCurrentIndex(self.catalog_model.index(0))
        # A short page may not fill the window, so there's nothing to scroll.
        QTimer.singleShot(0, self._catalog_scrolled)

    def _unpause_catalog(self) -> None:
        self._catalog_paused = False

    def _catalog_scrolled(self, _value: int | None = None) -> None:
        """Load the next page near the end of the grid, and the posters on screen."""
        if self.pages.currentIndex() != PAGE_CATALOG:
            return  # a hidden grid has no real size; resume when it shows
        self._catalog_poster_timer.start()
        if self._catalog_paused:
            return
        bar = self.catalog_view.verticalScrollBar()
        margin = CATALOG_PREFETCH_ROWS * PosterDelegate.tile_size().height()
        if bar.value() >= bar.maximum() - margin:
            self._fetch_catalog_page()

    def _visible_catalog_rows(self) -> range:
        """Rows on screen plus one tile row either side."""
        tile = PosterDelegate.tile_size()
        viewport = self.catalog_view.viewport()
        columns = max(1, viewport.width() // tile.width())
        top = self.catalog_view.verticalScrollBar().value()
        first_line = max(0, top // tile.height() - 1)
        lines = viewport.height() // tile.height() + 3
        first = first_line * columns
        return range(first, min(self.catalog_model.rowCount(), first + lines * columns))

    def _load_visible_catalog_posters(self) -> None:
        for row in self._visible_catalog_rows():
            series = self.catalog_model.series_at(row)
            if series is not None and series.poster:
                self._load_poster(series.poster)

    def _catalog_clicked(self, index: QModelIndex) -> None:
        series = self.catalog_model.series_at(index.row())
        if series is not None:
            self._open_show(series, origin=PAGE_CATALOG)

    # ================================================================ show
    def _open_series(self, row: int) -> None:
        series = self.series_model.series_at(row)
        if series is not None:
            self._open_show(series, row=row)

    def _open_show(
        self,
        series: Series,
        row: int | None = None,
        focus: str | None = None,
        origin: int = PAGE_DISCOVER,
    ) -> None:
        """Open ``series``; ``origin`` is the section (Keşfet, Tüm diziler, Favoriler) it came from."""
        self._show_origin = origin
        # The other sections no longer hold this show page.
        if origin != PAGE_DISCOVER and self._discover_page == PAGE_SHOW:
            self._discover_page = PAGE_DISCOVER
        if origin != PAGE_CATALOG and self._catalog_page == PAGE_SHOW:
            self._catalog_page = PAGE_CATALOG
        if origin != PAGE_FAVORITES and self._favorites_page == PAGE_SHOW:
            self._favorites_page = PAGE_FAVORITES
        if origin == PAGE_CATALOG:
            self.back_button.setText("Tüm diziler")
        elif origin == PAGE_FAVORITES:
            self.back_button.setText("Favoriler")
        else:
            in_results = self.discover_stack.currentIndex() == DISCOVER_RESULTS
            self.back_button.setText("Sonuçlar" if in_results else "Keşfet")
        loaded = not self._loading_episodes and self.episode_model.episodes
        if self._show is not None and series.id == self._show.id and loaded:
            if focus:
                self._focus_episode(focus)
            self.show_page(PAGE_SHOW)  # already open
            return
        self._pending_focus = focus
        self._show = series
        self._series_token += 1
        token = self._series_token
        self.episode_model.set_episodes([])
        self.season_switch.hide()
        self._episodes_loading(True)
        self._render_show(series)
        self.show_page(PAGE_SHOW)
        self._in_background(self._load_episodes, token, series)
        self._in_background(self._load_details, token, row, series)

    def _render_show(self, series: Series) -> None:
        image = self._posters.get(series.poster or "")
        self.hero.set_image(image)
        self.poster_view.set_poster(image, series.title)
        self.show_title.setText(series.title)
        self._render_show_meta(series)
        self._render_show_tags(series)
        # Details arriving for the open show keep it expanded.
        if series.id != self._description_of:
            self._description_expanded = False
        self._description_of = series.id
        self._description = description_text(series.description)
        self._render_description()
        self._refresh_show_accent()
        self._refresh_episode_header()
        if series.poster:
            self._load_poster(series.poster)

    def _render_show_meta(self, series: Series) -> None:
        kind = description_text(series.kind)
        self.show_kind.setText(kind)
        self.show_kind.setVisible(bool(kind))
        parts = [date_text(series.released) or (str(series.year) if series.year else "")]
        country = description_text(series.country)
        flag = description_text(series.flag)
        parts.append(f"{flag} {country}".strip() if country else "")
        self.show_meta.setText("  ·  ".join(part for part in parts if part))
        self.show_meta.setVisible(bool(self.show_meta.text()))

    def _render_show_tags(self, series: Series) -> None:
        layout = self._show_tags_layout
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        genres = [description_text(genre) for genre in series.genres or []]
        genres = [genre for genre in genres if genre][:SHOW_TAG_LIMIT]
        clickable = self.connector.can_browse()
        for genre in genres:
            tag = QPushButton(genre)
            tag.setProperty("kind", "tag")
            tag.setFont(ui_font(12, QFont.Weight.DemiBold))
            if clickable:
                tag.setCursor(Qt.CursorShape.PointingHandCursor)
                tag.setToolTip(f"Tüm {genre} diziler")
                tag.clicked.connect(lambda _checked=False, g=genre: self.filter_catalog_by_genre(g))
            else:
                tag.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            layout.addWidget(tag)
        layout.addStretch(1)
        self.show_tags.setVisible(bool(genres))

    def show_tag_buttons(self) -> list[QPushButton]:
        """The open show's genre tags, in order."""
        layout = self._show_tags_layout
        return [
            widget
            for index in range(layout.count())
            if isinstance(widget := layout.itemAt(index).widget(), QPushButton)
        ]

    def _render_description(self) -> None:
        description = self._description
        long = len(description) > DESCRIPTION_LIMIT
        if long and not self._description_expanded:
            description = description[: DESCRIPTION_LIMIT - 1].rsplit(" ", 1)[0] + "…"
        self.show_description.setText(description)
        self.show_description.setVisible(bool(description))
        self.description_toggle.setVisible(long)
        self.description_toggle.setText(
            "Daha az göster" if self._description_expanded else "Devamını göster"
        )
        self._refresh_description_toggle_icon()

    def _refresh_description_toggle_icon(self) -> None:
        name = "less" if self._description_expanded else "more"
        self.description_toggle.setIcon(icons.icon(name, self.show_accent))

    def _toggle_description(self) -> None:
        self._description_expanded = not self._description_expanded
        self._render_description()

    def _load_details(self, token: int, row: int | None, series: Series) -> None:
        try:
            detailed = self.connector.details(series)
        except Exception:  # noqa: BLE001 - search data is still shown
            return
        if isinstance(detailed, Series):
            self._dispatch(self._apply_details, token, row, series, detailed)

    def _apply_details(
        self, token: int, row: int | None, original: Series, detailed: Series
    ) -> None:
        if row is not None and self.series_model.series_at(row) is original:
            self.series_model.replace(row, detailed)
        if detailed.poster:
            self._series_posters[detailed.id] = detailed.poster
        self._update_favorite(detailed)
        if token != self._series_token or self._show is not original:
            return
        self._show = detailed
        self._render_show(detailed)

    # ----------------------------------------------------------- favorites
    def is_favorite(self, series_id: str | None) -> bool:
        return any(item.id == series_id for item in self.favorites)

    def toggle_favorite(self) -> None:
        """Add the open show to Favoriler, or take it out."""
        if self._show is None:
            return
        if self.is_favorite(self._show.id):
            self.remove_favorite(self._show.id)
        else:
            self.add_favorite(self._show)

    def _favorite_shortcut(self) -> None:
        if self.pages.currentIndex() == PAGE_SHOW:
            self.toggle_favorite()

    def add_favorite(self, series: Series) -> None:
        if self.is_favorite(series.id):
            return
        self.favorites.insert(0, series)  # newest first
        if series.poster:
            self._series_posters[series.id] = series.poster
        self._favorites_changed()
        self.notify(f"{series.title} favorilere eklendi")

    def remove_favorite(self, series_id: str) -> None:
        removed = [item for item in self.favorites if item.id == series_id]
        if not removed:
            return
        self.favorites = [item for item in self.favorites if item.id != series_id]
        self._favorites_changed()
        self.notify(f"{removed[0].title} favorilerden çıkarıldı")

    def _update_favorite(self, series: Series) -> None:
        """Keep a favourite's saved title, poster and details current."""
        for index, item in enumerate(self.favorites):
            if item.id == series.id:
                if item != series:
                    self.favorites[index] = series
                    self._favorites_changed()
                return

    def _favorites_changed(self) -> None:
        self._persist_favorites()
        self._refresh_favorites()
        self._refresh_favorite_button()
        if self.pages.currentIndex() == PAGE_FAVORITES:
            self._load_favorite_posters()

    def _persist_favorites(self) -> None:
        try:
            save_favorites(self.favorites, self._favorites_file)
        except OSError as exc:
            self.notify(f"Favoriler kaydedilemedi: {exc}", "error")

    def _refresh_favorites(self) -> None:
        current = self.favorites_model.series_at(self.favorites_view.currentIndex().row())
        self.favorites_model.set_series(self.favorites)
        count = len(self.favorites)
        self.favorites_summary.setText(f"{count} dizi" if count else "")
        self.favorites_summary.setVisible(bool(count))
        self.favorites_stack.setCurrentIndex(FAVORITES_GRID if count else FAVORITES_EMPTY)
        if count:
            # Keep the cursor on the same show, or near where one was removed.
            ids = [item.id for item in self.favorites]
            row = ids.index(current.id) if current is not None and current.id in ids else 0
            self.favorites_view.setCurrentIndex(self.favorites_model.index(row))

    def _refresh_favorite_button(self) -> None:
        on = self._show is not None and self.is_favorite(self._show.id)
        self.favorite_button.setChecked(on)
        self.favorite_button.setText("Favorilerde" if on else "Favorilere ekle")
        p = self.palette_
        accent = self.show_accent
        color = accent if on else p.text
        self.favorite_button.setIcon(icons.icon("heart-filled" if on else "heart", color))
        self.favorite_button.setStyleSheet(
            "QPushButton {"
            f" background: {argb(p.text, 0.08)}; color: {p.text};"
            f" border: 2px solid {argb(p.text, 0.2)}; border-radius: 12px;"
            " padding: 12px 20px 12px 16px; font-size: 15px; font-weight: 600; }"
            f"QPushButton:hover {{ background: {argb(p.text, 0.14)}; }}"
            f"QPushButton:focus {{ border-color: {p.text}; }}"
            f"QPushButton:checked {{ color: {accent.name()};"
            f" border-color: {argb(accent, 0.55)}; background: {argb(accent, 0.12)}; }}"
            f"QPushButton:checked:hover {{ background: {argb(accent, 0.2)}; }}"
        )

    def _load_favorite_posters(self) -> None:
        for series in self.favorites:
            if series.poster:
                self._load_poster(series.poster)

    def _favorite_clicked(self, index: QModelIndex) -> None:
        series = self.favorites_model.series_at(index.row())
        if series is not None:
            self._open_show(series, origin=PAGE_FAVORITES)

    def _favorites_menu(self, position: QPoint) -> None:
        series = self.favorites_model.series_at(self.favorites_view.indexAt(position).row())
        if series is None:
            return
        menu = QMenu(self)
        menu.addAction("Aç", lambda: self._open_show(series, origin=PAGE_FAVORITES))
        menu.addAction("Favorilerden çıkar", lambda: self.remove_favorite(series.id))
        menu.exec(self.favorites_view.viewport().mapToGlobal(position))

    # ------------------------------------------------------------- posters
    def _load_poster(self, url: str) -> None:
        if url in self._posters:
            self._posters.move_to_end(url)  # still in use; evict others first
            return
        if url in self._posters_in_flight:
            return
        self._posters_in_flight.add(url)
        self._in_background(self._fetch_poster, url)

    def _fetch_poster(self, url: str) -> None:
        with self._poster_slots:
            try:
                data = self.connector.fetch_image(url)
            except Exception:  # noqa: BLE001 - the tile keeps its placeholder
                data = b""
        image = QImage()
        if not data or not image.loadFromData(data):
            self._dispatch(self._posters_in_flight.discard, url)
            return
        if image.height() > POSTER_MAX_HEIGHT:
            image = image.scaledToHeight(
                POSTER_MAX_HEIGHT, Qt.TransformationMode.SmoothTransformation
            )
        self._dispatch(self._poster_loaded, url, image)

    def _poster_loaded(self, url: str, image: QImage) -> None:
        self._posters_in_flight.discard(url)
        self._posters[url] = image
        while len(self._posters) > POSTER_CACHE_SIZE:
            self._posters.popitem(last=False)
        self.series_model.poster_ready(url)
        self.catalog_model.poster_ready(url)
        self.favorites_model.poster_ready(url)
        self.new_model.poster_ready(url)
        self.job_model.repaint_all()
        if self._show is not None and self._show.poster == url:
            self.hero.set_image(image)
            self.poster_view.set_poster(image, self._show.title)
            self._refresh_show_accent()

    def _poster_for_job(self, job: DownloadJob) -> QImage | None:
        url = self._series_posters.get(job.episode.series_id or "")
        return self._posters.get(url) if url else None

    # ------------------------------------------------------------ episodes
    def _load_episodes(self, token: int, series: Series) -> None:
        try:
            episodes = self.connector.episodes(series)
        except NotImplementedError as exc:
            self._dispatch(
                self._episodes_failed, token, f"Bu kaynak bölümleri listeleyemiyor: {exc}"
            )
            return
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            self._dispatch(self._episodes_failed, token, f"Bölümler yüklenemedi: {exc}")
            return
        self._dispatch(self._show_episodes, token, episodes)

    def _episodes_failed(self, token: int, message: str) -> None:
        if token != self._series_token:
            return
        self._episodes_loading(False)
        self.episodes_message.setText(
            f"{message}\n\nSonuçlara dönüp diziyi yeniden açarak tekrar deneyebilirsin."
        )
        self._show_episode_message(True)
        self.notify(message, "error")

    def _show_episodes(self, token: int, episodes: list[Episode]) -> None:
        if token != self._series_token:
            return
        self.episode_model.set_episodes(episodes)
        self._episodes_loading(False)
        seasons = self.episode_model.seasons()
        self.season_switch.set_options([(season, f"Sezon {season}") for season in seasons])
        self.season_switch.set_current(self.episode_model.season)
        self.season_switch.setVisible(len(seasons) > 1)
        if not episodes:
            self.episodes_message.setText("Bu dizide indirilebilir bölüm bulunamadı.")
        self._show_episode_message(not episodes)
        if episodes:
            self.episodes.setCurrentIndex(self.episode_model.index(0))
        self._refresh_downloaded_marks()
        if self._pending_focus:
            self._focus_episode(self._pending_focus)
            self._pending_focus = None
        self._refresh_episode_header()

    def _focus_episode(self, episode_id: str) -> None:
        """Select only ``episode_id``, on its season, and bring it into view."""
        row = self.episode_model.focus(episode_id)
        if row is None:
            return  # not in this list; keep the default selection
        self.season_switch.set_current(self.episode_model.season)
        index = self.episode_model.index(row)
        self.episodes.setCurrentIndex(index)
        self.episodes.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
        self._refresh_episode_header()

    def _episodes_loading(self, loading: bool) -> None:
        self._loading_episodes = loading
        self.episodes_progress.setVisible(loading)
        if loading:
            self.episodes_message.setText("Bölümler yükleniyor")
            self._show_episode_message(True)
        self._refresh_episode_header()

    def _show_episode_message(self, show: bool) -> None:
        self.episodes_message.setVisible(show)
        self.episodes.setVisible(not show)

    def _season_changed(self, season: int) -> None:
        self.season_switch.set_current(season)
        self.episode_model.set_season(season)
        self.episodes.setCurrentIndex(self.episode_model.index(0))
        self._refresh_episode_header()

    def _refresh_episode_header(self) -> None:
        model = self.episode_model
        total = len(model.episodes)
        seasons = len(model.seasons())
        count = f"{total} bölüm" + (f", {seasons} sezon" if seasons > 1 else "")
        self.episodes_count.setText(count if total else "")
        self.select_toggle.setVisible(bool(model.visible))
        self.select_toggle.setText(
            "Seçimi temizle" if model.visible_all_selected() else "Tümünü seç"
        )
        chosen = len(model.selected)
        if self._loading_episodes:
            label, enabled = "Bölümler yükleniyor", False
        elif not total:
            label, enabled = "İndirilecek bölüm yok", False
        elif not chosen:
            label, enabled = "Bölüm seç", False
        else:
            label, enabled = f"{chosen} bölümü indir", True
        self.download_button.setText(label)
        self.download_button.setEnabled(enabled)

    def _toggle_episode_at(self, row: int) -> None:
        self.episode_model.toggle(row)
        self._refresh_episode_header()

    def toggle_all(self) -> None:
        model = self.episode_model
        model.set_visible_selected(not model.visible_all_selected())
        self._refresh_episode_header()

    def _download_selected(self) -> None:
        if self.pages.currentIndex() != PAGE_SHOW:
            return
        chosen = self.episode_model.chosen()
        if not chosen:
            self.notify("Önce indirilecek bölümleri seç", "warning")
            return
        if self._show is not None and self._show.poster:
            self._series_posters[self._show.id] = self._show.poster
        self.manager.add_episodes(chosen)
        self._save_queue()
        running = self.manager.is_running
        self._start_downloads(quiet=True)
        self._refresh_downloads()
        if running:
            self.notify(f"{len(chosen)} bölüm sıraya eklendi")
        else:
            self.notify(f"{len(chosen)} bölüm indiriliyor")

    # =========================================================== downloads
    def _start_downloads(self, quiet: bool = False) -> None:
        try:
            Path(self.settings.download_dir).expanduser().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.notify(f"İndirme klasörü oluşturulamadı: {exc}", "error")
            return
        running = self.manager.is_running
        # While downloads run this only fills free slots; workers pick up the
        # rest of the queue as they finish.
        started = self.manager.start()
        if running:
            if not quiet:
                self.notify("İndirmeler zaten sürüyor", "warning")
            return
        if not started:
            if not quiet:
                self.notify("Sırada bekleyen bölüm yok", "warning")
            return
        self._save_queue()
        self._refresh_downloads()

    def _cancel_downloads(self) -> None:
        if not self.manager.is_running:
            self.notify("Şu an inen bir bölüm yok", "warning")
            return
        self.manager.cancel()
        self.notify("İndirmeler durduruluyor")

    def _retry_downloads(self) -> None:
        count = self.manager.retry_failed()
        self._save_queue()
        self._start_downloads(quiet=True)
        self._refresh_downloads()
        self.notify(f"{count} bölüm yeniden indiriliyor")

    def _clear_downloads(self) -> None:
        count = self.manager.clear_finished()
        self._save_queue()
        self._refresh_downloads()
        self.notify(f"{count} bölüm listeden kaldırıldı")

    def _job_updated(self, job: DownloadJob) -> None:
        self._dispatch(self._apply_job_update, job)

    def _save_queue(self) -> None:
        """Remember unfinished jobs so quitting mid-download loses nothing."""
        try:
            save_queue(list(self.manager.jobs), self.manager.is_running, self._queue_file)
        except OSError:
            pass

    def _selected_job(self) -> DownloadJob | None:
        return self.job_model.job_at(self.downloads.currentIndex().row())

    def _refresh_downloads(self) -> None:
        selected = self._selected_job()
        self.job_model.set_jobs(self.manager.jobs)
        row = self.job_model.row_of(selected) if selected is not None else None
        if row is not None:
            self.downloads.setCurrentIndex(self.job_model.index(row))
        self.downloads_stack.setCurrentIndex(0 if self.manager.jobs else 1)
        self._show_job_error()
        self._refresh_download_summary()

    def _apply_job_update(self, job: DownloadJob) -> None:
        if job.is_finished:
            self._save_queue()
            if job.status is JobStatus.DONE:
                self._refresh_downloaded_marks()
        if not self.job_model.job_changed(job):
            self._refresh_downloads()
            return
        if job is self._selected_job():
            self._show_job_error()
        self._refresh_download_summary()

    def _show_job_error(self) -> None:
        job = self._selected_job()
        if job is None or not job.error:
            self.error_box.hide()
            return
        episode = job.episode
        self.error_title.setText(
            f"{episode.series_title}, {episode.episode}. bölüm neden indirilemedi"
        )
        self.error_text.setPlainText(strip_ansi(job.error).strip())
        self.error_box.show()

    def _download_activated(self, index: QModelIndex) -> None:
        job = self.job_model.job_at(index.row())
        if job is not None and job.status is JobStatus.DONE:
            self._play_job(job)

    def _downloads_menu(self, position: QPoint) -> None:
        job = self.job_model.job_at(self.downloads.indexAt(position).row())
        if job is None:
            return
        menu = QMenu(self)
        if job.status is JobStatus.DONE:
            menu.addAction("İzle", lambda: self._play_job(job))
        menu.addAction("Klasörü aç", lambda: self._open_folder(job.dest.parent))
        if job.error:
            menu.addAction(
                "Hatayı kopyala",
                lambda: QGuiApplication.clipboard().setText(strip_ansi(job.error or "")),
            )
        menu.exec(self.downloads.viewport().mapToGlobal(position))

    # ============================================================ playback
    def _connector_can_stream(self) -> bool:
        try:
            return bool(self.connector.can_stream())
        except Exception:  # noqa: BLE001 - connector is user code
            return False

    def _local_file(self, episode: Episode) -> Path | None:
        """The episode's file on disk: from this session's jobs, or by its usual name."""
        for job in self.manager.jobs:
            if job.episode.id == episode.id and job.status is JobStatus.DONE and job.dest.is_file():
                return job.dest
        folder = Path(self.settings.download_dir).expanduser()
        for include_title in (True, False):
            path = dest_path(folder, episode, include_title=include_title)
            # yt-dlp keeps the source's container when there's nothing to
            # merge, so an episode planned as .mkv may be saved as .mp4.
            for extension in VIDEO_EXTENSIONS:
                candidate = path.with_suffix(extension)
                if candidate.is_file():
                    return candidate
        return None

    def _refresh_downloaded_marks(self) -> None:
        model = self.episode_model
        model.set_downloaded({e.id for e in model.episodes if self._local_file(e) is not None})

    def _play_row(self, row: int) -> None:
        episode = self.episode_model.episode_at(row)
        if episode is not None:
            self.play_episode(episode)

    def _play_job(self, job: DownloadJob | None) -> None:
        if job is None:
            return
        if job.dest.is_file():
            self.play_episode(job.episode, job.dest)
        else:
            self.notify(f"Dosya bulunamadı: {job.dest}", "error")

    def play_episode(self, episode: Episode, path: Path | None = None) -> None:
        """Open the player on ``episode``: its file if downloaded, else its stream."""
        path = path or self._local_file(episode)
        if path is None and not self.episode_model.can_stream:
            self.notify(
                "Bu bölüm henüz indirilmedi ve bu kaynak doğrudan izlemeyi desteklemiyor",
                "warning",
            )
            return
        self._play_token += 1
        token = self._play_token
        self._playing = episode
        self._last_stream = None
        if self.pages.currentIndex() != PAGE_PLAYER:
            self._page_before_player = self.pages.currentIndex()
        url = self._series_posters.get(episode.series_id or "")
        poster = self._posters.get(url) if url else None
        self.player_view.prepare(
            episode.series_title,
            episode_label(episode),
            # The player is always dark, so the colour is tuned for Gece.
            themes.poster_accent(poster, themes.GECE),
            self._next_episode(episode) is not None,
        )
        self.player_view.preferred_language = normalize_language(self.settings.subtitle_language)
        self.player_view.preferred_audio = normalize_language(self.settings.audio_language)
        self.show_page(PAGE_PLAYER)
        if path is not None:
            # A local file the player can't decode can still go to the desktop's app.
            self.player_view.play(QUrl.fromLocalFile(str(path)), can_open_externally=True)
            # Subtitles saved next to the download; tracks inside it Qt finds itself.
            self.player_view.add_subtitles(load_sidecars(path))
            return
        self._in_background(self._resolve_stream, token, episode)

    def _resolve_stream(self, token: int, episode: Episode) -> None:
        try:
            stream = self.connector.stream(episode)
        except Exception as exc:  # noqa: BLE001 - surfaced in the player
            self._dispatch(self._stream_failed, token, str(exc) or exc.__class__.__name__)
            return
        if not isinstance(stream, Stream) or not stream.url:
            self._dispatch(self._stream_failed, token, "Kaynak oynatılacak bir adres vermedi")
            return
        self._dispatch(self._stream_ready, token, stream)

    def _stream_ready(self, token: int, stream: Stream) -> None:
        if token != self._play_token or self.pages.currentIndex() != PAGE_PLAYER:
            return  # closed, or another episode was started meanwhile
        self._last_stream = stream
        if self._proxy is None:
            self._proxy = StreamProxy()
        url = self._proxy.url_for(stream)
        self.player_view.play(QUrl(url), can_open_externally=find_player() is not None)
        self._in_background(self._load_stream_subtitles, token, url)

    def _load_stream_subtitles(self, token: int, url: str) -> None:
        proxy = self._proxy
        if proxy is None:
            return
        sources = proxy.subtitle_sources(url)
        _report_subtitles(sources)
        if not sources:
            return
        tracks = [SubtitleTrack(source.name, source.language) for source in sources]
        # Shown now, filled as they load: a long episode's subtitles come in
        # hundreds of pieces.
        self._dispatch(self._stream_subtitles_ready, token, tracks)
        preferred = normalize_language(self.settings.subtitle_language)
        pairs = sorted(
            zip(sources, tracks, strict=True),
            key=lambda pair: normalize_language(pair[0].language) != preferred,
        )
        for source, track in pairs:
            if token != self._play_token:
                return  # the player moved on
            loaded, failed = proxy.load_subtitles(url, source, track)
            print(
                f"[altyazı] {track.label}: {len(track.cues)} satır"
                + (f", {failed} parça alınamadı" if failed else ""),
                file=sys.stderr,
                flush=True,
            )

    def _stream_subtitles_ready(self, token: int, tracks) -> None:
        if token == self._play_token and self.pages.currentIndex() == PAGE_PLAYER:
            self.player_view.add_subtitles(tracks)

    def _audio_language_chosen(self, language: str) -> None:
        if language != self.settings.audio_language:
            self.settings.audio_language = language
            self._persist_settings()
            self._show_language_settings()

    def _subtitle_language_chosen(self, language: str) -> None:
        if language != self.settings.subtitle_language:
            self.settings.subtitle_language = language
            self._persist_settings()
            self._show_language_settings()

    def _stream_failed(self, token: int, message: str) -> None:
        if token == self._play_token and self.pages.currentIndex() == PAGE_PLAYER:
            self.player_view.show_error("Bölüm açılamadı", message)

    def _next_episode(self, episode: Episode) -> Episode | None:
        """The next playable episode of the open show, in list order."""
        episodes = self.episode_model.episodes
        ids = [e.id for e in episodes]
        if episode.id not in ids:
            return None
        for candidate in episodes[ids.index(episode.id) + 1 :]:
            if self.episode_model.can_stream or self._local_file(candidate) is not None:
                return candidate
        return None

    def _play_next(self) -> None:
        upcoming = self._next_episode(self._playing) if self._playing else None
        if upcoming is not None:
            self.play_episode(upcoming)

    def _retry_playback(self) -> None:
        if self._playing is not None:
            self.play_episode(self._playing)

    def _open_externally(self) -> None:
        """When Qt can't play something, hand it to the desktop's own player."""
        episode = self._playing
        if episode is None:
            return
        path = self._local_file(episode)
        if path is not None:
            if not open_with_system(path):
                self.notify("Bu dosyayı açacak bir uygulama bulunamadı", "error")
            return
        player = find_player()
        if player is None or self._last_stream is None:
            self.notify("Harici oynatma için mpv ya da VLC gerekli", "error")
            return
        try:
            launch(stream_command(player, self._last_stream, _media_title(episode)))
        except OSError as exc:
            self.notify(f"Oynatıcı başlatılamadı: {exc}", "error")

    def _player_closed(self) -> None:
        self.show_page(self._page_before_player)

    def _leave_player(self) -> None:
        self._play_token += 1  # a stream still resolving must not start playing
        self._playing = None
        self._last_stream = None
        if self.player_view.fullscreen:
            self.player_view.toggle_fullscreen()
        self.player_view.stop()
        if self._proxy is not None:
            self._proxy.forget()

    def _set_fullscreen(self, on: bool) -> None:
        if on:
            self._was_maximized = self.isMaximized()
            self.showFullScreen()
        elif self._was_maximized:
            self.showMaximized()
        else:
            self.showNormal()

    def _open_folder(self, folder: Path) -> None:
        folder = Path(folder).expanduser()
        if not folder.is_dir():
            self.notify(f"Klasör henüz oluşmadı: {folder}", "warning")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _counts(self) -> dict[JobStatus, int]:
        counts = {status: 0 for status in JobStatus}
        for job in self.manager.jobs:
            counts[job.status] += 1
        return counts

    def _refresh_download_summary(self) -> None:
        jobs = self.manager.jobs
        counts = self._counts()
        running = self.manager.is_running
        downloading = counts[JobStatus.RUNNING]
        queued = counts[JobStatus.QUEUED]
        done = counts[JobStatus.DONE]
        failed = counts[JobStatus.FAILED]

        parts: list[str] = []
        if running or downloading:
            parts.append(f"{downloading} bölüm iniyor")
            if queued:
                parts.append(f"{queued} bölüm sırada")
        elif queued:
            parts.append(f"{queued} bölüm başlamayı bekliyor")
        if done:
            parts.append(f"{done} bölüm indirildi")
        if failed:
            parts.append(f"{failed} bölüm indirilemedi")
        self.download_summary.setText(", ".join(parts))

        overall = sum(job.progress for job in jobs) / len(jobs) if jobs else 0.0
        self.overall_progress.setValue(round(overall * 1000))
        self.overall_progress.setVisible(bool(jobs))

        finished = done + failed + counts[JobStatus.CANCELLED]
        self.start_button.setVisible(not running and queued > 0)
        self.cancel_button.setVisible(running)
        self.retry_button.setVisible(failed > 0)
        self.clear_button.setVisible(finished > 0)
        self.nav_downloads.set_badge(downloading + queued)
        self._refresh_mini_status()

    def _refresh_mini_status(self) -> None:
        """Sidebar progress; only there while something is downloading or waiting."""
        counts = self._counts()
        jobs = self.manager.jobs
        active = counts[JobStatus.RUNNING] + counts[JobStatus.QUEUED]
        self.mini_status.setVisible(bool(active))
        if not active:
            return
        overall = sum(job.progress for job in jobs) / len(jobs)
        if self.manager.is_running:
            self.mini_title.setText(f"{counts[JobStatus.RUNNING] or active} bölüm iniyor")
        else:
            self.mini_title.setText(f"{active} bölüm bekliyor")
        self.mini_bar.setValue(round(overall * 1000))
        self.mini_detail.setText(f"%{overall * 100:.0f} tamamlandı")
        self.mini_status.setToolTip("İndirilenler'e git")

    # ============================================================ settings
    def _load_settings_into_form(self) -> None:
        self.download_dir.setText(str(self.settings.download_dir))
        self.concurrency.blockSignals(True)
        self.concurrency.setMaximum(max(MAX_CONCURRENCY, self.settings.concurrency))
        self.concurrency.setValue(self.settings.concurrency)
        self.concurrency.blockSignals(False)
        self._show_concurrency(self.settings.concurrency)
        self.include_title.blockSignals(True)
        self.include_title.setChecked(self.settings.include_episode_title)
        self.include_title.blockSignals(False)
        self._refresh_filename_preview()
        self.theme_switch.set_current(themes.canonical(self.settings.theme))
        self._show_language_settings()
        self._refresh_settings_info()

    def _show_language_settings(self) -> None:
        audio = normalize_language(self.settings.audio_language)
        self.audio_switch.set_options(_language_options(AUDIO_CHOICES, audio, "Orijinal"))
        self.audio_switch.set_current(audio)
        subtitle = normalize_language(self.settings.subtitle_language)
        self.subtitle_switch.set_options(_language_options(SUBTITLE_CHOICES, subtitle, "Kapalı"))
        self.subtitle_switch.set_current(subtitle)

    def _refresh_settings_info(self) -> None:
        target = self._config_file or config_path()
        self.settings_info.setText(f"Ayarlar dosyası: {target}")

    def _refresh_filename_preview(self) -> None:
        sample = Episode(
            id="sample", series_title="Dizi Adı", season=1, episode=2, title="Bölüm Adı"
        )
        name = dest_path(Path("."), sample, include_title=self.include_title.isChecked()).name
        self.filename_preview.setText(f"Örnek: {name}")

    def _show_concurrency(self, value: int) -> None:
        self.concurrency_value.setText(f"{value} bölüm")

    def _concurrency_changed(self, value: int) -> None:
        self._show_concurrency(value)
        self._settings_timer.start()

    def _include_title_changed(self, _checked: bool) -> None:
        self._refresh_filename_preview()
        self._save_settings(quiet=True)

    def _download_dir_edited(self) -> None:
        if self.download_dir.text().strip() != str(self.settings.download_dir):
            self._save_settings()

    def _browse_download_dir(self) -> None:
        start = self.download_dir.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "İndirme klasörünü seç", start)
        if chosen:
            self.download_dir.setText(chosen)
            self._save_settings()

    def _save_settings(self, quiet: bool = False) -> bool:
        directory = self.download_dir.text().strip()
        if not directory:
            self.notify("İndirme klasörü boş olamaz; önceki klasör geri getirildi", "error")
            self.download_dir.setText(str(self.settings.download_dir))
            return False
        target = Path(directory).expanduser()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.notify(f"Klasör oluşturulamadı: {exc}", "error")
            return False
        changed_dir = target != self.settings.download_dir
        self.settings.download_dir = target
        self.settings.concurrency = self.concurrency.value()
        self.settings.include_episode_title = self.include_title.isChecked()
        if not self._persist_settings():
            return False
        self.connector.settings = self.settings
        self.manager.settings = self.settings
        if self.manager.is_running:
            self.manager.start()  # a higher concurrency gets its slots now
        self.download_dir.setText(str(target))
        self._refresh_mini_status()
        if changed_dir:
            self._refresh_downloaded_marks()
        if changed_dir:
            self.notify(f"Yeni bölümler {target} klasörüne inecek")
        elif not quiet:
            self.notify("Ayarlar kaydedildi")
        return True

    def _persist_settings(self) -> bool:
        try:
            save_settings(self.settings, self._config_file)
        except OSError as exc:
            self.notify(f"Ayarlar kaydedilemedi: {exc}", "error")
            return False
        return True


# ------------------------------------------------------------------ helpers
def _report_subtitles(sources) -> None:
    """Say in the terminal what subtitles a stream came with, found or not."""
    listed = [s for s in sources if s.playlist]
    files = [s for s in sources if not s.playlist]
    if not sources:
        message = (
            "bu yayında altyazı bulunamadı: oynatma listesinde altyazı yok ve "
            "bağlayıcı altyazı dosyası vermedi"
        )
    else:
        names = ", ".join(f"{s.name} ({s.language or '?'})" for s in sources)
        message = (
            f"oynatma listesinde {len(listed)}, bağlayıcıdan {len(files)} altyazı: {names}"
        )
    print(f"[altyazı] {message}", file=sys.stderr, flush=True)


def _media_title(episode: Episode) -> str:
    title = f"{episode.series_title} {episode_code(episode)}"
    return f"{title} {episode.title}" if episode.title else title


def _language_options(choices: tuple[str, ...], current: str, none_label: str):
    """The languages offered in settings, plus one picked in the player; "" last."""
    codes = list(choices)
    if current and current not in codes:
        codes.append(current)
    return [(code, language_label(code)) for code in codes] + [("", none_label)]


def _section(text: str) -> QLabel:
    label = QLabel(text)
    label.setProperty("role", "section")
    return label


def _help(text: str) -> QLabel:
    label = plain_label(text, "muted")
    label.setWordWrap(True)
    return label


def _action_button(text: str, icon_name: str, tooltip: str) -> QPushButton:
    button = QPushButton(text)
    button.icon_name = icon_name
    button.setToolTip(tooltip)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


def _accent_style(accent: QColor, palette: Palette, large: bool = False) -> str:
    """A filled button in ``accent``: the show's colour or the marquee amber."""
    ink = on_color(accent).name()
    hover = mix(accent, "#ffffff" if palette.dark else "#000000", 0.12).name()
    padding = "12px 24px 12px 20px" if large else "8px 16px"
    size = 15 if large else 14
    radius = 12 if large else 10
    return f"""
QPushButton {{
    background: {accent.name()}; color: {ink}; border: 2px solid transparent;
    border-radius: {radius}px; padding: {padding}; font-size: {size}px; font-weight: 600;
}}
QPushButton:hover {{ background: {hover}; }}
QPushButton:focus {{ border-color: {palette.text}; }}
QPushButton:disabled {{ background: {palette.raised}; color: {palette.muted}; }}
"""


def _thousands(value: int) -> str:
    """7035 -> "7.035", Turkish style."""
    return f"{value:,}".replace(",", ".")
