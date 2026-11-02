from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from series_dl.connectors.tracks import keep_one_audio, pick_subtitle
from series_dl.models import Subtitle

DATA = Path(__file__).parent / "data"

TR = Subtitle("https://x/tr.vtt", "tur", "")
EN = Subtitle("https://x/en.vtt", "en", "English")
NAMED_TR = Subtitle("https://x/1.vtt", "", "Türkçe")
FORCED_TR = Subtitle("https://x/f.vtt", "tr", "Türkçe Forced")
FORCED_EN = Subtitle("https://x/fe.vtt", "en", "İngilizce Forced")


@pytest.mark.parametrize(
    ("offered", "preferred", "expected"),
    [
        ([EN, TR], "tr", TR),  # "tur" counts as Turkish
        ([EN, NAMED_TR], "tr", NAMED_TR),  # so does a track only named "Türkçe"
        ([EN, TR], "de", EN),  # not on offer: the source's first
        ([EN], "tr", EN),  # a lone subtitle, whatever its language
        ([], "tr", None),
        ([EN, TR], "", None),  # turned off
        ([FORCED_TR, TR], "tr", TR),  # the full track over the forced one
        ([FORCED_EN, TR], "de", TR),
        ([FORCED_EN], "tr", FORCED_EN),
    ],
)
def test_pick_subtitle(offered, preferred, expected) -> None:
    assert pick_subtitle(offered, preferred) is expected


def audio_languages(path: Path) -> list[str]:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream_tags=language", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return [s.get("tags", {}).get("language") for s in json.loads(probe.stdout)["streams"]]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize(
    ("preferred", "kept"), [("en", ["eng"]), ("ja", ["jpn"]), ("ko", ["jpn"]), ("", ["jpn"])]
)
def test_keep_one_audio(tmp_path: Path, preferred: str, kept: list[str]) -> None:
    path = tmp_path / "dual.mkv"
    shutil.copy(DATA / "dual.mkv", path)
    keep_one_audio(path, preferred)
    assert audio_languages(path) == kept
    assert [p.name for p in tmp_path.iterdir()] == ["dual.mkv"]


def test_keep_one_audio_leaves_a_broken_file_alone(tmp_path: Path) -> None:
    path = tmp_path / "broken.mkv"
    shutil.copy(DATA / "broken.mkv", path)
    keep_one_audio(path, "ja")
    assert path.read_bytes() == (DATA / "broken.mkv").read_bytes()
