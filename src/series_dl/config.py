from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import asdict, fields
from datetime import date
from pathlib import Path

from platformdirs import user_config_dir

from series_dl.models import DownloadItem, DownloadJob, Episode, JobStatus, Series, Settings

APP_NAME = "diziwatch-indirici"
CONFIG_FILENAME = "config.json"
QUEUE_FILENAME = "queue.json"
FAVORITES_FILENAME = "favorites.json"


def config_dir() -> Path:
    """Directory that holds the persisted settings."""
    return Path(user_config_dir(APP_NAME, appauthor=False))


def config_path() -> Path:
    return config_dir() / CONFIG_FILENAME


def queue_path(config_file: Path | None = None) -> Path:
    """The saved queue lives next to the settings file."""
    return (config_file or config_path()).with_name(QUEUE_FILENAME)


def favorites_path(config_file: Path | None = None) -> Path:
    """Favourite shows live next to the settings file."""
    return (config_file or config_path()).with_name(FAVORITES_FILENAME)


def default_download_dir() -> Path:
    """Platform-appropriate default download directory."""
    if sys.platform.startswith("win"):
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / "Downloads" / "Series"

    xdg = os.environ.get("XDG_DOWNLOAD_DIR")
    if xdg:
        return Path(xdg).expanduser() / "Series"
    return Path.home() / "Downloads" / "Series"


def default_settings() -> Settings:
    return Settings(download_dir=default_download_dir()).normalize()


def load_settings(path: Path | None = None) -> Settings:
    """Load settings, falling back to defaults for missing/corrupt files."""
    target = path or config_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default_settings()

    if not isinstance(raw, dict):
        return default_settings()

    try:
        return Settings.from_dict(raw, default_download_dir())
    except (TypeError, ValueError):
        return default_settings()


def save_settings(settings: Settings, path: Path | None = None) -> Path:
    """Atomically persist settings and return the written path."""
    settings.normalize()
    target = path or config_path()
    _write_json(target, settings.to_dict())
    return target


def save_queue(jobs: Iterable[DownloadJob], resume: bool, path: Path | None = None) -> Path:
    """Persist unfinished jobs; ``resume`` restarts them on the next launch."""
    target = path or queue_path()
    pending = [
        {"episode": asdict(job.episode), "dest": str(job.dest)}
        for job in jobs
        if job.status in (JobStatus.QUEUED, JobStatus.RUNNING)
    ]
    if not pending:
        target.unlink(missing_ok=True)
        return target
    _write_json(target, {"resume": resume, "jobs": pending})
    return target


def load_queue(path: Path | None = None) -> tuple[list[DownloadJob], bool]:
    """Load the saved queue as fresh queued jobs, plus the resume flag."""
    target = path or queue_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return [], False
    if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), list):
        return [], False

    known = {field.name for field in fields(Episode)}
    jobs: list[DownloadJob] = []
    for entry in raw["jobs"]:
        try:
            values = {k: v for k, v in entry["episode"].items() if k in known}
            item = DownloadItem(episode=Episode(**values), dest=Path(entry["dest"]))
        except (KeyError, TypeError, AttributeError):
            continue
        jobs.append(DownloadJob(item=item))
    return jobs, bool(raw.get("resume")) and bool(jobs)


def save_favorites(series: Iterable[Series], path: Path | None = None) -> Path:
    """Persist favourite shows in order, most recently added first."""
    target = path or favorites_path()
    entries = []
    for item in series:
        entry = asdict(item)
        entry["released"] = item.released.isoformat() if item.released else None
        entries.append(entry)
    _write_json(target, {"series": entries})
    return target


def load_favorites(path: Path | None = None) -> list[Series]:
    """Load favourite shows; a missing or corrupt file means none."""
    target = path or favorites_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("series"), list):
        return []

    known = {field.name for field in fields(Series)}
    favorites: list[Series] = []
    seen: set[str] = set()
    for entry in raw["series"]:
        try:
            values = {k: v for k, v in entry.items() if k in known}
            released = values.get("released")
            values["released"] = date.fromisoformat(released) if released else None
            values["genres"] = list(values.get("genres") or [])
            series = Series(**values)
        except (TypeError, ValueError, AttributeError):
            continue
        if not isinstance(series.id, str) or not series.id or series.id in seen:
            continue
        seen.add(series.id)
        favorites.append(series)
    return favorites


def _write_json(target: Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}-", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
