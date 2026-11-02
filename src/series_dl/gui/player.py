"""Outside players, for when the in-app player can't handle something.

A stream goes to mpv or VLC, which can send the headers (Referer, User-Agent)
a source may require; a downloaded file goes to the desktop's default app.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from series_dl.models import Stream

KNOWN = ("mpv", "vlc")


@dataclass(frozen=True)
class Player:
    kind: str  # "mpv", "vlc", or "other" for a player we don't know the flags of
    path: str

    @property
    def name(self) -> str:
        return {"mpv": "mpv", "vlc": "VLC"}.get(self.kind, Path(self.path).stem)


def player_kind(path: str) -> str:
    stem = Path(path).stem.lower()
    for kind in KNOWN:
        if stem == kind or stem.startswith(f"{kind}."):
            return kind
    return "other"


def _candidates() -> list[str]:
    """Usual install locations that may not be on PATH."""
    if sys.platform.startswith("win"):
        names = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
        roots = [os.environ.get(name) for name in names]
        paths = []
        for root in filter(None, roots):
            paths += [
                str(Path(root) / "mpv" / "mpv.exe"),
                str(Path(root) / "Programs" / "mpv" / "mpv.exe"),
                str(Path(root) / "VideoLAN" / "VLC" / "vlc.exe"),
            ]
        return paths
    if sys.platform == "darwin":
        return [
            "/Applications/mpv.app/Contents/MacOS/mpv",
            "/Applications/VLC.app/Contents/MacOS/VLC",
        ]
    return ["/usr/bin/mpv", "/usr/bin/vlc", "/snap/bin/mpv", "/snap/bin/vlc"]


def find_player(custom: str = "") -> Player | None:
    """The player set in Ayarlar, else mpv, else VLC; None if there is none."""
    if custom:
        path = shutil.which(custom) or (custom if Path(custom).is_file() else None)
        return Player(player_kind(custom), path) if path else None
    for kind in KNOWN:
        path = shutil.which(kind)
        if path:
            return Player(kind, path)
    for path in _candidates():
        if Path(path).is_file():
            return Player(player_kind(path), path)
    return None


def stream_command(player: Player, stream: Stream, title: str) -> list[str]:
    headers = {key.lower(): (key, value) for key, value in stream.headers.items()}
    referer = headers.pop("referer", (None, None))[1]
    agent = headers.pop("user-agent", (None, None))[1]
    if player.kind == "mpv":
        command = [player.path, f"--force-media-title={title}"]
        if referer:
            command.append(f"--referrer={referer}")
        if agent:
            command.append(f"--user-agent={agent}")
        command += [
            f"--http-header-fields-append={key}: {value}" for key, value in headers.values()
        ]
        return [*command, "--", stream.url]
    if player.kind == "vlc":
        command = [player.path, f"--meta-title={title}"]
        if referer:
            command.append(f"--http-referrer={referer}")
        if agent:
            command.append(f"--http-user-agent={agent}")
        return [*command, stream.url]
    return [player.path, stream.url]


def launch(command: list[str]) -> None:
    """Start the player on its own, so it outlives the app."""
    options: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform.startswith("win"):
        options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    subprocess.Popen(command, **options)  # noqa: S603 - the user's own player


def open_with_system(path: Path) -> bool:
    """Open ``path`` in the desktop's default app for it."""
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices

    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
