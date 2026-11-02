import os

from series_dl.gui import bundled_ffmpeg_path


def test_running_from_source_leaves_path_alone():
    assert bundled_ffmpeg_path("/usr/bin", None) == "/usr/bin"


def test_bundle_without_ffmpeg_leaves_path_alone(tmp_path):
    assert bundled_ffmpeg_path("/usr/bin", str(tmp_path)) == "/usr/bin"


def test_bundled_ffmpeg_comes_first(tmp_path):
    (tmp_path / "ffmpeg").mkdir()
    folder = str(tmp_path / "ffmpeg")
    assert bundled_ffmpeg_path("/usr/bin", str(tmp_path)) == folder + os.pathsep + "/usr/bin"
    assert bundled_ffmpeg_path("", str(tmp_path)) == folder
