# Replaces PyInstaller's QtQml hook, which bundles every QML module PySide6 ships
# (Quick 3D, Charts, Graphs, ...) along with the Qt libraries they load. The app
# only needs the player's VideoOutput (series_dl/gui/resources/video.qml).
from pathlib import Path

from PyInstaller.utils.hooks.qt import add_qt6_dependencies, pyside6_library_info

# video.qml's imports, and what their qmldir files import in turn.
QML_MODULES = {"QtMultimedia", "QtQuick", "QtQml", "QtQml/Models", "QtQml/WorkerScript"}

hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
qml_root = Path(pyside6_library_info.location["QmlImportsPath"]).resolve()


def qml_module(source: str) -> str | None:
    """The QML module a file belongs to: the nearest folder with a qmldir."""
    path = Path(source).resolve()
    for folder in (path, *path.parents) if path.is_dir() else path.parents:
        if (folder / "qmldir").is_file():
            return folder.relative_to(qml_root).as_posix()
        if folder == qml_root:
            return None
    return None


qml_binaries, qml_datas = pyside6_library_info.collect_qtqml_files()
binaries += [entry for entry in qml_binaries if qml_module(entry[0]) in QML_MODULES]
datas += [entry for entry in qml_datas if qml_module(entry[0]) in QML_MODULES]
