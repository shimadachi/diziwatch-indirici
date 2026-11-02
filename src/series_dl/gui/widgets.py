from __future__ import annotations

import re
import zlib
from collections.abc import Callable
from datetime import date
from importlib.resources import files

from PySide6.QtCore import (
    QAbstractListModel,
    QEasingCurve,
    QModelIndex,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QComboBox,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from series_dl.gui import icons
from series_dl.gui.theme import (
    Palette,
    alpha,
    display_font,
    heading_font,
    mix,
    on_color,
    ui_font,
)
from series_dl.models import DownloadJob, Episode, JobStatus, NewEpisode, Series

BOLD = QFont.Weight.Bold
SEMIBOLD = QFont.Weight.DemiBold
LEFT_MIDDLE = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
RIGHT_MIDDLE = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

# status -> (label, palette colour attribute)
STATUS_STYLE: dict[JobStatus, tuple[str, str]] = {
    JobStatus.QUEUED: ("Sırada", "muted"),
    JobStatus.RUNNING: ("İndiriliyor", "accent"),
    JobStatus.DONE: ("İndirildi", "success"),
    JobStatus.FAILED: ("Başarısız", "error"),
    JobStatus.CANCELLED: ("Durduruldu", "muted"),
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


# ------------------------------------------------------------------ helpers
def strip_ansi(text: str) -> str:
    """yt-dlp colours its messages; the escape codes are noise in a GUI."""
    return _ANSI.sub("", text)


def one_line(text: str) -> str:
    return " ".join(strip_ansi(text).split())


def episode_code(episode: Episode) -> str:
    return f"S{episode.season:02d}E{episode.episode:02d}"


def episode_title(episode: Episode) -> str:
    return episode.title or f"{episode.episode}. bölüm"


def percent(value: float) -> str:
    """Turkish puts the sign first: %45."""
    return f"%{value * 100:.0f}"


def description_text(value: object) -> str:
    """Connectors are user code: accept a string or a list of genres."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(part) for part in value if part)
    lines = (" ".join(line.split()) for line in str(value).splitlines())
    return "\n".join(line for line in lines if line)


MONTHS = (
    "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
)


def date_text(value: object) -> str:
    """``date(2026, 10, 8)`` -> "8 Ekim 2026"; anything else as it came."""
    if isinstance(value, date):
        return f"{value.day} {MONTHS[value.month - 1]} {value.year}"
    return str(value or "").strip()


def logo_icon() -> QIcon:
    return QIcon(str(files("series_dl.gui").joinpath("resources/logo.svg")))


def logo_pixmap(size: int) -> QPixmap:
    return logo_icon().pixmap(size, size)


def plain_label(text: str = "", role: str | None = None) -> QLabel:
    label = QLabel(text)
    # Titles and descriptions come from the network: never render them as HTML.
    label.setTextFormat(Qt.TextFormat.PlainText)
    if role:
        label.setProperty("role", role)
    return label


class WrappingLabel(QLabel):
    """A plain-text, word-wrapped label that always gets every line it needs.

    Height-for-width doesn't make it through nested layouts, so the label
    pins its minimum height to what its current width needs.
    """

    def __init__(self, text: str = "") -> None:
        super().__init__(text)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt API
        super().setText(text)
        self._fit()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        needed = self.heightForWidth(self.width())
        if needed > 0 and needed != self.minimumHeight():
            self.setMinimumHeight(needed)


def elided(font: QFont, text: str, width: float) -> str:
    return QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideRight, max(0, round(width)))


def two_lines(metrics: QFontMetrics, text: str, width: int) -> list[str]:
    """Wrap ``text`` onto at most two lines, eliding the second."""
    words = text.split()
    first = ""
    while words and metrics.horizontalAdvance(f"{first} {words[0]}".strip()) <= width:
        first = f"{first} {words.pop(0)}".strip()
    if not first:
        return [metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)]
    if not words:
        return [first]
    rest = metrics.elidedText(" ".join(words), Qt.TextElideMode.ElideRight, width)
    return [first, rest]


def paint_poster(
    painter: QPainter,
    rect: QRectF,
    image: QImage | None,
    title: str,
    palette: Palette,
    radius: float = 10,
) -> None:
    """A poster cropped to fill ``rect``, or a titled tile when there is none."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    painter.setClipPath(path)
    if image is not None and not image.isNull():
        scale = max(rect.width() / image.width(), rect.height() / image.height())
        width, height = image.width() * scale, image.height() * scale
        target = QRectF(
            rect.center().x() - width / 2, rect.center().y() - height / 2, width, height
        )
        painter.drawImage(target, image)
    else:
        _paint_placeholder(painter, rect, title, palette)
    painter.restore()


def _paint_placeholder(painter: QPainter, rect: QRectF, title: str, palette: Palette) -> None:
    # Each show gets its own stable colour, so a poster-less grid isn't a wall of grey.
    hue = (zlib.crc32(title.encode("utf-8")) % 360) / 360
    if palette.dark:
        base, ink = QColor.fromHslF(hue, 0.32, 0.24), QColor.fromHslF(hue, 0.55, 0.72)
    else:
        base, ink = QColor.fromHslF(hue, 0.40, 0.86), QColor.fromHslF(hue, 0.45, 0.34)
    gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0, mix(base, ink, 0.12))
    gradient.setColorAt(1, base)
    painter.fillRect(rect, gradient)
    words = [word for word in title.split() if word[:1].isalnum()]
    initials = "".join(word[0] for word in words[:2]).upper()
    painter.setFont(display_font(max(12, round(rect.width() * 0.32))))
    painter.setPen(ink)
    painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), initials or "?")


PLAY_SIZE = 32


def play_rect(row: QRectF, right_margin: float = 12) -> QRectF:
    """Where a row's play button sits: vertically centred at its right end."""
    return QRectF(
        row.right() - right_margin - PLAY_SIZE,
        row.center().y() - PLAY_SIZE / 2,
        PLAY_SIZE,
        PLAY_SIZE,
    )


def paint_play(
    painter: QPainter, rect: QRectF, palette: Palette, accent: QColor, lit: bool
) -> None:
    """A round play button; filled in ``accent`` while its row is hovered."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    if lit:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        icon_color = on_color(accent)
    else:
        painter.setPen(QPen(palette.color("line"), 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        icon_color = palette.color("text")
    painter.drawEllipse(rect.adjusted(1, 1, -1, -1))
    icon = rect.adjusted(9, 9, -9, -9).translated(1, 0)  # optically centre the triangle
    painter.drawPixmap(icon.toRect(), icons.pixmap("play", icon_color, 14))
    painter.restore()


# ------------------------------------------------------------- small widgets
class Toast(QFrame):
    """A short confirmation that floats above the bottom of its parent."""

    COLORS = {"information": "success", "warning": "accent", "error": "error"}

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("toast")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 11, 18, 11)
        layout.setSpacing(10)
        self.dot = QLabel()
        self.dot.setFixedSize(8, 8)
        self.label = plain_label()
        self.label.setWordWrap(True)
        layout.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.label, 1)
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(0.0)
        self.setGraphicsEffect(self._effect)
        self._fade = QPropertyAnimation(self._effect, b"opacity", self)
        self._fade.setDuration(160)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade.finished.connect(self._faded)
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.dismiss)
        self.hide()

    def show_message(self, text: str, severity: str, palette: Palette, timeout: int) -> None:
        color = palette.color(self.COLORS.get(severity, "text")).name()
        self.dot.setStyleSheet(f"background: {color}; border-radius: 4px;")
        self.label.setText(text)
        self.setMaximumWidth(max(240, min(560, self.parentWidget().width() - 48)))
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        self._fade.stop()
        self._fade.setStartValue(self._effect.opacity())
        self._fade.setEndValue(1.0)
        self._fade.start()
        self._timer.start(timeout)

    def dismiss(self) -> None:
        self._fade.stop()
        self._fade.setStartValue(self._effect.opacity())
        self._fade.setEndValue(0.0)
        self._fade.start()

    def _faded(self) -> None:
        if self._effect.opacity() == 0.0:
            self.hide()

    def reposition(self) -> None:
        parent = self.parentWidget()
        self.move(
            QPoint((parent.width() - self.width()) // 2, parent.height() - self.height() - 28)
        )


class ToggleSwitch(QAbstractButton):
    """An on/off switch; behaves like a checkable button."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.palette_: Palette | None = None

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(46, 28)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        p = self.palette_
        if p is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(2, 3, 42, 22)
        if self.hasFocus():
            painter.setPen(QPen(alpha(p.accent, 0.7), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(track.adjusted(-2, -2, 2, 2), 13, 13)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(p.color("accent") if self.isChecked() else p.color("line"))
        painter.drawRoundedRect(track, 11, 11)
        knob_x = track.right() - 20 if self.isChecked() else track.left() + 2
        painter.setBrush(on_color(p.color("accent")) if self.isChecked() else p.color("text"))
        painter.drawEllipse(QRectF(knob_x, track.top() + 2, 18, 18))
        painter.end()


class Segmented(QWidget):
    """A row of mutually exclusive choices."""

    changed = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("segmented")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(3, 3, 3, 3)
        self._layout.setSpacing(2)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._keys: dict[QAbstractButton, object] = {}
        self._group.buttonClicked.connect(self._clicked)

    def _clicked(self, button: QAbstractButton) -> None:
        self.changed.emit(self._keys[button])

    def set_options(self, options: list[tuple[object, str]]) -> None:
        for button in list(self._keys):
            self._group.removeButton(button)
            self._layout.removeWidget(button)
            button.deleteLater()
        self._keys.clear()
        for key, label in options:
            button = QPushButton(label)
            button.setProperty("kind", "segment")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._group.addButton(button)
            self._layout.addWidget(button)
            self._keys[button] = key

    def set_current(self, key: object) -> None:
        for button, value in self._keys.items():
            if value == key:
                button.setChecked(True)

    def current(self) -> object:
        button = self._group.checkedButton()
        return self._keys.get(button) if button else None

    def select(self, key: object) -> None:
        """Choose ``key`` as if it were clicked."""
        for button, value in self._keys.items():
            if value == key:
                button.click()


class FilterCombo(QComboBox):
    """A drop-down filter: options carry their value as item data.

    Draws the app's own chevron; the style sheet hides the native arrow.
    """

    def __init__(self, any_label: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.any_label = any_label
        self.palette_: Palette | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # The box stays compact; the list opens as wide as its longest option.
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(11)
        self.setMaxVisibleItems(8)  # the rest scrolls
        self.currentIndexChanged.connect(lambda _index: self._mark())
        self.set_options([])

    def set_options(self, options: list[tuple[object, str]]) -> None:
        """Replace the choices; the first is always "any" (value None).

        Keeps the current value when it is still offered. Emits nothing.
        """
        keep = self.value()
        self.blockSignals(True)
        self.clear()
        self.addItem(self.any_label, None)
        for value, label in options:
            self.addItem(label, value)
        index = self.findData(keep) if keep is not None else 0
        self.setCurrentIndex(max(0, index))
        self.blockSignals(False)
        self.view().setMinimumWidth(self.view().sizeHintForColumn(0) + 48)
        self._mark()

    def value(self) -> object:
        return self.currentData() if self.count() else None

    def set_value(self, value: object) -> None:
        """Choose ``value`` (None for "any") as if picked; unknown values pick "any"."""
        index = 0 if value is None else self.findData(value)
        self.setCurrentIndex(max(0, index))
        self._mark()

    def has_options(self) -> bool:
        return self.count() > 1

    def _mark(self) -> None:
        """Tint the box while it filters something."""
        active = self.value() is not None
        if self.property("active") != active:
            self.setProperty("active", active)
            self.style().unpolish(self)
            self.style().polish(self)

    def set_palette(self, palette: Palette) -> None:
        self.palette_ = palette
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        if self.palette_ is None:
            return
        painter = QPainter(self)
        color = self.palette_.text if self.isEnabled() else self.palette_.muted
        chevron = icons.pixmap("more", color, 16)
        painter.drawPixmap(self.width() - 26, (self.height() - 16) // 2, chevron)
        painter.end()


class NavButton(QPushButton):
    """Sidebar entry with an icon and an optional count badge."""

    def __init__(self, text: str, icon_name: str) -> None:
        super().__init__(text)
        self.setProperty("nav", True)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIconSize(QSize(20, 20))
        self.icon_name = icon_name
        self.badge = 0
        self.palette_: Palette | None = None
        self.toggled.connect(lambda _checked: self._update_icon())

    def set_palette(self, palette: Palette) -> None:
        self.palette_ = palette
        self._update_icon()

    def _update_icon(self) -> None:
        if self.palette_ is not None:
            color = self.palette_.text if self.isChecked() else self.palette_.muted
            self.setIcon(icons.icon(self.icon_name, color))

    def set_badge(self, count: int) -> None:
        self.badge = count
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        if not self.badge or self.palette_ is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        text = str(self.badge)
        font = ui_font(12, SEMIBOLD, tabular=True)
        painter.setFont(font)
        width = max(22, QFontMetrics(font).horizontalAdvance(text) + 12)
        rect = QRectF(self.width() - width - 10, (self.height() - 20) / 2, width, 20)
        accent = self.palette_.color("accent")
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawRoundedRect(rect, 10, 10)
        painter.setPen(on_color(accent))
        painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.end()


class ShowHero(QWidget):
    """The show page header: the poster, blurred into a backdrop."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.image: QImage | None = None
        self.palette_: Palette | None = None
        self._cache: tuple[int, QSize, QPixmap] | None = None

    def set_image(self, image: QImage | None) -> None:
        self.image = image if image is not None and not image.isNull() else None
        self._cache = None
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        p = self.palette_
        if p is None:
            return
        painter = QPainter(self)
        rect = QRectF(self.rect())
        painter.fillRect(rect, p.color("bg"))
        if self.image is not None and self.width() > 0 and self.height() > 0:
            painter.setOpacity(0.6 if p.dark else 0.4)
            painter.drawPixmap(self.rect(), self._backdrop())
            painter.setOpacity(1.0)
        fade = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        fade.setColorAt(0, alpha(p.bg, 0.25))
        fade.setColorAt(0.6, alpha(p.bg, 0.72))
        fade.setColorAt(1, p.color("bg"))
        painter.fillRect(rect, fade)
        painter.end()

    def _backdrop(self) -> QPixmap:
        size = self.size()
        key = id(self.image)
        if self._cache and self._cache[0] == key and self._cache[1] == size:
            return self._cache[2]
        # Shrinking to a few pixels and scaling back up is a cheap, soft blur.
        tiny = self.image.scaled(
            12, 18, Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        scale = max(size.width() / tiny.width(), size.height() / tiny.height())
        big = tiny.scaled(
            max(1, round(tiny.width() * scale)),
            max(1, round(tiny.height() * scale)),
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        x = (big.width() - size.width()) // 2
        y = (big.height() - size.height()) // 3
        pixmap = QPixmap.fromImage(big.copy(QRect(x, y, size.width(), size.height())))
        self._cache = (key, size, pixmap)
        return pixmap


class PosterView(QWidget):
    """The show page's poster."""

    def __init__(self, size: QSize, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(size)
        self.image: QImage | None = None
        self.title = ""
        self.palette_: Palette | None = None

    def set_poster(self, image: QImage | None, title: str) -> None:
        self.image = image if image is not None and not image.isNull() else None
        self.title = title
        self.update()

    @property
    def has_poster(self) -> bool:
        return self.image is not None

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        if self.palette_ is None:
            return
        painter = QPainter(self)
        paint_poster(painter, QRectF(self.rect()), self.image, self.title, self.palette_, 12)
        painter.end()


# -------------------------------------------------------------- poster grid
SERIES_ROLE = Qt.ItemDataRole.UserRole + 1
EPISODE_ROLE = Qt.ItemDataRole.UserRole + 2
JOB_ROLE = Qt.ItemDataRole.UserRole + 3


class SeriesGridModel(QAbstractListModel):
    def __init__(self, posters: dict[str, QImage], parent=None) -> None:
        super().__init__(parent)
        self.posters = posters
        self.series: list[Series] = []

    def set_series(self, series: list[Series]) -> None:
        self.beginResetModel()
        self.series = list(series)
        self.endResetModel()

    def series_at(self, row: int) -> Series | None:
        return self.series[row] if 0 <= row < len(self.series) else None

    def append_series(self, series: list[Series]) -> None:
        """Add rows at the end, keeping the view's scroll position and selection."""
        if not series:
            return
        first = len(self.series)
        self.beginInsertRows(QModelIndex(), first, first + len(series) - 1)
        self.series.extend(series)
        self.endInsertRows()

    def replace(self, row: int, series: Series) -> None:
        if 0 <= row < len(self.series):
            self.series[row] = series
            self.dataChanged.emit(self.index(row), self.index(row))

    def poster_ready(self, url: str) -> None:
        for row, series in enumerate(self.series):
            if series.poster == url:
                self.dataChanged.emit(self.index(row), self.index(row))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802, B008
        return 0 if parent.isValid() else len(self.series)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        series = self.series_at(index.row())
        if series is None:
            return None
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return series.title
        if role == SERIES_ROLE:
            return series
        return None


class PosterDelegate(QStyledItemDelegate):
    POSTER = QSize(164, 246)
    TEXT_HEIGHT = 62
    INSET = 6  # room for the focus ring around the poster
    GAP = QSize(16, 18)  # space to the next tile; part of the item so tiles align left

    def __init__(self, palette: Callable[[], Palette], parent=None) -> None:
        super().__init__(parent)
        self.palette = palette

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt API
        return self.tile_size()

    @classmethod
    def tile_size(cls) -> QSize:
        return QSize(
            cls.POSTER.width() + 2 * cls.INSET + cls.GAP.width(),
            cls.POSTER.height() + cls.TEXT_HEIGHT + cls.GAP.height(),
        )

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        p = self.palette()
        series: Series = index.data(SERIES_ROLE)
        image = index.model().posters.get(series.poster or "")
        rect = QRectF(
            option.rect.left() + self.INSET,
            option.rect.top() + self.INSET,
            self.POSTER.width(),
            self.POSTER.height(),
        )
        paint_poster(painter, rect, image, series.title, p)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        state = option.state
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if state & QStyle.StateFlag.State_HasFocus and option.widget and option.widget.hasFocus():
            painter.setPen(QPen(p.color("accent"), 2.5))
            painter.drawRoundedRect(rect.adjusted(-4, -4, 4, 4), 13, 13)
        elif state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(QPen(alpha(p.text, 0.5), 1.5))
            painter.drawRoundedRect(rect.adjusted(-3, -3, 3, 3), 12, 12)

        font = ui_font(14, SEMIBOLD)
        metrics = QFontMetrics(font)
        painter.setFont(font)
        painter.setPen(p.color("text"))
        y = rect.bottom() + 10
        for line in two_lines(metrics, series.title, self.POSTER.width()):
            painter.drawText(
                QRectF(rect.left(), y, rect.width(), metrics.height()),
                int(Qt.AlignmentFlag.AlignLeft),
                line,
            )
            y += metrics.height()
        if series.year:
            painter.setFont(ui_font(12, tabular=True))
            painter.setPen(p.color("muted"))
            painter.drawText(
                QRectF(rect.left(), y + 2, rect.width(), 18),
                int(Qt.AlignmentFlag.AlignLeft),
                str(series.year),
            )
        painter.restore()


# ------------------------------------------------------------- new episodes
NEW_EPISODE_ROLE = Qt.ItemDataRole.UserRole + 4


class NewEpisodesModel(QAbstractListModel):
    def __init__(self, posters: dict[str, QImage], parent=None) -> None:
        super().__init__(parent)
        self.posters = posters
        self.items: list[NewEpisode] = []

    def set_items(self, items: list[NewEpisode]) -> None:
        self.beginResetModel()
        self.items = list(items)
        self.endResetModel()

    def item_at(self, row: int) -> NewEpisode | None:
        return self.items[row] if 0 <= row < len(self.items) else None

    def poster_ready(self, url: str) -> None:
        for row, item in enumerate(self.items):
            if item.series.poster == url:
                self.dataChanged.emit(self.index(row), self.index(row))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802, B008
        return 0 if parent.isValid() else len(self.items)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        item = self.item_at(index.row())
        if item is None:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return item.series.title
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"{item.series.title}\n{episode_label(item.episode)}"
        if role == NEW_EPISODE_ROLE:
            return item
        return None


def episode_label(episode: Episode) -> str:
    """"2. sezon, 5. bölüm" plus the episode's own title when it has one."""
    label = f"{episode.season}. sezon, {episode.episode}. bölüm"
    return f"{label}: {episode.title}" if episode.title else label


class NewEpisodeDelegate(QStyledItemDelegate):
    """A poster with the episode code on it, and what's new underneath."""

    POSTER = QSize(140, 210)
    TEXT_HEIGHT = 64
    INSET = 6
    GAP = QSize(14, 14)

    def __init__(self, palette: Callable[[], Palette], parent=None) -> None:
        super().__init__(parent)
        self.palette = palette

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt API
        return self.tile_size()

    @classmethod
    def tile_size(cls) -> QSize:
        return QSize(
            cls.POSTER.width() + 2 * cls.INSET + cls.GAP.width(),
            cls.POSTER.height() + cls.TEXT_HEIGHT + cls.GAP.height(),
        )

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        p = self.palette()
        item: NewEpisode = index.data(NEW_EPISODE_ROLE)
        series, episode = item.series, item.episode
        image = index.model().posters.get(series.poster or "")
        rect = QRectF(
            option.rect.left() + self.INSET,
            option.rect.top() + self.INSET,
            self.POSTER.width(),
            self.POSTER.height(),
        )
        paint_poster(painter, rect, image, series.title, p)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # The episode code sits on the poster, clear of titles printed near its foot.
        code_font = ui_font(12, SEMIBOLD, tabular=True)
        code = episode_code(episode)
        width = QFontMetrics(code_font).horizontalAdvance(code) + 14
        badge = QRectF(rect.left() + 8, rect.top() + 8, width, 22)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(10, 8, 14, 200))
        painter.drawRoundedRect(badge, 6, 6)
        painter.setFont(code_font)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(badge, int(Qt.AlignmentFlag.AlignCenter), code)

        state = option.state
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if state & QStyle.StateFlag.State_HasFocus and option.widget and option.widget.hasFocus():
            painter.setPen(QPen(p.color("accent"), 2.5))
            painter.drawRoundedRect(rect.adjusted(-4, -4, 4, 4), 13, 13)
        elif state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(QPen(alpha(p.text, 0.5), 1.5))
            painter.drawRoundedRect(rect.adjusted(-3, -3, 3, 3), 12, 12)

        y = rect.bottom() + 9
        title_font = ui_font(14, SEMIBOLD)
        painter.setFont(title_font)
        painter.setPen(p.color("text"))
        painter.drawText(
            QRectF(rect.left(), y, rect.width(), 20), LEFT_MIDDLE,
            elided(title_font, series.title, rect.width()),
        )
        detail_font = ui_font(13)
        painter.setFont(detail_font)
        painter.setPen(p.color("muted"))
        painter.drawText(
            QRectF(rect.left(), y + 20, rect.width(), 18), LEFT_MIDDLE,
            elided(detail_font, episode_title(episode), rect.width()),
        )
        if item.added:
            small = ui_font(12)
            painter.setFont(small)
            painter.drawText(
                QRectF(rect.left(), y + 38, rect.width(), 16), LEFT_MIDDLE,
                elided(small, item.added, rect.width()),
            )
        painter.restore()


# ----------------------------------------------------------------- episodes
class EpisodeModel(QAbstractListModel):
    """Episodes of one season (or all), with the shared selection."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.episodes: list[Episode] = []
        self.visible: list[Episode] = []
        self.selected: set[str] = set()
        self.season: int | None = None
        self.downloaded: set[str] = set()  # ids with a file on disk
        self.can_stream = False

    def set_downloaded(self, ids: set[str]) -> None:
        if ids != self.downloaded:
            self.downloaded = set(ids)
            if self.visible:
                self.dataChanged.emit(self.index(0), self.index(len(self.visible) - 1))

    def playable(self, row: int) -> bool:
        episode = self.episode_at(row)
        return episode is not None and (episode.id in self.downloaded or self.can_stream)

    def set_episodes(self, episodes: list[Episode]) -> None:
        self.beginResetModel()
        self.episodes = list(episodes)
        self.selected = {episode.id for episode in self.episodes}
        seasons = self.seasons()
        self.season = seasons[0] if len(seasons) > 1 else None
        self._filter()
        self.endResetModel()

    def seasons(self) -> list[int]:
        return sorted({episode.season for episode in self.episodes})

    def set_season(self, season: int | None) -> None:
        self.beginResetModel()
        self.season = season
        self._filter()
        self.endResetModel()

    def _filter(self) -> None:
        self.visible = [
            episode
            for episode in self.episodes
            if self.season is None or episode.season == self.season
        ]

    def episode_at(self, row: int) -> Episode | None:
        return self.visible[row] if 0 <= row < len(self.visible) else None

    def focus(self, episode_id: str) -> int | None:
        """Select only ``episode_id`` and show its season; return its row.

        ``episode_id`` may also be the episode's page URL: a source's new
        episode list can know the page without the id its series page uses.
        """
        key = episode_id.rstrip("/")
        episode = next(
            (e for e in self.episodes if e.id == episode_id or (e.url or "").rstrip("/") == key),
            None,
        )
        if episode is None:
            return None
        self.beginResetModel()
        self.selected = {episode.id}
        if self.season is not None:
            self.season = episode.season
        self._filter()
        self.endResetModel()
        return self.visible.index(episode)

    def toggle(self, row: int) -> None:
        episode = self.episode_at(row)
        if episode is None:
            return
        self.selected ^= {episode.id}
        self.dataChanged.emit(self.index(row), self.index(row))

    def visible_all_selected(self) -> bool:
        return bool(self.visible) and all(e.id in self.selected for e in self.visible)

    def set_visible_selected(self, selected: bool) -> None:
        ids = {episode.id for episode in self.visible}
        self.selected = self.selected | ids if selected else self.selected - ids
        if self.visible:
            self.dataChanged.emit(self.index(0), self.index(len(self.visible) - 1))

    def chosen(self) -> list[Episode]:
        return [episode for episode in self.episodes if episode.id in self.selected]

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802, B008
        return 0 if parent.isValid() else len(self.visible)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        episode = self.episode_at(index.row())
        if episode is None:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return episode_title(episode)
        if role == Qt.ItemDataRole.CheckStateRole:
            checked = episode.id in self.selected
            return Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        if role == EPISODE_ROLE:
            return episode
        return None


class EpisodeDelegate(QStyledItemDelegate):
    HEIGHT = 52

    def __init__(
        self, palette: Callable[[], Palette], accent: Callable[[], QColor], parent=None
    ) -> None:
        super().__init__(parent)
        self.palette = palette
        self.accent = accent

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt API
        # List mode stretches rows to the viewport; a small width avoids a scrollbar.
        return QSize(120, self.HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        p = self.palette()
        accent = self.accent()
        episode: Episode = index.data(EPISODE_ROLE)
        checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
        rect = QRectF(option.rect).adjusted(0, 1, 0, -1)
        state = option.state

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(p.color("raised"))
            painter.drawRoundedRect(rect, 10, 10)
        if state & QStyle.StateFlag.State_HasFocus and option.widget and option.widget.hasFocus():
            painter.setPen(QPen(alpha(accent, 0.8), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 10, 10)

        box = QRectF(rect.left() + 14, rect.center().y() - 11, 22, 22)
        if checked:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawEllipse(box)
            painter.drawPixmap(
                box.adjusted(3, 3, -3, -3).toRect(), icons.pixmap("check", on_color(accent), 16)
            )
        else:
            painter.setPen(QPen(p.color("line"), 1.8))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(box.adjusted(1, 1, -1, -1))

        number = heading_font(18, BOLD)
        number.setFeature(QFont.Tag("tnum"), 1)
        painter.setFont(number)
        painter.setPen(p.color("text") if checked else p.color("muted"))
        painter.drawText(
            QRectF(rect.left() + 52, rect.top(), 40, rect.height()),
            LEFT_MIDDLE,
            str(episode.episode),
        )

        model: EpisodeModel = index.model()
        right = rect.right() - 18
        if model.playable(index.row()):
            button = play_rect(rect)
            paint_play(painter, button, p, accent, bool(state & QStyle.StateFlag.State_MouseOver))
            right = button.left() - 14

        code_font = ui_font(12, tabular=True)
        code = episode_code(episode)
        code_width = QFontMetrics(code_font).horizontalAdvance(code)
        painter.setFont(code_font)
        painter.setPen(p.color("muted"))
        painter.drawText(
            QRectF(right - code_width, rect.top(), code_width, rect.height()), LEFT_MIDDLE, code
        )
        right -= code_width + 16
        if episode.id in model.downloaded:
            mark_font = ui_font(12, SEMIBOLD)
            mark = "İndirildi"
            mark_width = QFontMetrics(mark_font).horizontalAdvance(mark)
            painter.setFont(mark_font)
            painter.setPen(p.color("success"))
            painter.drawText(
                QRectF(right - mark_width, rect.top(), mark_width, rect.height()),
                LEFT_MIDDLE,
                mark,
            )
            right -= mark_width + 16

        title_font = ui_font(14)
        title_rect = QRectF(rect.left() + 96, rect.top(), right - rect.left() - 96, rect.height())
        painter.setFont(title_font)
        painter.setPen(p.color("text") if checked else p.color("muted"))
        painter.drawText(
            title_rect, LEFT_MIDDLE, elided(title_font, episode_title(episode), title_rect.width())
        )
        painter.restore()

    @staticmethod
    def play_rect(row: QRect) -> QRectF:
        return play_rect(QRectF(row).adjusted(0, 1, 0, -1))


# ----------------------------------------------------------------- downloads
class JobModel(QAbstractListModel):
    """The download manager's jobs."""

    def __init__(self, poster_for: Callable[[DownloadJob], QImage | None], parent=None) -> None:
        super().__init__(parent)
        self.poster_for = poster_for
        self.jobs: list[DownloadJob] = []
        self._rows: dict[int, int] = {}

    def set_jobs(self, jobs) -> None:
        self.beginResetModel()
        self.jobs = list(jobs)
        self._rows = {id(job): row for row, job in enumerate(self.jobs)}
        self.endResetModel()

    def job_at(self, row: int) -> DownloadJob | None:
        return self.jobs[row] if 0 <= row < len(self.jobs) else None

    def row_of(self, job: DownloadJob) -> int | None:
        return self._rows.get(id(job))

    def job_changed(self, job: DownloadJob) -> bool:
        """Repaint ``job``'s row; False if the model doesn't hold it."""
        row = self._rows.get(id(job))
        if row is None:
            return False
        self.dataChanged.emit(self.index(row), self.index(row))
        return True

    def repaint_all(self) -> None:
        if self.jobs:
            self.dataChanged.emit(self.index(0), self.index(len(self.jobs) - 1))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802, B008
        return 0 if parent.isValid() else len(self.jobs)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        job = self.job_at(index.row())
        if job is None:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return status_text(job)
        if role == Qt.ItemDataRole.ToolTipRole:
            return strip_ansi(job.error) if job.error else str(job.dest)
        if role == JOB_ROLE:
            return job
        return None


def status_text(job: DownloadJob) -> str:
    """What the right-hand side of a download row says."""
    if job.status is JobStatus.RUNNING:
        return f"{percent(job.progress)}  {transfer_text(job)}".strip()
    return STATUS_STYLE[job.status][0]


def transfer_text(job: DownloadJob) -> str:
    parts = [job.speed, f"{job.eta} kaldı" if job.eta else ""]
    return ", ".join(part for part in parts if part)


class JobDelegate(QStyledItemDelegate):
    HEIGHT = 82
    THUMB = QSize(42, 63)
    STATUS_WIDTH = 190

    def __init__(self, palette: Callable[[], Palette], parent=None) -> None:
        super().__init__(parent)
        self.palette = palette

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt API
        return QSize(120, self.HEIGHT)

    @staticmethod
    def play_rect(row: QRect) -> QRectF:
        return play_rect(QRectF(row).adjusted(0, 2, 0, -2), 16)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        p = self.palette()
        job: DownloadJob = index.data(JOB_ROLE)
        episode = job.episode
        rect = QRectF(option.rect).adjusted(0, 2, 0, -2)
        label, color_name = STATUS_STYLE[job.status]
        color = p.color(color_name)
        state = option.state
        selected = bool(state & QStyle.StateFlag.State_Selected)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if selected or state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(p.color("raised") if selected else alpha(p.raised, 0.55))
            painter.drawRoundedRect(rect, 12, 12)

        thumb = QRectF(
            rect.left() + 12,
            rect.center().y() - self.THUMB.height() / 2,
            self.THUMB.width(),
            self.THUMB.height(),
        )
        paint_poster(painter, thumb, index.model().poster_for(job), episode.series_title, p, 6)
        if job.status in (JobStatus.CANCELLED, JobStatus.FAILED):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(alpha(p.bg, 0.5))
            painter.drawRoundedRect(thumb, 6, 6)

        left = thumb.right() + 16
        text_width = rect.right() - left - self.STATUS_WIDTH - 24
        top = rect.top() + 16

        code_font = ui_font(12, tabular=True)
        code = episode_code(episode)
        code_width = QFontMetrics(code_font).horizontalAdvance(code) + 10
        painter.setFont(code_font)
        painter.setPen(p.color("muted"))
        painter.drawText(QRectF(left, top, code_width, 22), LEFT_MIDDLE, code)
        title_font = ui_font(15, SEMIBOLD)
        painter.setFont(title_font)
        painter.setPen(p.color("text"))
        painter.drawText(
            QRectF(left + code_width, top, text_width - code_width, 22),
            LEFT_MIDDLE,
            elided(title_font, episode_title(episode), text_width - code_width),
        )

        second, second_color = episode.series_title, p.color("muted")
        if job.error:
            second, second_color = one_line(job.error), p.color("error")
        second_font = ui_font(13)
        painter.setFont(second_font)
        painter.setPen(second_color)
        painter.drawText(
            QRectF(left, top + 24, text_width, 20),
            LEFT_MIDDLE,
            elided(second_font, second, text_width),
        )

        status_right = rect.right() - 18
        if job.status is JobStatus.DONE:
            button = play_rect(rect, 16)
            lit = bool(state & QStyle.StateFlag.State_MouseOver)
            paint_play(painter, button, p, p.color("accent"), lit)
            status_right = button.left() - 14
        status_rect = QRectF(status_right - self.STATUS_WIDTH, top, self.STATUS_WIDTH, 22)
        if job.status is JobStatus.DONE:
            status_rect.moveTop(rect.center().y() - 11)  # alone on the right; centre it
        if job.status is JobStatus.RUNNING:
            number = heading_font(18, BOLD)
            number.setFeature(QFont.Tag("tnum"), 1)
            painter.setFont(number)
            painter.setPen(p.color("text"))
            painter.drawText(status_rect, RIGHT_MIDDLE, percent(job.progress))
            painter.setFont(ui_font(12, tabular=True))
            painter.setPen(p.color("muted"))
            painter.drawText(status_rect.translated(0, 24), RIGHT_MIDDLE, transfer_text(job))
        else:
            painter.setFont(ui_font(13, SEMIBOLD))
            painter.setPen(color)
            painter.drawText(status_rect, RIGHT_MIDDLE, label)

        if job.status is JobStatus.RUNNING or (job.progress > 0 and not job.is_finished):
            bar = QRectF(left, rect.bottom() - 12, rect.right() - left - 18, 3)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(p.color("line") if selected else p.color("raised"))
            painter.drawRoundedRect(bar, 1.5, 1.5)
            filled = QRectF(bar)
            filled.setWidth(max(3.0, bar.width() * job.progress))
            painter.setBrush(color if job.status is JobStatus.RUNNING else p.color("muted"))
            painter.drawRoundedRect(filled, 1.5, 1.5)
        painter.restore()
