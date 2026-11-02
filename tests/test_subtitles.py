from __future__ import annotations

from pathlib import Path

import pytest

from series_dl.gui.subtitles import (
    Cue,
    SubtitleTrack,
    clean_text,
    decode,
    find_sidecars,
    language_label,
    load_sidecars,
    normalize_language,
    parse,
)

VTT = """WEBVTT
Kind: captions

NOTE a comment, not a cue

1
00:00:01.000 --> 00:00:02.500 align:center line:90%
<v Ayşe>Merhaba</v> <i>dünya</i>

00:01:02.250 --> 00:01:04.000
İki
satır
"""

SRT = """1
00:00:01,000 --> 00:00:02,500
Merhaba &amp; hoş geldin

2
01:00:00,100 --> 01:00:01,000
<font color="#ffff00">Bir saat</font>
"""

ASS = r"""[Script Info]
Title: test

[V4+ Styles]
Format: Name, Fontname
Style: Default,Arial

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.50,Default,,0,0,0,,{\i1}Merhaba{\i0}\Nikinci, satır
"""


def test_webvtt() -> None:
    assert parse(VTT) == [
        Cue(1000, 2500, "Merhaba dünya"),
        Cue(62250, 64000, "İki\nsatır"),
    ]


def test_srt() -> None:
    assert parse(SRT) == [
        Cue(1000, 2500, "Merhaba & hoş geldin"),
        Cue(3600100, 3601000, "Bir saat"),
    ]


def test_ass_keeps_commas_in_the_text() -> None:
    assert parse(ASS) == [Cue(1000, 2500, "Merhaba\nikinci, satır")]


def test_windows_turkish_srt_files_decode() -> None:
    data = "1\n00:00:01,000 --> 00:00:02,000\nŞiir, ığdır, çiğdem\n".encode("cp1254")
    assert parse(decode(data))[0].text == "Şiir, ığdır, çiğdem"
    assert decode("﻿WEBVTT".encode()) == "WEBVTT"


def test_clean_text() -> None:
    assert clean_text("{\\an8}<b>Kalın</b>\\Nalt &lt;satır&gt;") == "Kalın\nalt <satır>"


def test_text_at_shows_overlapping_cues() -> None:
    track = SubtitleTrack(
        "Türkçe", "tr", [Cue(2000, 3000, "ikinci"), Cue(1000, 4000, "uzun"), Cue(5000, 6000, "x")]
    )
    assert track.text_at(500) == ""
    assert track.text_at(1500) == "uzun"
    assert track.text_at(2500) == "uzun\nikinci"
    assert track.text_at(4500) == ""
    assert track.text_at(5000) == "x"


@pytest.mark.parametrize(
    ("value", "code"),
    [("tr", "tr"), ("tur", "tr"), ("Turkish", "tr"), ("tr-TR", "tr"), ("tr.forced", "tr"),
     ("Türkçe", "tr"), ("eng", "en"), ("en-US", "en"), ("", ""), ("xx", "xx")],
)
def test_normalize_language(value: str, code: str) -> None:
    assert normalize_language(value) == code


def test_language_label() -> None:
    assert language_label("tur") == "Türkçe"
    assert language_label("xx", "Özel") == "Özel"
    assert language_label("") == "Altyazı"


def test_sidecars_next_to_a_download(tmp_path: Path) -> None:
    video = tmp_path / "Dizi - S01E01 - Pilot.mp4"
    video.write_bytes(b"")
    (tmp_path / "Dizi - S01E01 - Pilot.tr.vtt").write_text(VTT, encoding="utf-8")
    (tmp_path / "Dizi - S01E01 - Pilot.srt").write_text(SRT, encoding="utf-8")
    (tmp_path / "Dizi - S01E01 - Pilot.en.srt").write_text("broken", encoding="utf-8")
    (tmp_path / "Dizi - S01E010 - Başka.tr.vtt").write_text(VTT, encoding="utf-8")  # another
    (tmp_path / "Dizi - S01E01 - Pilot.tr.txt").write_text(VTT, encoding="utf-8")

    found = {(path.name, language) for path, language in find_sidecars(video)}
    assert found == {
        ("Dizi - S01E01 - Pilot.tr.vtt", "tr"),
        ("Dizi - S01E01 - Pilot.srt", ""),
        ("Dizi - S01E01 - Pilot.en.srt", "en"),
    }
    tracks = load_sidecars(video)
    assert sorted(track.label for track in tracks) == ["Dizi - S01E01 - Pilot.srt", "Türkçe"]


def test_language_from_label() -> None:
    from series_dl.gui.subtitles import language_from_label

    assert language_from_label("Türkçe") == "tr"
    assert language_from_label("English") == "en"
    assert language_from_label("Japonca") == "ja"
    assert language_from_label("Altyazı 1") == ""
