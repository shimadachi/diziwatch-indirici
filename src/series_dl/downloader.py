from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from series_dl.connectors.base import ProgressCallback, SeriesConnector
from series_dl.models import (
    DownloadItem,
    DownloadJob,
    Episode,
    JobStatus,
    Settings,
)
from series_dl.naming import dest_path, unique_path

JobUpdate = Callable[[DownloadJob], None]


class DownloadManager:
    """Owns the queue and downloads up to ``settings.concurrency`` jobs at once."""

    def __init__(
        self,
        connector: SeriesConnector,
        settings: Settings,
        on_update: JobUpdate | None = None,
    ) -> None:
        self.connector = connector
        self.settings = settings
        self.on_update = on_update
        self.jobs: list[DownloadJob] = []
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._workers: list[threading.Thread] = []
        self._active: list[DownloadJob] = []  # jobs a worker has taken
        self._worker_count = 0

    # ------------------------------------------------------------------ queue
    def add_episodes(
        self,
        episodes: Iterable[Episode],
        download_dir: Path | None = None,
    ) -> list[DownloadJob]:
        target_dir = Path(download_dir or self.settings.download_dir).expanduser()
        created: list[DownloadJob] = []
        with self._lock:
            for episode in episodes:
                path = dest_path(
                    target_dir,
                    episode,
                    include_title=self.settings.include_episode_title,
                )
                path = self._reserve_path(path)
                job = DownloadJob(item=DownloadItem(episode=episode, dest=path))
                self.jobs.append(job)
                created.append(job)
        return created

    def restore(self, jobs: Iterable[DownloadJob]) -> None:
        """Re-add jobs saved by a previous session, keeping their paths."""
        with self._lock:
            self.jobs.extend(jobs)

    def _reserve_path(self, path: Path) -> Path:
        """Like unique_path, but also avoids paths already queued on disk."""
        reserved = {job.dest for job in self.jobs}
        candidate = unique_path(path)
        counter = 2
        while candidate in reserved:
            candidate = path.with_name(f"{path.stem} ({counter}){path.suffix}")
            counter += 1
        return unique_path(candidate) if candidate.exists() else candidate

    def retry_failed(self) -> int:
        count = 0
        with self._lock:
            for job in self.jobs:
                if job.status is JobStatus.FAILED:
                    job.status = JobStatus.QUEUED
                    job.progress = 0.0
                    job.speed = ""
                    job.eta = ""
                    job.error = None
                    count += 1
        return count

    def clear_finished(self) -> int:
        with self._lock:
            before = len(self.jobs)
            self.jobs = [job for job in self.jobs if not job.is_finished]
            return before - len(self.jobs)

    # --------------------------------------------------------------- lifecycle
    @property
    def is_running(self) -> bool:
        with self._lock:
            return bool(self._workers)

    def start(self) -> bool:
        """Fill free download slots with queued jobs.

        Up to ``settings.concurrency`` episodes download at once, and each
        worker keeps taking the next queued job until none are left, so jobs
        added while others download start as soon as a slot frees up. Returns
        True if any new worker started.
        """
        with self._lock:
            if self._cancel.is_set():
                if self._workers:
                    return False  # still stopping the previous run
                self._cancel.clear()
            waiting = list(self._unclaimed())
            free = self._slots() - len(self._workers)
            if not waiting or free <= 0:
                return False
            # Jobs stay queued until the connector reports progress, so only
            # the ones actually downloading show as running.
            for job in waiting:
                job.progress = 0.0
                job.speed = ""
                job.eta = ""
                job.error = None
            threads = []
            for _ in range(min(free, len(waiting))):
                self._worker_count += 1
                thread = threading.Thread(
                    target=self._work,
                    name=f"diziwatch-indirici-downloader-{self._worker_count}",
                    daemon=True,
                )
                self._workers.append(thread)
                threads.append(thread)
        for thread in threads:
            thread.start()
        self._emit_many(waiting)
        return True

    def cancel(self) -> None:
        """Stop every download; jobs still waiting for a slot are cancelled too."""
        with self._lock:
            if not self._workers:
                return
            self._cancel.set()
            waiting = list(self._unclaimed())
            for job in waiting:
                job.status = JobStatus.CANCELLED
        self._emit_many(waiting)

    def wait(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                workers = list(self._workers)
            if not workers:
                return
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return
            workers[0].join(remaining)

    def _slots(self) -> int:
        return max(1, int(self.settings.concurrency or 1))

    def _unclaimed(self) -> Iterable[DownloadJob]:
        return (
            job
            for job in self.jobs
            if job.status is JobStatus.QUEUED
            and not any(job is active for active in self._active)
        )

    def _claim(self) -> DownloadJob | None:
        """The next job for the calling worker, or None when it should stop."""
        me = threading.current_thread()
        with self._lock:
            # Lowering the concurrency setting retires workers as they finish.
            job = None
            if not self._cancel.is_set() and len(self._workers) <= self._slots():
                job = next(iter(self._unclaimed()), None)
            if job is None:
                self._workers.remove(me)
                return None
            self._active.append(job)
            return job

    def _work(self) -> None:
        job = self._claim()
        while job is not None:
            try:
                self._run(job)
            finally:
                with self._lock:
                    self._active = [active for active in self._active if active is not job]
            # Claim (or retire) before reporting, so the UI sees the manager
            # idle when the last job's update arrives.
            following = self._claim()
            self._emit(job)
            job = following

    def _run(self, job: DownloadJob) -> None:
        def updater(episode_id: str, percent: float, speed: str, eta: str) -> None:
            if episode_id == job.episode.id:
                self._update_progress(job, percent, speed, eta)

        progress: ProgressCallback = updater
        try:
            results = self.connector.download([job.item], progress, self._cancel)
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI per job
            self._finish(job, None, error=str(exc) or exc.__class__.__name__)
            return
        result = next((r for r in results if r.episode_id == job.episode.id), None)
        self._finish(job, result)

    def _finish(self, job: DownloadJob, result, error: str | None = None) -> None:
        with self._lock:
            if job.is_finished:
                return
            if error is not None:
                job.status = JobStatus.FAILED
                job.error = error
            elif result is None:
                if self._cancel.is_set():
                    job.status = JobStatus.CANCELLED
                else:
                    job.status = JobStatus.FAILED
                    job.error = "bağlayıcı sonuç döndürmedi"
            elif result.ok:
                job.status = JobStatus.DONE
                job.progress = 1.0
                if result.path is not None:
                    job.item.dest = Path(result.path)
            else:
                job.status = JobStatus.FAILED
                job.error = result.error or "indirme başarısız"

    def _report_progress(
        self, episode_id: str, percent: float, speed: str, eta: str
    ) -> None:
        with self._lock:
            job = next(
                (j for j in self.jobs if j.episode.id == episode_id and not j.is_finished),
                None,
            )
        if job is not None:
            self._update_progress(job, percent, speed, eta)

    def _update_progress(
        self, job: DownloadJob, percent: float, speed: str, eta: str
    ) -> None:
        percent = float(percent)
        if percent > 1.0:
            percent = percent / 100.0
        percent = max(0.0, min(1.0, percent))
        with self._lock:
            if job.is_finished:
                return
            job.status = JobStatus.RUNNING
            job.progress = percent
            job.speed = speed or job.speed
            job.eta = eta or job.eta
        self._emit(job)

    def _emit(self, job: DownloadJob) -> None:
        if self.on_update is not None:
            self.on_update(job)

    def _emit_many(self, jobs: Iterable[DownloadJob]) -> None:
        for job in jobs:
            self._emit(job)
