from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from series_dl import config
from conftest import make_episodes
from series_dl.models import DownloadItem, DownloadJob, JobStatus, Settings


def test_default_download_dir_linux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DOWNLOAD_DIR", str(tmp_path / "xdg"))
    assert config.default_download_dir() == tmp_path / "xdg" / "Series"


def test_default_download_dir_linux_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_DOWNLOAD_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert config.default_download_dir() == tmp_path / "Downloads" / "Series"


def test_default_download_dir_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert config.default_download_dir() == tmp_path / "Downloads" / "Series"


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "config.json"
    settings = Settings(download_dir=tmp_path / "shows", concurrency=4)
    settings.include_episode_title = False
    settings.theme = "nord"

    written = config.save_settings(settings, target)

    assert written == target
    assert target.exists()
    loaded = config.load_settings(target)
    assert loaded.download_dir == tmp_path / "shows"
    assert loaded.concurrency == 4
    assert loaded.include_episode_title is False
    assert loaded.theme == "nord"


def test_audio_defaults_to_japanese_and_subtitles_to_turkish(tmp_path: Path) -> None:
    settings = Settings(download_dir=tmp_path)
    assert (settings.audio_language, settings.subtitle_language) == ("ja", "tr")

    # Version 1 files always saved "" for audio: that was the old default.
    target = tmp_path / "config.json"
    target.write_text(json.dumps({"schema_version": 1, "audio_language": ""}), encoding="utf-8")
    assert config.load_settings(target).audio_language == "ja"

    # From version 2 on, "" means the source's own audio, picked on purpose.
    settings.audio_language = ""
    config.save_settings(settings, target)
    assert config.load_settings(target).audio_language == ""


def test_save_is_atomic_and_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    config.save_settings(Settings(download_dir=tmp_path / "d"), target)
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".config-")]
    assert leftovers == []


def test_load_missing_file_uses_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    loaded = config.load_settings(tmp_path / "does-not-exist.json")
    assert loaded.download_dir == tmp_path / "home" / "Downloads" / "Series"


def test_load_corrupt_file_uses_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    loaded = config.load_settings(broken)
    assert loaded.download_dir == tmp_path / "home" / "Downloads" / "Series"


def test_load_non_dict_json_uses_defaults(tmp_path: Path) -> None:
    target = tmp_path / "list.json"
    target.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    loaded = config.load_settings(target)
    assert isinstance(loaded, Settings)


def test_load_clamps_bad_values(tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    target.write_text(
        json.dumps({"download_dir": str(tmp_path), "concurrency": 0}),
        encoding="utf-8",
    )
    loaded = config.load_settings(target)
    assert loaded.concurrency == 1


def _job(episode, status, dest: Path) -> DownloadJob:
    return DownloadJob(item=DownloadItem(episode=episode, dest=dest), status=status)


def test_queue_round_trip_keeps_only_unfinished(tmp_path: Path) -> None:
    first, second = make_episodes()
    path = tmp_path / "queue.json"
    jobs = [
        _job(first, JobStatus.RUNNING, tmp_path / "a.mkv"),
        _job(second, JobStatus.QUEUED, tmp_path / "b.mkv"),
        _job(first, JobStatus.DONE, tmp_path / "c.mkv"),
        _job(second, JobStatus.CANCELLED, tmp_path / "d.mkv"),
    ]
    config.save_queue(jobs, resume=True, path=path)

    loaded, resume = config.load_queue(path)
    assert resume is True
    assert [job.dest for job in loaded] == [tmp_path / "a.mkv", tmp_path / "b.mkv"]
    assert [job.episode for job in loaded] == [first, second]
    assert all(job.status is JobStatus.QUEUED for job in loaded)


def test_save_queue_removes_file_when_nothing_pending(tmp_path: Path) -> None:
    path = tmp_path / "queue.json"
    path.write_text("{}")
    first, _ = make_episodes()
    config.save_queue([_job(first, JobStatus.DONE, tmp_path / "a.mkv")], resume=False, path=path)
    assert not path.exists()


def test_load_queue_tolerates_missing_and_corrupt(tmp_path: Path) -> None:
    path = tmp_path / "queue.json"
    assert config.load_queue(path) == ([], False)
    path.write_text("not json")
    assert config.load_queue(path) == ([], False)
    path.write_text(json.dumps({"resume": True, "jobs": [{"dest": "x"}]}))
    assert config.load_queue(path) == ([], False)


def test_queue_path_sits_next_to_config(tmp_path: Path) -> None:
    assert config.queue_path(tmp_path / "config.json") == tmp_path / "queue.json"
