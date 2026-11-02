"""Stroke icons drawn on a 24px grid, tinted at render time."""

from __future__ import annotations

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_HEART = (
    "M12 19.5s-7.5-4.6-7.5-10.2A4.1 4.1 0 0 1 12 6.9"
    "a4.1 4.1 0 0 1 7.5 2.4c0 5.6-7.5 10.2-7.5 10.2z"
)

_PATHS = {
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/>',
    "download": '<path d="M12 4v11"/><path d="M7.5 10.5L12 15l4.5-4.5"/><path d="M5 19.5h14"/>',
    "settings": (
        '<path d="M4 7h9"/><path d="M17 7h3"/><circle cx="15" cy="7" r="2"/>'
        '<path d="M4 17h3"/><path d="M11 17h9"/><circle cx="9" cy="17" r="2"/>'
    ),
    "back": '<path d="M14.5 6L8.5 12l6 6"/>',
    "grid": (
        '<rect x="4" y="4" width="6.5" height="6.5" rx="1.5"/>'
        '<rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5"/>'
        '<rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5"/>'
        '<rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5"/>'
    ),
    "more": '<path d="M6.5 9.5L12 15l5.5-5.5"/>',
    "less": '<path d="M6.5 14.5L12 9l5.5 5.5"/>',
    "folder": (
        '<path d="M3.5 7.5a2 2 0 0 1 2-2h4l2 2.5h7a2 2 0 0 1 2 2v7.5'
        'a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/>'
    ),
    "play": '<path d="M8 5.5v13l10-6.5z" fill="currentColor"/>',
    "captions": (
        '<rect x="3" y="5" width="18" height="14" rx="3"/>'
        '<path d="M7 11h3"/><path d="M12.5 11h4.5"/><path d="M7 15h6"/><path d="M15.5 15H17"/>'
    ),
    "audio": (
        '<path d="M5 5.5h14a1.5 1.5 0 0 1 1.5 1.5v8.5a1.5 1.5 0 0 1-1.5 1.5H11l-4.5 3.5V17H5'
        'a1.5 1.5 0 0 1-1.5-1.5V7A1.5 1.5 0 0 1 5 5.5z"/><path d="M8 10h8"/><path d="M8 13h5"/>'
    ),
    "pause": (
        '<rect x="6.5" y="5.5" width="3.5" height="13" rx="1" fill="currentColor"/>'
        '<rect x="14" y="5.5" width="3.5" height="13" rx="1" fill="currentColor"/>'
    ),
    "rewind": '<path d="M5 12a7 7 0 1 0 2.05-4.95"/><path d="M5 4.5V8h3.5"/>',
    "forward": '<path d="M19 12a7 7 0 1 1-2.05-4.95"/><path d="M19 4.5V8h-3.5"/>',
    "next": '<path d="M6 5.5v13l9-6.5z" fill="currentColor"/><path d="M18 5.5v13"/>',
    "volume": (
        '<path d="M4 9.5h3.5L12 5.5v13l-4.5-4H4z" fill="currentColor"/>'
        '<path d="M15.5 9a4 4 0 0 1 0 6"/><path d="M18 6.5a7.5 7.5 0 0 1 0 11"/>'
    ),
    "mute": (
        '<path d="M4 9.5h3.5L12 5.5v13l-4.5-4H4z" fill="currentColor"/>'
        '<path d="M16 9.5l5 5"/><path d="M21 9.5l-5 5"/>'
    ),
    "expand": (
        '<path d="M4 9V4h5"/><path d="M15 4h5v5"/><path d="M20 15v5h-5"/><path d="M9 20H4v-5"/>'
    ),
    "shrink": (
        '<path d="M9 4v5H4"/><path d="M20 9h-5V4"/><path d="M15 20v-5h5"/><path d="M4 15h5v5"/>'
    ),
    "stop": '<rect x="6.5" y="6.5" width="11" height="11" rx="2" fill="currentColor"/>',
    "retry": '<path d="M19 12a7 7 0 1 1-2.05-4.95"/><path d="M19 4.5V8h-3.5"/>',
    "clear": '<path d="M6 6l12 12"/><path d="M18 6L6 18"/>',
    "heart": f'<path d="{_HEART}"/>',
    "heart-filled": f'<path d="{_HEART}" fill="currentColor"/>',
    "check": '<path d="M5.5 12.5l4 4 9-9"/>',
    "film": (
        '<rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8 4v16"/><path d="M16 4v16"/>'
        '<path d="M4 9h4"/><path d="M4 15h4"/><path d="M16 9h4"/><path d="M16 15h4"/>'
    ),
}


def svg(name: str, color: str) -> bytes:
    body = _PATHS[name].replace("currentColor", color)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        f"{body}</svg>"
    ).encode()


def pixmap(name: str, color: QColor | str, size: int = 20, ratio: float = 2.0) -> QPixmap:
    renderer = QSvgRenderer(QByteArray(svg(name, QColor(color).name())))
    image = QPixmap(round(size * ratio), round(size * ratio))
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    renderer.render(painter, QRectF(0, 0, image.width(), image.height()))
    painter.end()
    image.setDevicePixelRatio(ratio)
    return image


def icon(name: str, color: QColor | str, size: int = 20) -> QIcon:
    return QIcon(pixmap(name, color, size))
