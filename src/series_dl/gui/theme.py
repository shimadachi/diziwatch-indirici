from __future__ import annotations

from dataclasses import dataclass
from importlib.resources import files

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QImage, QPalette
from PySide6.QtWidgets import QApplication

DARK = "gece"
LIGHT = "gunduz"
SYSTEM = "system"
DEFAULT_THEME = DARK
THEME_LABELS = {DARK: "Gece", LIGHT: "Gündüz", SYSTEM: "Sistem"}
# "light" is what early versions of the app saved for Gündüz.
_LIGHT_ALIASES = {LIGHT, "light"}

DISPLAY_FAMILY = "Bricolage Grotesque 96pt"
HEADING_FAMILY = "Bricolage Grotesque 12pt"
UI_FAMILY = "Instrument Sans"
EMOJI_FAMILIES = ("Noto Color Emoji", "Apple Color Emoji", "Segoe UI Emoji")
_FONT_FILES = (
    "BricolageGrotesque96pt-Bold.ttf",
    "BricolageGrotesque12pt-SemiBold.ttf",
    "BricolageGrotesque12pt-Bold.ttf",
    "InstrumentSans-Regular.ttf",
    "InstrumentSans-Medium.ttf",
    "InstrumentSans-SemiBold.ttf",
)
_fonts_loaded = False


@dataclass(frozen=True)
class Palette:
    """A dark auditorium (Gece) or its daylight counterpart (Gündüz)."""

    name: str
    dark: bool
    bg: str
    surface: str
    raised: str
    line: str
    text: str
    muted: str
    accent: str  # marquee amber, used until a show's poster sets its own
    success: str
    error: str

    def color(self, name: str) -> QColor:
        return QColor(getattr(self, name))


GECE = Palette(
    DARK, True,
    bg="#16121d", surface="#1f1a28", raised="#2a2335", line="#3a3147",
    text="#f1ecf7", muted="#a39ab3",
    accent="#f2b544", success="#6fd3a0", error="#ff6f7d",
)
GUNDUZ = Palette(
    LIGHT, False,
    bg="#f6f3f8", surface="#ffffff", raised="#ece6f2", line="#dbd2e4",
    text="#1e1828", muted="#665d73",
    accent="#a96c00", success="#1f8a57", error="#cc2f43",
)


def canonical(name: str) -> str:
    """Map any saved theme name onto Gece/Gündüz/Sistem; unknown ones are Gece."""
    if name == SYSTEM:
        return SYSTEM
    return LIGHT if name in _LIGHT_ALIASES else DARK


def resolve(name: str) -> Palette:
    choice = canonical(name)
    if choice == SYSTEM:
        hints = QGuiApplication.styleHints()
        return GUNDUZ if hints.colorScheme() == Qt.ColorScheme.Light else GECE
    return GUNDUZ if choice == LIGHT else GECE


# ------------------------------------------------------------------- fonts
def load_fonts() -> None:
    """Register the bundled typefaces once; Qt falls back quietly if one fails."""
    global _fonts_loaded
    if _fonts_loaded:
        return
    _fonts_loaded = True
    folder = files("series_dl.gui").joinpath("resources/fonts")
    for name in _FONT_FILES:
        QFontDatabase.addApplicationFont(str(folder.joinpath(name)))


def _font(family: str, px: int, weight: QFont.Weight) -> QFont:
    font = QFont(family)
    font.setPixelSize(px)
    font.setWeight(weight)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return font


def display_font(px: int) -> QFont:
    """Show titles and page headlines: the 96pt optical cut, tightly set."""
    font = _font(DISPLAY_FAMILY, px, QFont.Weight.Bold)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 97)
    return font


def heading_font(px: int, weight: QFont.Weight = QFont.Weight.DemiBold) -> QFont:
    return _font(HEADING_FAMILY, px, weight)


def ui_font(
    px: int = 14, weight: QFont.Weight = QFont.Weight.Normal, tabular: bool = False
) -> QFont:
    font = _font(UI_FAMILY, px, weight)
    if tabular:
        font.setFeature(QFont.Tag("tnum"), 1)
    return font


def with_emoji(font: QFont) -> QFont:
    """``font``, falling back to a colour emoji font for flags and the like."""
    font.setFamilies([*font.families(), *EMOJI_FAMILIES])
    return font


# ----------------------------------------------------------------- colour
def mix(a: str | QColor, b: str | QColor, amount: float) -> QColor:
    """``a`` mixed with ``amount`` (0..1) of ``b``."""
    first, second = QColor(a), QColor(b)
    return QColor.fromRgbF(
        first.redF() + (second.redF() - first.redF()) * amount,
        first.greenF() + (second.greenF() - first.greenF()) * amount,
        first.blueF() + (second.blueF() - first.blueF()) * amount,
    )


def alpha(color: str | QColor, value: float) -> QColor:
    result = QColor(color)
    result.setAlphaF(value)
    return result


def argb(color: str | QColor, value: float) -> str:
    """Stylesheet colour with transparency."""
    return alpha(color, value).name(QColor.NameFormat.HexArgb)


def on_color(color: QColor) -> QColor:
    """Ink or white, whichever reads better on ``color``."""
    r, g, b = (_linear(c) for c in (color.redF(), color.greenF(), color.blueF()))
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return QColor("#16121d") if luminance > 0.3 else QColor("#ffffff")


def _linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def poster_accent(image: QImage | None, palette: Palette) -> QColor:
    """The poster's most vivid colour, tuned to read on ``palette``.

    Pixels vote for a hue bucket weighted by how saturated and bright they
    are, so a red title card beats a large grey sky.
    """
    if image is None or image.isNull():
        return palette.color("accent")
    small = image.scaled(24, 36, Qt.AspectRatioMode.IgnoreAspectRatio)
    buckets: dict[int, list[float]] = {}
    for y in range(small.height()):
        for x in range(small.width()):
            color = small.pixelColor(x, y)
            hue, sat, val = color.hsvHueF(), color.hsvSaturationF(), color.valueF()
            if hue < 0 or sat < 0.25 or val < 0.25:
                continue
            weight = sat * val
            bucket = buckets.setdefault(int(hue * 18) % 18, [0.0, 0.0, 0.0])
            bucket[0] += weight
            bucket[1] += hue * weight
            bucket[2] += sat * weight
    if not buckets:
        return palette.color("accent")
    total, hue_sum, sat_sum = max(buckets.values(), key=lambda bucket: bucket[0])
    hue = hue_sum / total
    saturation = min(0.85, max(0.55, sat_sum / total))
    lightness = 0.68 if palette.dark else 0.40
    return QColor.fromHslF(hue, saturation, lightness)


# ------------------------------------------------------------------ apply
def apply(app: QApplication, name: str) -> Palette:
    load_fonts()
    palette = resolve(name)
    app.setFont(ui_font(14))
    app.setPalette(_qpalette(palette))
    app.setStyleSheet(stylesheet(palette))
    return palette


def _qpalette(p: Palette) -> QPalette:
    palette = QPalette()
    role = QPalette.ColorRole
    for color_role, value in (
        (role.Window, p.bg),
        (role.WindowText, p.text),
        (role.Base, p.surface),
        (role.AlternateBase, p.raised),
        (role.Text, p.text),
        (role.Button, p.raised),
        (role.ButtonText, p.text),
        (role.Highlight, p.accent),
        (role.HighlightedText, on_color(QColor(p.accent)).name()),
        (role.ToolTipBase, p.raised),
        (role.ToolTipText, p.text),
        (role.PlaceholderText, p.muted),
        (role.Link, p.accent),
        (role.Mid, p.line),
        (role.Light, p.raised),
        (role.Midlight, p.raised),
        (role.Dark, p.bg),
        (role.Shadow, "#000000"),
    ):
        palette.setColor(color_role, QColor(value))
    disabled = QPalette.ColorGroup.Disabled
    for color_role in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(disabled, color_role, QColor(p.muted))
    return palette


def stylesheet(p: Palette) -> str:
    hover = mix(p.raised, p.text, 0.06).name()
    return f"""
/* Fonts come from QApplication.setFont and setFont() calls: a font rule here
   would override every one of them. */
QWidget {{ color: {p.text}; }}
QMainWindow, #content {{ background: {p.bg}; }}
QToolTip {{
    background: {p.raised}; color: {p.text}; border: 1px solid {p.line};
    padding: 5px 8px; border-radius: 6px;
}}

#sidebar {{ background: {p.surface}; border-right: 1px solid {p.line}; }}
#wordmark {{ font-family: "{HEADING_FAMILY}"; font-size: 17px; font-weight: 700; }}
QPushButton[nav="true"] {{
    background: transparent; border: 1px solid transparent; border-radius: 10px;
    padding: 9px 12px; text-align: left; color: {p.muted}; font-weight: 500;
}}
QPushButton[nav="true"]:hover {{ background: {p.raised}; color: {p.text}; }}
QPushButton[nav="true"]:checked {{ background: {p.raised}; color: {p.text}; font-weight: 600; }}
QPushButton[nav="true"]:focus {{ border-color: {argb(p.accent, 0.6)}; }}
QPushButton#mini-status {{
    background: transparent; border: 1px solid transparent; border-radius: 10px;
    padding: 10px 12px; text-align: left;
}}
QPushButton#mini-status:hover {{ background: {p.raised}; }}

QLabel {{ background: transparent; }}
QLabel[role="muted"] {{ color: {p.muted}; }}
QLabel[role="small"] {{ color: {p.muted}; font-size: 12px; }}
QLabel[role="section"] {{
    font-family: "{HEADING_FAMILY}"; font-size: 18px; font-weight: 600;
}}

QLineEdit, QPlainTextEdit {{
    background: {p.surface}; border: 1px solid {p.line}; border-radius: 10px;
    padding: 8px 12px; selection-background-color: {argb(p.accent, 0.4)};
    selection-color: {p.text};
}}
QLineEdit:focus, QPlainTextEdit:focus {{ border-color: {p.accent}; }}
QLineEdit#search {{ font-size: 17px; padding: 13px 14px 13px 8px; border-radius: 16px; }}
QLineEdit#search[compact="true"] {{
    font-size: 15px; padding: 8px 12px 8px 6px; border-radius: 12px;
}}

QPushButton {{
    background: {p.raised}; border: 1px solid transparent; border-radius: 10px;
    padding: 8px 16px; font-weight: 500;
}}
QPushButton:hover {{ background: {hover}; }}
QPushButton:focus {{ border-color: {p.accent}; }}
QPushButton:disabled {{ color: {p.muted}; background: {argb(p.raised, 0.5)}; }}
QPushButton[kind="ghost"] {{ background: transparent; color: {p.muted}; padding: 7px 10px; }}
QPushButton[kind="ghost"]:hover {{ background: {p.raised}; color: {p.text}; }}
QPushButton[kind="ghost"]:disabled {{ background: transparent; }}
QPushButton[kind="link"] {{
    background: transparent; border-radius: 6px; padding: 2px 0; font-weight: 600;
    text-align: left;
}}
QPushButton[kind="link"]:hover {{ background: transparent; }}
QPushButton[kind="tag"] {{
    background: {argb(p.bg, 0.45)}; color: {p.text}; border: 1px solid {argb(p.text, 0.22)};
    border-radius: 9px; padding: 2px 10px;
}}
QPushButton[kind="tag"]:hover {{ background: {argb(p.bg, 0.65)}; }}
QPushButton[kind="tag"]:focus {{ border-color: {p.accent}; }}
QPushButton[kind="segment"] {{
    background: transparent; color: {p.muted}; border-radius: 8px; padding: 6px 14px;
}}
QPushButton[kind="segment"]:hover {{ color: {p.text}; }}
QPushButton[kind="segment"]:checked {{ background: {p.raised}; color: {p.text}; font-weight: 600; }}
QWidget#segmented {{ background: {p.surface}; border: 1px solid {p.line}; border-radius: 11px; }}

QComboBox {{
    background: {p.surface}; border: 1px solid {p.line}; border-radius: 10px;
    padding: 7px 12px; min-height: 22px;
    /* A scrolling list of maxVisibleItems, not every option down the screen. */
    combobox-popup: 0;
}}
QComboBox:hover {{ border-color: {p.muted}; }}
QComboBox:focus, QComboBox:on {{ border-color: {p.accent}; }}
QComboBox[active="true"] {{ border-color: {argb(p.accent, 0.7)}; background: {argb(p.accent, 0.1)}; }}
QComboBox:disabled {{ color: {p.muted}; }}
QComboBox::drop-down {{ border: none; width: 28px; }}
QComboBox::down-arrow {{ image: none; width: 0; height: 0; }}
QComboBox QAbstractItemView {{
    background: {p.raised}; border: 1px solid {p.line}; border-radius: 8px; padding: 4px;
    outline: none; selection-background-color: {argb(p.accent, 0.25)}; selection-color: {p.text};
}}
QComboBox QAbstractItemView::item {{
    min-height: 30px; padding: 0 10px; border-radius: 6px; color: {p.text};
}}
QComboBox QAbstractItemView::item:hover {{ background: {hover}; }}
QComboBox QAbstractItemView::item:selected {{ background: {argb(p.accent, 0.25)}; }}

QListView {{ background: transparent; border: none; outline: none; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {p.line}; border-radius: 3px; min-height: 32px; }}
QScrollBar::handle:vertical:hover {{ background: {p.muted}; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {p.line}; border-radius: 3px; min-width: 32px; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
    background: none; height: 0; width: 0;
}}

QProgressBar {{
    background: {p.raised}; border: none; border-radius: 2px;
    min-height: 4px; max-height: 4px;
}}
QProgressBar::chunk {{ background: {p.accent}; border-radius: 2px; }}

QSlider::groove:horizontal {{ height: 4px; background: {p.raised}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {p.accent}; border-radius: 2px; }}
QSlider::handle:horizontal {{
    background: {p.text}; width: 18px; height: 18px; margin: -7px 0; border-radius: 9px;
}}
QSlider::handle:horizontal:focus {{ background: {p.accent}; }}

QFrame#toast {{ background: {p.raised}; border: 1px solid {p.line}; border-radius: 12px; }}
QFrame#error-box {{
    background: {argb(p.error, 0.08)}; border: 1px solid {argb(p.error, 0.35)};
    border-radius: 12px;
}}
QFrame#error-box QPlainTextEdit {{ background: transparent; border: none; padding: 0; }}
QFrame#about {{ border-top: 1px solid {p.line}; }}
"""
