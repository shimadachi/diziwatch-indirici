"""The in-app video player: Qt Multimedia (FFmpeg) on a full-window black stage."""

from __future__ import annotations

import sys
from importlib.resources import files

from PySide6.QtCore import (
    QEvent,
    QLocale,
    QObject,
    QPoint,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
)
from PySide6.QtMultimedia import (
    QAudioOutput,
    QMediaDevices,
    QMediaMetaData,
    QMediaPlayer,
    QVideoFrame,
    QVideoSink,
)
from PySide6.QtQml import QQmlComponent
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from series_dl.gui import icons
from series_dl.gui.subtitles import SubtitleTrack, clean_text, language_label, normalize_language
from series_dl.gui.theme import display_font, heading_font, mix, on_color, ui_font
from series_dl.gui.widgets import plain_label

VIDEO_QML = files("series_dl.gui").joinpath("resources/video.qml")
SEEK_STEP_MS = 10_000
VOLUME_STEP = 0.05
HIDE_AFTER_MS = 2500
# A video that has "played" this long without a single frame is not coming.
NO_FRAMES_MS = 15_000
TOP_HEIGHT = 92
BOTTOM_HEIGHT = 118
WHITE = QColor("#ffffff")
MUTED = QColor(255, 255, 255, 170)

STATE_IDLE, STATE_LOADING, STATE_PLAYING, STATE_ENDED, STATE_ERROR = range(5)


def format_time(ms: int) -> str:
    seconds = max(0, ms) // 1000
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


class VideoSurface(QWidget):
    """The current frame letterboxed on black; the controls sit on top.

    Qt Quick's VideoOutput draws the frames, so the graphics card converts and
    scales them: done with QPainter, that took the GUI thread 5-20 ms a frame.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # The player plays into this sink, and its frames go on to the
        # VideoOutput's. Fed by the player directly, VideoOutput would also
        # draw the subtitles Qt finds in the file, over the app's own.
        self.sink = QVideoSink(self)
        self.sink.videoFrameChanged.connect(self._frame_changed)
        self.frames = 0
        self.dimmed = False  # behind "Bölüm bitti" and errors

        self.view = QQuickWidget(self)
        self.view.setResizeMode(QQuickWidget.ResizeMode.SizeRootObjectToView)
        self.view.setClearColor(Qt.GlobalColor.black)
        # Clicks and the pointer belong to the surface, which PlayerView watches.
        self.view.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.view.setSource(QUrl.fromLocalFile(str(VIDEO_QML)))
        self._root = self.view.rootObject()
        if self._root is None:
            # A broken install: the app still works, playback shows no picture.
            for error in self.view.errors():
                print(f"[görüntü] {error.toString()}", file=sys.stderr, flush=True)
            self.output = QVideoSink(self)
        else:
            self.output = self._root.property("videoSink")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)

    def _frame_changed(self, frame: QVideoFrame) -> None:
        # The decoder sends an empty frame when playback stops; keep the last
        # picture instead, so the end of an episode doesn't cut to black.
        if not frame.isValid():
            return
        self.frames += 1
        self.output.setVideoFrame(frame)

    def set_dimmed(self, dimmed: bool) -> None:
        self.dimmed = dimmed
        if self._root is not None:
            self._root.setProperty("dimmed", dimmed)

    def clear(self) -> None:
        self.frames = 0
        self.output.setVideoFrame(QVideoFrame())


class SeekBar(QSlider):
    """A progress bar you can click anywhere on, not only drag by its handle."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setMouseTracking(True)

    def value_at(self, x: float) -> int:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        style = self.style()
        groove = style.subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderGroove, self
        )
        handle = style.subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self
        )
        span = max(1, groove.width() - handle.width())
        offset = round(x) - groove.x() - handle.width() // 2
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), offset, span)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > 0:
            # Jump the handle under the pointer first; the default press then
            # grabs it, so a click seeks and a press-and-drag scrubs.
            self.setValue(self.value_at(event.position().x()))
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        super().mouseMoveEvent(event)
        if self.maximum() > 0 and self.isEnabled():
            value = self.value_at(event.position().x())
            QToolTip.showText(event.globalPosition().toPoint(), format_time(value), self)


class SubtitleOverlay(QWidget):
    """Subtitles over the picture: white, outlined, so they read on any scene."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.text = ""

    def set_text(self, text: str) -> None:
        if text != self.text:
            self.text = text
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        if not self.text:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = ui_font(max(18, round(self.parentWidget().height() * 0.045)), QFont.Weight.DemiBold)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        width = round(self.width() * 0.84)
        lines: list[str] = []
        for paragraph in self.text.splitlines():
            line = ""
            for word in paragraph.split():
                trial = f"{line} {word}".strip()
                if line and metrics.horizontalAdvance(trial) > width:
                    lines.append(line)
                    line = word
                else:
                    line = trial
            if line:
                lines.append(line)
        path = QPainterPath()
        y = self.height() - metrics.descent() - (len(lines) - 1) * metrics.lineSpacing()
        for line in lines:
            x = (self.width() - metrics.horizontalAdvance(line)) / 2
            path.addText(x, y, font, line)
            y += metrics.lineSpacing()
        outline = QPen(QColor(0, 0, 0, 230), max(3.0, font.pixelSize() / 7))
        outline.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.strokePath(path, outline)
        painter.fillPath(path, WHITE)
        painter.end()


def _qt_language(track) -> str:
    language = track.value(QMediaMetaData.Key.Language)
    if language is None or language == QLocale.Language.AnyLanguage:
        return ""
    return QLocale(language).name().split("_")[0]


class _Shade(QWidget):
    """A bar of controls over the video, fading from black into the picture."""

    def __init__(self, top: bool, parent: QWidget) -> None:
        super().__init__(parent)
        self.top = top

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        gradient = QLinearGradient(0, 0, 0, self.height())
        dark, clear = QColor(0, 0, 0, 190), QColor(0, 0, 0, 0)
        gradient.setColorAt(0, dark if self.top else clear)
        gradient.setColorAt(1, clear if self.top else dark)
        painter.fillRect(self.rect(), gradient)
        painter.end()


def _icon_button(name: str, tooltip: str, size: int = 22) -> QPushButton:
    button = QPushButton()
    button.setProperty("icon_name", name)
    button.setIcon(icons.icon(name, WHITE, size))
    button.setIconSize(QSize(size, size))
    button.setToolTip(tooltip)
    button.setFixedSize(42, 42)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    # Keys belong to the player, not to whichever button was clicked last.
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    return button


class PlayerView(QWidget):
    """Plays one episode at a time. The window decides what to play next."""

    closed = Signal()
    next_requested = Signal()
    retry_requested = Signal()
    external_requested = Signal()
    fullscreen_requested = Signal(bool)
    # The language someone picked from the subtitle menu ("" for off).
    subtitle_language_chosen = Signal(str)
    audio_language_chosen = Signal(str)
    # No sound device to play to; the window tells the viewer.
    no_audio_device = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.player = QMediaPlayer(self)
        self.audio: QAudioOutput | None = None  # made on first play; see _ensure_audio
        self.state = STATE_IDLE
        self.fullscreen = False
        self.accent = QColor("#f2b544")
        self._volume = 0.8
        self._muted = False
        self._seeking = False
        self._has_next = False
        self._external = False  # whether "Harici oynatıcıda aç" can help
        # Subtitles: tracks the app draws itself, and those Qt finds in the file.
        self.preferred_language = "tr"
        self._own_tracks: list[SubtitleTrack] = []
        self._qt_tracks: list = []
        self.subtitle_choice: tuple[str, int] | None = None  # ("own"|"qt", index)
        self._picked_by_hand = False
        # Audio: the language to switch to when a source has several tracks.
        self.preferred_audio = ""
        self._audio_picked_by_hand = False
        self._pending_audio: int | None = None

        self.surface = VideoSurface(self)
        self.player.setVideoSink(self.surface.sink)
        self.player.positionChanged.connect(self._position_changed)
        self.player.durationChanged.connect(self._duration_changed)
        self.player.playbackStateChanged.connect(self._playback_changed)
        self.player.mediaStatusChanged.connect(self._status_changed)
        self.player.errorOccurred.connect(self._player_error)
        self.player.seekableChanged.connect(self._seekable_changed)
        self.player.tracksChanged.connect(self._qt_tracks_changed)
        self.surface.sink.subtitleTextChanged.connect(self._qt_subtitle_text)
        self.surface.sink.videoFrameChanged.connect(self._frame_shown)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.surface)

        self.captions = SubtitleOverlay(self.surface)
        self._build_top()
        self._build_bottom()
        self._build_center()

        self._hide_timer = QTimer(self, singleShot=True, interval=HIDE_AFTER_MS)
        self._hide_timer.timeout.connect(self._hide_chrome)
        self._frame_watchdog = QTimer(self, singleShot=True, interval=NO_FRAMES_MS)
        self._frame_watchdog.timeout.connect(self._check_frames)
        for widget in (self.surface, self.top_bar, self.bottom_bar, self.center):
            widget.setMouseTracking(True)
            widget.installEventFilter(self)
        self.setStyleSheet(self._stylesheet())

    # ---------------------------------------------------------------- build
    def _build_top(self) -> None:
        self.top_bar = _Shade(True, self.surface)
        layout = QHBoxLayout(self.top_bar)
        layout.setContentsMargins(20, 14, 24, 24)
        layout.setSpacing(12)
        self.back_button = _icon_button("back", "Geri (Esc)", 24)
        self.back_button.clicked.connect(self.close_player)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = plain_label()
        self.title.setFont(display_font(22))
        self.subtitle = plain_label()
        self.subtitle.setObjectName("subtitle")
        self.subtitle.setFont(ui_font(14))
        titles.addWidget(self.title)
        titles.addWidget(self.subtitle)
        layout.addWidget(self.back_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(titles, 1)

    def _build_bottom(self) -> None:
        self.bottom_bar = _Shade(False, self.surface)
        layout = QVBoxLayout(self.bottom_bar)
        layout.setContentsMargins(24, 34, 24, 16)
        layout.setSpacing(6)

        self.seek = SeekBar()
        self.seek.setObjectName("seek")
        self.seek.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.seek.setCursor(Qt.CursorShape.PointingHandCursor)
        self.seek.setRange(0, 0)
        self.seek.sliderPressed.connect(self._seek_started)
        self.seek.sliderReleased.connect(self._seek_finished)
        self.seek.sliderMoved.connect(lambda value: self._show_time(value))
        layout.addWidget(self.seek)

        row = QHBoxLayout()
        row.setSpacing(4)
        self.play_button = _icon_button("pause", "Duraklat (Boşluk)", 26)
        self.play_button.clicked.connect(self.toggle_play)
        self.rewind_button = _icon_button("rewind", "10 saniye geri (←)")
        self.rewind_button.clicked.connect(lambda: self.skip(-SEEK_STEP_MS))
        self.forward_button = _icon_button("forward", "10 saniye ileri (→)")
        self.forward_button.clicked.connect(lambda: self.skip(SEEK_STEP_MS))
        self.time_label = QLabel("0:00")
        self.time_label.setFont(ui_font(14, tabular=True))
        self.next_button = QPushButton("Sonraki bölüm")
        self.next_button.setObjectName("next")
        self.next_button.setIcon(icons.icon("next", WHITE, 18))
        self.next_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.next_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_button.setToolTip("Sonraki bölüm (N)")
        self.next_button.clicked.connect(self.next_requested.emit)
        self.audio_button = _icon_button("audio", "Ses (A)")
        self.audio_button.clicked.connect(self._audio_menu)
        self.audio_button.hide()
        self.subtitle_button = _icon_button("captions", "Altyazı (C)")
        self.subtitle_button.clicked.connect(self._subtitle_menu)
        self.subtitle_button.hide()
        self.volume_button = _icon_button("volume", "Sesi kapat (M)")
        self.volume_button.clicked.connect(self.toggle_mute)
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setObjectName("volume")
        self.volume.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.volume.setRange(0, 100)
        self.volume.setValue(round(self._volume * 100))
        self.volume.setFixedWidth(96)
        self.volume.valueChanged.connect(lambda value: self.set_volume(value / 100))
        self.fullscreen_button = _icon_button("expand", "Tam ekran (F)")
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        for widget in (self.play_button, self.rewind_button, self.forward_button):
            row.addWidget(widget)
        row.addSpacing(10)
        row.addWidget(self.time_label)
        row.addStretch(1)
        row.addWidget(self.next_button)
        row.addSpacing(8)
        row.addWidget(self.audio_button)
        row.addWidget(self.subtitle_button)
        row.addWidget(self.volume_button)
        row.addWidget(self.volume)
        row.addSpacing(6)
        row.addWidget(self.fullscreen_button)
        layout.addLayout(row)

    def _build_center(self) -> None:
        self.center = QWidget(self.surface)
        self.center.setObjectName("center")
        layout = QVBoxLayout(self.center)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.message = plain_label()
        self.message.setFont(heading_font(20))
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        self.detail = plain_label()
        self.detail.setObjectName("subtitle")
        self.detail.setFont(ui_font(14))
        self.detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.detail.setWordWrap(True)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch(1)
        self.primary = QPushButton()
        self.primary.setObjectName("primary")
        self.primary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.primary.clicked.connect(self._primary_clicked)
        self.secondary = QPushButton()
        self.secondary.setObjectName("secondary")
        self.secondary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.secondary.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.secondary.clicked.connect(self._secondary_clicked)
        buttons.addWidget(self.primary)
        buttons.addWidget(self.secondary)
        buttons.addStretch(1)
        layout.addWidget(self.message)
        layout.addWidget(self.detail)
        layout.addSpacing(8)
        layout.addLayout(buttons)
        self._primary_action = self._secondary_action = None
        self.center.hide()

    def _stylesheet(self) -> str:
        return """
QWidget { color: #ffffff; }
QLabel { background: transparent; }
QLabel#subtitle { color: rgba(255, 255, 255, 0.72); }
QPushButton {
    background: transparent; border: none; border-radius: 21px; padding: 0;
}
QPushButton:hover { background: rgba(255, 255, 255, 0.14); }
QPushButton#next, QPushButton#secondary {
    background: rgba(255, 255, 255, 0.12); border-radius: 10px; padding: 8px 14px;
    font-weight: 600;
}
QPushButton#next:hover, QPushButton#secondary:hover { background: rgba(255, 255, 255, 0.22); }
QSlider#volume::groove:horizontal {
    height: 4px; background: rgba(255, 255, 255, 0.25); border-radius: 2px;
}
QSlider#volume::sub-page:horizontal { background: #ffffff; border-radius: 2px; }
QSlider#volume::handle:horizontal {
    background: #ffffff; width: 12px; height: 12px; margin: -4px 0; border-radius: 6px;
}
"""

    def _accent_styles(self) -> None:
        accent = self.accent.name()
        hover = mix(self.accent, "#ffffff", 0.15).name()
        ink = on_color(self.accent).name()
        self.seek.setStyleSheet(f"""
QSlider#seek {{ min-height: 18px; }}
QSlider#seek::groove:horizontal {{
    height: 4px; background: rgba(255, 255, 255, 0.25); border-radius: 2px;
}}
QSlider#seek::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}
QSlider#seek::handle:horizontal {{
    background: {accent}; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px;
}}
QSlider#seek::sub-page:horizontal:disabled {{ background: rgba(255, 255, 255, 0.35); }}
QSlider#seek::handle:horizontal:disabled {{ background: transparent; }}
""")
        self.primary.setStyleSheet(f"""
QPushButton {{
    background: {accent}; color: {ink}; border-radius: 10px; padding: 9px 18px;
    font-weight: 600;
}}
QPushButton:hover {{ background: {hover}; }}
""")

    # ---------------------------------------------------------------- public
    def prepare(self, title: str, subtitle: str, accent: QColor, has_next: bool) -> None:
        """Show the episode's name and a loading state while its source is found."""
        self.stop()
        self._external = False
        self.accent = QColor(accent)
        self._accent_styles()
        self.title.setText(title)
        self.subtitle.setText(subtitle)
        self.set_has_next(has_next)
        self._set_state(STATE_LOADING)
        self.setFocus()

    def play(self, source: QUrl, can_open_externally: bool = False) -> None:
        self._external = can_open_externally
        self._ensure_audio()
        self.surface.clear()
        self.seek.setRange(0, 0)
        self._show_time(0)
        self.player.setSource(source)
        # Qt only signals changes, and a live stream never becomes seekable:
        # start disabled and let the media switch the bar on.
        self._seekable_changed(self.player.isSeekable())
        self.player.play()
        self._set_state(STATE_LOADING)
        self._frame_watchdog.start()

    def show_error(self, message: str, detail: str = "") -> None:
        self._frame_watchdog.stop()
        self.player.stop()
        self._set_state(STATE_ERROR)
        external = ("Harici oynatıcıda aç", self.external_requested.emit)
        self._show_center(
            message,
            detail,
            ("Tekrar dene", self.retry_requested.emit),
            external if self._external else None,
        )

    def add_subtitles(self, tracks: list[SubtitleTrack]) -> None:
        """Subtitle tracks the app draws itself (sidecar files, stream subtitles)."""
        # A streamed track may still be loading; its lines show as they arrive.
        self._own_tracks.extend(tracks)
        self._subtitles_changed()

    def subtitle_tracks(self) -> list[tuple[tuple[str, int], str, str]]:
        """Every track on offer: (choice, label, language)."""
        tracks = [
            (("own", index), track.label, normalize_language(track.language))
            for index, track in enumerate(self._own_tracks)
        ]
        for index, track in enumerate(self._qt_tracks):
            language = _qt_language(track)
            title = track.value(QMediaMetaData.Key.Title) or ""
            label = language_label(language, title or f"Altyazı {index + 1}")
            tracks.append((("qt", index), label, language))
        return tracks

    def choose_subtitles(self, choice: tuple[str, int] | None, by_hand: bool = True) -> None:
        self.subtitle_choice = choice
        if by_hand:
            self._picked_by_hand = True
            language = next(
                (lang for key, _, lang in self.subtitle_tracks() if key == choice), None
            )
            if choice is None:
                self.subtitle_language_chosen.emit("")
            elif language:
                self.preferred_language = language
                self.subtitle_language_chosen.emit(language)
        qt_index = choice[1] if choice and choice[0] == "qt" else -1
        if self.player.activeSubtitleTrack() != qt_index:
            self.player.setActiveSubtitleTrack(qt_index)
        self.captions.set_text("")
        self._sync_subtitles()
        self._refresh_subtitle_button()

    def toggle_subtitles(self) -> None:
        if self.subtitle_choice is not None:
            self.choose_subtitles(None)
        else:
            tracks = self.subtitle_tracks()
            preferred = [key for key, _, lang in tracks if lang == self.preferred_language]
            if preferred or tracks:
                self.choose_subtitles((preferred or [tracks[0][0]])[0])
        self._wake()

    def set_has_next(self, has_next: bool) -> None:
        self._has_next = has_next
        self.next_button.setVisible(has_next)

    def stop(self) -> None:
        self._frame_watchdog.stop()
        self.player.stop()
        self.player.setSource(QUrl())
        self.surface.clear()
        self._own_tracks = []
        self._qt_tracks = []
        self.subtitle_choice = None
        self._picked_by_hand = False
        self._audio_picked_by_hand = False
        self._pending_audio = None
        self.audio_button.hide()
        self.captions.set_text("")
        self._refresh_subtitle_button()
        self._set_state(STATE_IDLE)

    def close_player(self) -> None:
        if self.fullscreen:
            self.toggle_fullscreen()
        self.stop()
        self.closed.emit()

    def escape(self) -> None:
        """Esc leaves full screen first, then the player."""
        if self.fullscreen:
            self.toggle_fullscreen()
        else:
            self.close_player()

    def toggle_play(self) -> None:
        if self.state == STATE_ENDED:
            self.player.setPosition(0)
            self.player.play()
            self._set_state(STATE_PLAYING)
        elif self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        elif self.state in (STATE_PLAYING, STATE_LOADING):
            self.player.play()
        self._wake()

    def skip(self, delta_ms: int) -> None:
        if not self.player.isSeekable():
            return
        duration = self.player.duration()
        position = self.player.position() + delta_ms
        if duration > 0:
            position = min(position, duration - 500)
        self.player.setPosition(max(0, position))
        self._wake()

    def set_volume(self, value: float) -> None:
        self._volume = max(0.0, min(1.0, value))
        if self._volume > 0:
            self._muted = False  # turning it up unmutes, as everywhere else
        if self.audio is not None:
            self.audio.setVolume(self._volume)
            self.audio.setMuted(self._muted)
        if round(self._volume * 100) != self.volume.value():
            self.volume.blockSignals(True)
            self.volume.setValue(round(self._volume * 100))
            self.volume.blockSignals(False)
        self._refresh_volume_icon()

    def toggle_mute(self) -> None:
        self._muted = not self._muted
        if self.audio is not None:
            self.audio.setMuted(self._muted)
        self._refresh_volume_icon()
        self._wake()

    def toggle_fullscreen(self) -> None:
        self.fullscreen = not self.fullscreen
        name = "shrink" if self.fullscreen else "expand"
        self.fullscreen_button.setIcon(icons.icon(name, WHITE, 22))
        tooltip = "Tam ekrandan çık (F)" if self.fullscreen else "Tam ekran (F)"
        self.fullscreen_button.setToolTip(tooltip)
        self.fullscreen_requested.emit(self.fullscreen)

    # --------------------------------------------------------------- player
    def _ensure_audio(self) -> None:
        # Created on first use, so a broken sound setup can't stop the app
        # from starting; playback then simply has no sound.
        if self.audio is None:
            # Made by Qt (through QML), not by Python. Qt's audio thread
            # disconnects from the output when playback stops; for an output
            # Python made, that needs the GIL, which player.stop() holds while
            # it waits for that thread, and the two froze each other.
            component = QQmlComponent(self.surface.view.engine())
            component.setData(b"import QtMultimedia\nAudioOutput {}", QUrl())
            audio = component.create()
            if audio is None:
                for error in component.errors():
                    print(f"[ses] {error.toString()}", file=sys.stderr, flush=True)
                return
            self.devices = QMediaDevices(self)
            self.devices.audioOutputsChanged.connect(self._outputs_changed)
            self.audio = audio
            self.audio.setParent(self)
            self.audio.setDevice(QMediaDevices.defaultAudioOutput())
            self.audio.setVolume(self._volume)
            self.audio.setMuted(self._muted)
            self.player.setAudioOutput(self.audio)
            self._report_output()

    def _outputs_changed(self) -> None:
        """Follow the system's default output: plugged in, switched, or late to appear."""
        default = QMediaDevices.defaultAudioOutput()
        current = self.audio.device() if self.audio else None
        if self.audio is None or default.isNull() or (current is not None and current == default):
            return
        if current is None or current.isNull() or current not in QMediaDevices.audioOutputs():
            self.audio.setDevice(default)
            self._report_output()

    def _report_output(self) -> None:
        device = self.audio.device()
        if device.isNull():
            print(
                "[ses] ses çıkışı bulunamadı; görüntü oynar ama ses gelmez. Başka bir ses "
                "altyapısı denemek için QT_AUDIO_BACKEND=pulseaudio ya da pipewire ile açın.",
                file=sys.stderr,
                flush=True,
            )
            self.no_audio_device.emit()
        else:
            print(f"[ses] çıkış: {device.description()}", file=sys.stderr, flush=True)

    def _position_changed(self, position: int) -> None:
        if not self._seeking:
            self.seek.setValue(position)
            self._show_time(position)
        self._sync_subtitles()

    # ------------------------------------------------------------ subtitles
    def _frame_shown(self, _frame) -> None:
        self._sync_subtitles()
        if self._pending_audio is not None and self.surface.frames > 0:
            QTimer.singleShot(0, self._apply_pending_audio)

    def _qt_tracks_changed(self) -> None:
        self._qt_tracks = list(self.player.subtitleTracks())
        self._subtitles_changed()
        self._audio_changed()

    def _subtitles_changed(self) -> None:
        if not self._picked_by_hand:
            # The preferred language, if a track has it; otherwise stay off.
            match = next(
                (key for key, _, lang in self.subtitle_tracks()
                 if lang and lang == self.preferred_language),
                None,
            )
            self.choose_subtitles(match, by_hand=False)
        self._refresh_subtitle_button()

    def _sync_subtitles(self) -> None:
        choice = self.subtitle_choice
        if choice and choice[0] == "own" and choice[1] < len(self._own_tracks):
            self.captions.set_text(self._own_tracks[choice[1]].text_at(self.player.position()))

    def _qt_subtitle_text(self, text: str) -> None:
        if self.subtitle_choice and self.subtitle_choice[0] == "qt":
            self.captions.set_text(clean_text(text))

    def _refresh_subtitle_button(self) -> None:
        self.subtitle_button.setVisible(bool(self._own_tracks or self._qt_tracks))
        color = self.accent if self.subtitle_choice is not None else WHITE
        self.subtitle_button.setIcon(icons.icon("captions", color, 22))

    def _subtitle_menu(self) -> None:
        entries = [("Kapalı", self.subtitle_choice is None, lambda: self.choose_subtitles(None))]
        entries += [
            (label, key == self.subtitle_choice, lambda key=key: self.choose_subtitles(key))
            for key, label, _language in self.subtitle_tracks()
        ]
        self._popup(self.subtitle_button, entries)

    def _audio_menu(self) -> None:
        active = self.active_audio()
        entries = [
            (label, index == active, lambda index=index: self.choose_audio(index))
            for index, label, _language in self.audio_tracks()
        ]
        self._popup(self.audio_button, entries)

    def _popup(self, button: QPushButton, entries) -> None:
        """A dark menu above ``button``: (label, checked, action) per entry."""
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background: #1b1b1f; color: #ffffff; border: 1px solid #333;"
            " border-radius: 8px; padding: 6px; }"
            "QMenu::item { padding: 7px 28px 7px 14px; border-radius: 6px; }"
            "QMenu::item:selected { background: rgba(255, 255, 255, 0.14); }"
        )
        for label, checked, action in entries:
            item = menu.addAction(label)
            item.setCheckable(True)
            item.setChecked(checked)
            item.triggered.connect(lambda _checked=False, action=action: action())
        menu.exec(button.mapToGlobal(QPoint(0, -menu.sizeHint().height() - 6)))
        self._wake()

    # ---------------------------------------------------------------- audio
    def audio_tracks(self) -> list[tuple[int, str, str]]:
        """The source's audio tracks: (index, label, language)."""
        tracks = []
        for index, track in enumerate(self.player.audioTracks()):
            language = _qt_language(track)
            name = track.value(QMediaMetaData.Key.Title) or track.value(QMediaMetaData.Key.Comment)
            tracks.append((index, language_label(language, name or f"Ses {index + 1}"), language))
        labels = [label for _, label, _ in tracks]
        # Two tracks in one language (say, a commentary) still need telling apart.
        return [
            (index, f"{label} {index + 1}" if labels.count(label) > 1 else label, language)
            for index, label, language in tracks
        ]

    def choose_audio(self, index: int, by_hand: bool = True) -> None:
        if self.surface.frames == 0 and self.state != STATE_ENDED:
            # Qt loses the picture for good if the audio track changes while
            # playback is starting up; switch once the first frame is out.
            self._pending_audio = index
        elif index != self.player.activeAudioTrack():
            self.player.setActiveAudioTrack(index)
        if by_hand:
            self._audio_picked_by_hand = True
            language = next((lang for i, _, lang in self.audio_tracks() if i == index), "")
            if language:
                self.preferred_audio = language
                self.audio_language_chosen.emit(language)

    def next_audio(self) -> None:
        tracks = self.audio_tracks()
        if len(tracks) > 1:
            self.choose_audio((self.active_audio() + 1) % len(tracks))
        self._wake()

    def active_audio(self) -> int:
        return self._pending_audio if self._pending_audio is not None else (
            self.player.activeAudioTrack()
        )

    def _apply_pending_audio(self) -> None:
        index, self._pending_audio = self._pending_audio, None
        if index is not None and index != self.player.activeAudioTrack():
            self.player.setActiveAudioTrack(index)

    def _audio_changed(self) -> None:
        tracks = self.audio_tracks()
        self.audio_button.setVisible(len(tracks) > 1)
        if self._audio_picked_by_hand or not self.preferred_audio:
            return
        match = next((i for i, _, lang in tracks if lang == self.preferred_audio), None)
        if match is not None:
            self.choose_audio(match, by_hand=False)

    def _duration_changed(self, duration: int) -> None:
        self.seek.setRange(0, max(0, duration))
        self._show_time(self.player.position())

    def _show_time(self, position: int) -> None:
        duration = self.player.duration()
        text = format_time(position)
        if duration > 0:
            text += f" / {format_time(duration)}"
        self.time_label.setText(text)

    def _seekable_changed(self, seekable: bool) -> None:
        for widget in (self.seek, self.rewind_button, self.forward_button):
            widget.setEnabled(seekable)
        self.seek.setToolTip("" if seekable else "Bu yayında ileri geri sarılamıyor")

    def _seek_started(self) -> None:
        self._seeking = True

    def _seek_finished(self) -> None:
        self._seeking = False
        self.player.setPosition(self.seek.value())
        self._wake()

    def _playback_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_button.setIcon(icons.icon("pause" if playing else "play", WHITE, 26))
        self.play_button.setToolTip("Duraklat (Boşluk)" if playing else "Oynat (Boşluk)")
        if playing:
            self._hide_timer.start()
        else:
            self._show_chrome()

    def _status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        Status = QMediaPlayer.MediaStatus
        if self.state in (STATE_IDLE, STATE_ERROR):
            return
        if status in (Status.LoadedMedia, Status.BufferedMedia):
            if not self.player.hasVideo() and not self.player.hasAudio():
                # FFmpeg can "open" an HLS source whose playlists it couldn't
                # read; it then runs a clock over nothing.
                self.show_error(
                    "Bu bölüm oynatılamadı", "Kaynakta oynatılacak görüntü ya da ses bulunamadı"
                )
                return
            self._set_state(STATE_PLAYING)
            if status == Status.BufferedMedia and not self.player.hasVideo():
                QTimer.singleShot(0, self._apply_pending_audio)  # no frame will come
        elif status in (Status.LoadingMedia, Status.StalledMedia):
            if self.state != STATE_ENDED:
                self._set_state(STATE_LOADING)
        elif status == Status.EndOfMedia:
            self._set_state(STATE_ENDED)
        elif status == Status.InvalidMedia:
            self.show_error("Bu bölüm oynatılamadı", self.player.errorString())

    def _check_frames(self) -> None:
        waiting = self.state in (STATE_LOADING, STATE_PLAYING)
        if waiting and self.surface.frames == 0 and self.player.hasVideo():
            self.show_error("Görüntü gelmiyor", "Kaynak yanıt vermiyor ya da bu biçimi oynatamıyor")

    def _player_error(self, error: QMediaPlayer.Error, message: str) -> None:
        if error != QMediaPlayer.Error.NoError and self.state != STATE_IDLE:
            self.show_error("Bu bölüm oynatılamadı", message)

    # ---------------------------------------------------------------- state
    def _set_state(self, state: int) -> None:
        self.state = state
        if state == STATE_LOADING:
            self._show_center("Yükleniyor", "", None, None)
        elif state == STATE_ENDED:
            if self._has_next:
                self._show_center(
                    "Bölüm bitti", "", ("Sonraki bölümü oynat", self.next_requested.emit),
                    ("Baştan izle", self.toggle_play),
                )
            else:
                self._show_center("Bölüm bitti", "", ("Kapat", self.close_player),
                                  ("Baştan izle", self.toggle_play))
        elif state in (STATE_PLAYING, STATE_IDLE):
            self.center.hide()
        self.surface.set_dimmed(state in (STATE_ENDED, STATE_ERROR))
        self._show_chrome()

    def _show_center(self, message: str, detail: str, primary, secondary) -> None:
        self.message.setText(message)
        self.detail.setText(detail)
        self.detail.setVisible(bool(detail))
        self._primary_action = primary[1] if primary else None
        self._secondary_action = secondary[1] if secondary else None
        self.primary.setVisible(primary is not None)
        self.secondary.setVisible(secondary is not None)
        if primary:
            self.primary.setText(primary[0])
        if secondary:
            self.secondary.setText(secondary[0])
        self.center.show()
        self._place_center()

    def _primary_clicked(self) -> None:
        if self._primary_action:
            self._primary_action()

    def _secondary_clicked(self) -> None:
        if self._secondary_action:
            self._secondary_action()

    def _refresh_volume_icon(self) -> None:
        silent = self._muted or self._volume == 0
        self.volume_button.setIcon(icons.icon("mute" if silent else "volume", WHITE, 22))
        self.volume_button.setToolTip("Sesi aç (M)" if silent else "Sesi kapat (M)")

    # ------------------------------------------------------- chrome hiding
    @property
    def chrome_visible(self) -> bool:
        return not self.bottom_bar.isHidden()

    def _wake(self) -> None:
        self._show_chrome()
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._hide_timer.start()

    def _show_chrome(self) -> None:
        self.top_bar.show()
        self.bottom_bar.show()
        self.surface.unsetCursor()
        self._place_captions()

    def _hide_chrome(self) -> None:
        playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        if not playing or self._seeking or self.state != STATE_PLAYING:
            return
        self.top_bar.hide()
        self.bottom_bar.hide()
        self.surface.setCursor(Qt.CursorShape.BlankCursor)
        self._place_captions()

    # --------------------------------------------------------------- events
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.MouseMove:
            self._wake()
        elif watched is self.surface and isinstance(event, QMouseEvent):
            if event.type() == QEvent.Type.MouseButtonDblClick:
                self.toggle_fullscreen()
                return True
            if (
                event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and self.state in (STATE_PLAYING, STATE_LOADING)
            ):
                self.toggle_play()
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        key = event.key()
        Key = Qt.Key
        if key in (Key.Key_Space, Key.Key_K):
            self.toggle_play()
        elif key in (Key.Key_Left, Key.Key_J):
            self.skip(-SEEK_STEP_MS)
        elif key in (Key.Key_Right, Key.Key_L):
            self.skip(SEEK_STEP_MS)
        elif key == Key.Key_Up:
            self.set_volume(self._volume + VOLUME_STEP)
            self._wake()
        elif key == Key.Key_Down:
            self.set_volume(self._volume - VOLUME_STEP)
            self._wake()
        elif key == Key.Key_M:
            self.toggle_mute()
        elif key == Key.Key_F:
            self.toggle_fullscreen()
        elif key == Key.Key_C:
            self.toggle_subtitles()
        elif key == Key.Key_A:
            self.next_audio()
        elif key == Key.Key_N and self._has_next:
            self.next_requested.emit()
        elif key == Key.Key_Escape:
            self.escape()
        else:
            super().keyPressEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        width, height = self.surface.width(), self.surface.height()
        self.top_bar.setGeometry(0, 0, width, TOP_HEIGHT)
        self.bottom_bar.setGeometry(0, height - BOTTOM_HEIGHT, width, BOTTOM_HEIGHT)
        self._place_captions()
        self._place_center()

    def _place_captions(self) -> None:
        # Above the controls while they show, near the bottom edge otherwise.
        bottom = BOTTOM_HEIGHT - 6 if not self.bottom_bar.isHidden() else 36
        self.captions.setGeometry(0, 0, self.surface.width(), self.surface.height() - bottom)
        self.captions.stackUnder(self.top_bar)  # over the picture, under the controls

    def _place_center(self) -> None:
        width = min(520, self.surface.width() - 48)
        self.center.setFixedWidth(max(200, width))
        self.center.adjustSize()
        self.center.move(
            (self.surface.width() - self.center.width()) // 2,
            (self.surface.height() - self.center.height()) // 2,
        )
        self.center.raise_()
