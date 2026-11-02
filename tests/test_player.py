from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from series_dl.gui import player as player_module
from series_dl.gui.player import (
    Player,
    find_player,
    launch,
    player_kind,
    stream_command,
)
from series_dl.models import Stream

STREAM = Stream(
    "https://cdn.example/master.m3u8",
    {"Referer": "https://site/", "User-Agent": "UA/1", "Cookie": "a=b"},
)


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/usr/bin/mpv", "mpv"),
        (r"C:\Program Files\VideoLAN\VLC\vlc.exe", "vlc"),
        ("/Applications/VLC.app/Contents/MacOS/VLC", "vlc"),
        ("/opt/celluloid", "other"),
    ],
)
def test_player_kind(path: str, kind: str) -> None:
    assert player_kind(path.replace("\\", "/")) == kind


def test_find_player_prefers_mpv_then_vlc(monkeypatch) -> None:
    found = {"vlc": "/usr/bin/vlc"}
    monkeypatch.setattr(player_module.shutil, "which", found.get)
    assert find_player() == Player("vlc", "/usr/bin/vlc")
    found["mpv"] = "/usr/bin/mpv"
    assert find_player() == Player("mpv", "/usr/bin/mpv")


def test_find_player_checks_usual_install_paths(monkeypatch, tmp_path: Path) -> None:
    vlc = tmp_path / "vlc.exe"
    vlc.write_bytes(b"")
    monkeypatch.setattr(player_module.shutil, "which", lambda name: None)
    monkeypatch.setattr(player_module, "_candidates", lambda: [str(tmp_path / "mpv.exe"), str(vlc)])
    assert find_player() == Player("vlc", str(vlc))


def test_find_player_none(monkeypatch) -> None:
    monkeypatch.setattr(player_module.shutil, "which", lambda name: None)
    monkeypatch.setattr(player_module, "_candidates", lambda: [])
    assert find_player() is None


def test_custom_player_must_exist(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(player_module.shutil, "which", lambda name: None)
    assert find_player(str(tmp_path / "missing")) is None
    custom = tmp_path / "celluloid"
    custom.write_bytes(b"")
    assert find_player(str(custom)) == Player("other", str(custom))


def test_mpv_gets_every_header() -> None:
    command = stream_command(Player("mpv", "/usr/bin/mpv"), STREAM, "Dizi S01E02")
    assert command == [
        "/usr/bin/mpv",
        "--force-media-title=Dizi S01E02",
        "--referrer=https://site/",
        "--user-agent=UA/1",
        "--http-header-fields-append=Cookie: a=b",
        "--",
        "https://cdn.example/master.m3u8",
    ]


def test_vlc_gets_referer_and_user_agent() -> None:
    command = stream_command(Player("vlc", "vlc"), STREAM, "Dizi S01E02")
    assert command == [
        "vlc",
        "--meta-title=Dizi S01E02",
        "--http-referrer=https://site/",
        "--http-user-agent=UA/1",
        "https://cdn.example/master.m3u8",
    ]


def test_unknown_player_gets_just_the_url() -> None:
    assert stream_command(Player("other", "/opt/p"), STREAM, "t") == ["/opt/p", STREAM.url]


def test_launch_detaches_the_player(monkeypatch) -> None:
    seen: dict = {}

    def fake_popen(command, **options):
        seen.update(command=command, **options)

    monkeypatch.setattr(player_module.subprocess, "Popen", fake_popen)
    launch(["mpv", "x"])
    assert seen["command"] == ["mpv", "x"]
    assert seen["stdin"] is subprocess.DEVNULL
    if sys.platform.startswith("win"):
        assert seen["creationflags"]
    else:
        assert seen["start_new_session"] is True
