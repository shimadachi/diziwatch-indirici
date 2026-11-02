# PyInstaller spec for the Windows build: CI (.github/workflows/build.yml) or build-windows.sh.
import os
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

root = Path(SPECPATH).parents[1]
src = root / "src"

# CI sets APP_VERSION (e.g. 0.1.0.42); local builds use the package's own version.
version = os.environ.get("APP_VERSION") or re.search(
    r'__version__ = "([^"]+)"', (src / "series_dl" / "__init__.py").read_text()
).group(1)
numbers = tuple(int(n) for n in re.findall(r"\d+", version))[:4]
numbers += (0,) * (4 - len(numbers))

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=numbers, prodvers=numbers),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("ProductName", "diziwatch-indirici"),
            StringStruct("FileDescription", "diziwatch-indirici"),
            StringStruct("FileVersion", version),
            StringStruct("ProductVersion", version),
            StringStruct("OriginalFilename", "diziwatch-indirici.exe"),
            StringStruct("LegalCopyright", "MIT License"),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
    ],
)

a = Analysis(
    [str(src / "series_dl" / "__main__.py")],
    pathex=[str(src)],
    datas=[
        (str(src / "series_dl" / "gui" / "resources"), "series_dl/gui/resources"),
        # Copied as-is into its own folder, so its DLLs never mix with Qt's own FFmpeg.
        # The app puts this folder first on PATH (series_dl.gui.bundled_ffmpeg_path).
        (str(root / "build" / "ffmpeg"), "ffmpeg"),
    ],
    hiddenimports=collect_submodules("series_dl") + collect_submodules("yt_dlp.extractor"),
    hookspath=[str(Path(SPECPATH) / "hooks")],
    excludes=["tkinter", "pytest", "pytestqt"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="diziwatch-indirici",
    icon=str(Path(SPECPATH) / "icon.ico"),
    version=version_info,
    console=False,
    upx=False,
)
