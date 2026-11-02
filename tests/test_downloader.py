from __future__ import annotations

import threading
import time
from pathlib import Path

from conftest import (
    BlockingConnector,
    ExplodingConnector,
    FakeConnector,
    make_episodes,
)
from series_dl.downloader import DownloadManager
from series_dl.models import Episode, JobStatus, Settings


def wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met in time")


def test_add_episodes_creates_standardized_paths(settings: Settings) -> None:
    manager = DownloadManager(FakeConnector(settings), settings)

    jobs = manager.add_episodes(make_episodes())

    assert [job.dest.name for job in jobs] == [
        "Test Show - S01E01 - Pilot.mkv",
        "Test Show - S01E02 - Second.mkv",
    ]
    assert all(job.status is JobStatus.QUEUED for job in jobs)


def test_add_episodes_respects_title_setting(settings: Settings) -> None:
    settings.include_episode_title = False
    manager = DownloadManager(FakeConnector(settings), settings)

    jobs = manager.add_episodes(make_episodes())

    assert jobs[0].dest.name == "Test Show - S01E01.mkv"


def test_duplicate_episodes_get_unique_paths(settings: Settings) -> None:
    manager = DownloadManager(FakeConnector(settings), settings)
    episodes = make_episodes()
    episodes.append(episodes[0])

    jobs = manager.add_episodes(episodes)

    assert jobs[0].dest != jobs[2].dest
    assert jobs[2].dest.name == "Test Show - S01E01 - Pilot (2).mkv"


def test_start_downloads_all_and_marks_done(settings: Settings) -> None:
    connector = FakeConnector(settings)
    updates: list[JobStatus] = []
    manager = DownloadManager(
        connector, settings, on_update=lambda job: updates.append(job.status)
    )
    jobs = manager.add_episodes(make_episodes())

    assert manager.start() is True
    manager.wait(3)

    assert all(job.status is JobStatus.DONE for job in jobs)
    assert all(job.progress == 1.0 for job in jobs)
    assert all(job.dest.exists() for job in jobs)
    assert JobStatus.RUNNING in updates


def test_start_without_queue_returns_false(settings: Settings) -> None:
    manager = DownloadManager(FakeConnector(settings), settings)
    assert manager.start() is False


def test_second_start_while_running_is_rejected(settings: Settings) -> None:
    connector = BlockingConnector(settings)
    manager = DownloadManager(connector, settings)
    manager.add_episodes(make_episodes())

    assert manager.start() is True
    assert manager.start() is False
    manager.cancel()
    manager.wait(3)


def test_cancel_marks_remaining_jobs_cancelled(settings: Settings) -> None:
    manager = DownloadManager(BlockingConnector(settings), settings)
    jobs = manager.add_episodes(make_episodes())

    assert manager.start() is True
    wait_until(lambda: manager.is_running)
    manager.cancel()
    manager.wait(3)

    assert all(job.status is JobStatus.CANCELLED for job in jobs)


def test_connector_exception_marks_jobs_failed(settings: Settings) -> None:
    manager = DownloadManager(ExplodingConnector(settings), settings)
    jobs = manager.add_episodes(make_episodes())

    manager.start()
    manager.wait(3)

    assert all(job.status is JobStatus.FAILED for job in jobs)
    assert all(job.error == "boom" for job in jobs)


def test_missing_result_marks_job_failed(settings: Settings) -> None:
    class EmptyConnector(FakeConnector):
        def download(self, items, on_progress, cancel):
            return []

    manager = DownloadManager(EmptyConnector(settings), settings)
    jobs = manager.add_episodes(make_episodes())

    manager.start()
    manager.wait(3)

    assert all(job.status is JobStatus.FAILED for job in jobs)
    assert "sonuç döndürmedi" in (jobs[0].error or "")


def test_retry_failed_requeues(settings: Settings) -> None:
    manager = DownloadManager(ExplodingConnector(settings), settings)
    jobs = manager.add_episodes(make_episodes())
    manager.start()
    manager.wait(3)

    assert manager.retry_failed() == 2
    assert all(job.status is JobStatus.QUEUED for job in jobs)
    assert all(job.error is None for job in jobs)


def test_clear_finished_removes_only_finished(settings: Settings) -> None:
    manager = DownloadManager(FakeConnector(settings), settings)
    manager.add_episodes(make_episodes())
    manager.start()
    manager.wait(3)
    manager.add_episodes([make_episodes()[0]])

    assert manager.clear_finished() == 2
    assert len(manager.jobs) == 1
    assert manager.jobs[0].status is JobStatus.QUEUED


def test_progress_callback_accepts_percentages(settings: Settings) -> None:
    class PercentConnector(FakeConnector):
        def download(self, items, on_progress, cancel):
            from series_dl.models import DownloadResult

            results = []
            for item in items:
                on_progress(item.episode.id, 50, "2MiB/s", "00:01")
                results.append(DownloadResult(item.episode.id, Path("/tmp/fake.mkv")))
            return results

    seen: list[float] = []
    manager = DownloadManager(
        PercentConnector(settings),
        settings,
        on_update=lambda job: seen.append(job.progress),
    )
    jobs = manager.add_episodes(make_episodes())
    manager.start()
    manager.wait(3)

    assert 0.5 in seen
    assert all(job.status is JobStatus.DONE for job in jobs)


def test_batch_jobs_stay_queued_until_progress(settings: Settings) -> None:
    connector = BlockingConnector(settings)
    manager = DownloadManager(connector, settings)
    jobs = manager.add_episodes(make_episodes())

    assert manager.start() is True
    assert all(job.status is JobStatus.QUEUED for job in jobs)

    manager._report_progress(jobs[0].episode.id, 0.3, "1.0MiB/s", "00:10")
    assert jobs[0].status is JobStatus.RUNNING
    assert jobs[1].status is JobStatus.QUEUED

    manager.cancel()
    manager.wait(3)
    assert all(job.status is JobStatus.CANCELLED for job in jobs)


class CountingConnector(FakeConnector):
    """Holds every download until ``gate`` opens and tracks the peak in flight."""

    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        self.gate = threading.Event()
        self.in_flight = 0
        self.peak = 0
        self._count = threading.Lock()

    def download(self, items, on_progress, cancel):
        with self._count:
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        try:
            self.gate.wait(5)
            return super().download(items, on_progress, cancel)
        finally:
            with self._count:
                self.in_flight -= 1


def many_episodes(count: int) -> list[Episode]:
    return [
        Episode(id=f"e{n}", series_id="s1", series_title="Test Show", season=1, episode=n)
        for n in range(1, count + 1)
    ]


def test_downloads_run_up_to_concurrency_at_once(settings: Settings) -> None:
    settings.concurrency = 3
    connector = CountingConnector(settings)
    manager = DownloadManager(connector, settings)
    jobs = manager.add_episodes(many_episodes(5))

    assert manager.start() is True
    wait_until(lambda: connector.in_flight == 3)
    time.sleep(0.05)
    assert connector.in_flight == 3

    connector.gate.set()
    manager.wait(3)
    assert connector.peak == 3
    assert all(job.status is JobStatus.DONE for job in jobs)
    assert not manager.is_running


def test_jobs_added_while_running_fill_free_slots(settings: Settings) -> None:
    settings.concurrency = 3
    connector = CountingConnector(settings)
    manager = DownloadManager(connector, settings)
    manager.add_episodes(many_episodes(1))
    assert manager.start() is True
    wait_until(lambda: connector.in_flight == 1)

    later = manager.add_episodes(many_episodes(4)[1:])
    assert manager.start() is True
    wait_until(lambda: connector.in_flight == 3)

    connector.gate.set()
    manager.wait(3)
    assert all(job.status is JobStatus.DONE for job in later)


def test_lowering_concurrency_retires_workers(settings: Settings) -> None:
    settings.concurrency = 3
    connector = CountingConnector(settings)
    manager = DownloadManager(connector, settings)
    jobs = manager.add_episodes(many_episodes(6))
    manager.start()
    wait_until(lambda: connector.in_flight == 3)

    settings.concurrency = 1
    connector.gate.set()
    manager.wait(3)
    assert all(job.status is JobStatus.DONE for job in jobs)
    assert len(manager._workers) == 0


def test_cancel_also_cancels_jobs_waiting_for_a_slot(settings: Settings) -> None:
    settings.concurrency = 1
    manager = DownloadManager(BlockingConnector(settings), settings)
    jobs = manager.add_episodes(many_episodes(3))

    manager.start()
    manager.cancel()
    manager.wait(3)

    assert all(job.status is JobStatus.CANCELLED for job in jobs)
    assert not manager.is_running
    manager.add_episodes(many_episodes(1))
    assert manager.start() is True  # a fresh run after cancelling
    manager.cancel()
    manager.wait(3)
