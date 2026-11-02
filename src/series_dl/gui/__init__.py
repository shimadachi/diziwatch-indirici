"""Qt (PySide6) desktop GUI for diziwatch-indirici."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

# How long main() lets running downloads stop cleanly after the window closes.
SHUTDOWN_GRACE_SECONDS = 3.0


def audio_backend(environ: Mapping[str, str], platform: str = sys.platform) -> str | None:
    """The Qt audio backend to ask for on this machine, or None to leave Qt's pick.

    Qt prefers PipeWire, but on machines where PulseAudio plays the sound and
    PipeWire only runs alongside it (for screen capture, say), PipeWire's only
    output is a placeholder ("Dummy Output") and the player stays silent. Where
    a PulseAudio connection exists, from a real PulseAudio server or from
    PipeWire's PulseAudio layer, that's the output that reaches the speakers.
    """
    if not platform.startswith("linux") or environ.get("QT_AUDIO_BACKEND"):
        return None
    if environ.get("PULSE_SERVER"):
        return "pulseaudio"
    runtime = environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime, "pulse", "native").exists():
        return "pulseaudio"
    return None


def bundled_ffmpeg_path(path: str, bundle: str | None) -> str:
    """``path`` with the packaged app's own ffmpeg folder put first, if it has one.

    The Windows build ships ffmpeg and ffprobe in an ``ffmpeg`` folder inside
    the bundle; ``bundle`` is that bundle's root (PyInstaller's ``_MEIPASS``),
    or None when running from source.
    """
    if not bundle:
        return path
    folder = Path(bundle, "ffmpeg")
    if not folder.is_dir():
        return path
    return os.pathsep.join([str(folder), path]) if path else str(folder)


def main(argv: list[str] | None = None) -> int:
    from PySide6.QtWidgets import QApplication

    from series_dl.gui.widgets import logo_icon
    from series_dl.gui.window import APP_NAME, MainWindow

    # Downloads look ffmpeg up on PATH, so the packaged one must come first.
    os.environ["PATH"] = bundled_ffmpeg_path(
        os.environ.get("PATH", ""), getattr(sys, "_MEIPASS", None)
    )

    # Before anything touches Qt Multimedia, which reads this once.
    backend = audio_backend(os.environ)
    if backend:
        os.environ["QT_AUDIO_BACKEND"] = backend

    if sys.platform.startswith("win"):
        # Group the window under its own taskbar icon instead of python.exe's.
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_NAME)
        except (AttributeError, OSError):
            pass

    app = QApplication.instance() or QApplication(sys.argv if argv is None else argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(APP_NAME)
    app.setWindowIcon(logo_icon())
    # Fusion draws the same on every platform and follows our palette.
    app.setStyle("Fusion")

    window = MainWindow()
    window.show()
    code = app.exec()
    if window.manager.is_running:
        # The queue is already saved; give downloads a moment to stop cleanly.
        # Anything still stuck after that is a daemon thread and dies with us.
        print("İndirmeler durduruluyor… kaldığı yerden bir sonraki açılışta sürecek.", flush=True)
        window.manager.wait(SHUTDOWN_GRACE_SECONDS)
    return code
