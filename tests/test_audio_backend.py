from __future__ import annotations

from pathlib import Path

from series_dl.gui import audio_backend


def pulse_socket(tmp_path: Path) -> str:
    (tmp_path / "pulse").mkdir()
    (tmp_path / "pulse" / "native").write_bytes(b"")
    return str(tmp_path)


def test_linux_with_a_pulseaudio_connection_uses_it(tmp_path: Path) -> None:
    env = {"XDG_RUNTIME_DIR": pulse_socket(tmp_path)}
    assert audio_backend(env, "linux") == "pulseaudio"


def test_linux_without_one_leaves_qt_to_choose(tmp_path: Path) -> None:
    assert audio_backend({"XDG_RUNTIME_DIR": str(tmp_path)}, "linux") is None
    assert audio_backend({}, "linux") is None


def test_a_pulse_server_variable_counts(tmp_path: Path) -> None:
    assert audio_backend({"PULSE_SERVER": "tcp:host"}, "linux") == "pulseaudio"


def test_an_explicit_choice_is_respected(tmp_path: Path) -> None:
    env = {"XDG_RUNTIME_DIR": pulse_socket(tmp_path), "QT_AUDIO_BACKEND": "pipewire"}
    assert audio_backend(env, "linux") is None


def test_other_platforms_are_left_alone(tmp_path: Path) -> None:
    env = {"XDG_RUNTIME_DIR": pulse_socket(tmp_path)}
    assert audio_backend(env, "win32") is None
    assert audio_backend(env, "darwin") is None
