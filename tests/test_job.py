import logging
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QEventLoop, QObject, QProcess
from PySide6.QtWidgets import QApplication

from yoink import job as job_module
from yoink.job import DownloadJob, JobState

# Each child prints a line once it is ready, so tests do not race its startup.
SLEEP = "import time; print('ready', flush=True); time.sleep(30)"
IGNORE_TERM = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); time.sleep(30)"
)
_IGNORE = "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
# Ignores SIGTERM and keeps reporting download progress until killed.
IGNORE_TERM_PROGRESS = _IGNORE + (
    "print('ready', flush=True)\n"
    "while True:\n"
    "    print('YOINK\\tDL\\tdownloading\\t1\\t10\\tNA\\t1.0\\t5', flush=True)\n"
    "    time.sleep(0.02)"
)
# Ignores SIGTERM and leaves an unterminated PP record for _on_finished to flush.
IGNORE_TERM_PARTIAL_PP = _IGNORE + (
    "print('ready', flush=True); "
    "sys.stdout.write('YOINK\\tPP\\tstarted\\tMerger'); sys.stdout.flush(); time.sleep(30)"
)
needs_sigterm = pytest.mark.skipif(sys.platform == "win32", reason="terminate() is a no-op")


@pytest.fixture(scope="module", autouse=True)
def qapp():
    # A QApplication, not a QCoreApplication, so the window test can run too.
    return QApplication.instance() or QApplication([])


def _spin(until, ms: int = 5000) -> None:
    deadline = QDeadlineTimer(ms)
    while not until() and not deadline.hasExpired():
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)


def _job(
    script: str, parent: QObject | None = None
) -> tuple[DownloadJob, list[JobState], list[None]]:
    job = DownloadJob(Path(sys.executable), ["-c", script], "https://example.com/v", parent)
    states: list[JobState] = []
    finished: list[None] = []
    job.state_changed.connect(states.append)
    job.finished.connect(lambda: finished.append(None))
    return job, states, finished


def _started(
    script: str, parent: QObject | None = None
) -> tuple[DownloadJob, list[JobState], list[None]]:
    job, states, finished = _job(script, parent)
    job.start()
    assert job._proc.waitForReadyRead(10000)
    return job, states, finished


@pytest.fixture(autouse=True)
def workdir(monkeypatch, tmp_path):
    # The job runs in the Downloads folder, which a CI container may not have.
    monkeypatch.setattr(job_module, "default_download_dir", lambda: str(tmp_path))


@pytest.fixture
def short_grace(monkeypatch):
    monkeypatch.setattr(job_module, "CANCEL_GRACE_MS", 200)


@needs_sigterm
def test_cancel_returns_at_once_and_ends_cancelled(short_grace):
    job, states, finished = _started(SLEEP)
    t0 = time.monotonic()
    job.cancel()
    assert time.monotonic() - t0 < 0.5
    assert job.state is JobState.CANCELLING
    _spin(lambda: finished)
    assert job.state is JobState.CANCELLED
    # The grace timer firing afterwards must not relabel a clean exit.
    _spin(lambda: False, 400)
    assert job.state is JobState.CANCELLED
    assert len(finished) == 1


@needs_sigterm
def test_cancel_kills_process_that_ignores_sigterm(short_grace):
    job, states, finished = _started(IGNORE_TERM)
    job.cancel()
    _spin(lambda: finished, 2000)
    assert job.state is JobState.CANCELLED_FORCED
    assert job._proc.state() == QProcess.ProcessState.NotRunning
    assert states[-2:] == [JobState.CANCELLING, JobState.CANCELLED_FORCED]
    assert len(finished) == 1


@needs_sigterm
@pytest.mark.parametrize(
    "script", [IGNORE_TERM_PROGRESS, IGNORE_TERM_PARTIAL_PP], ids=["progress", "partial-pp"]
)
def test_late_output_does_not_undo_cancel(short_grace, script):
    job, states, finished = _started(script)
    job.cancel()
    _spin(lambda: finished, 2000)
    assert job.state is JobState.CANCELLED_FORCED
    assert states[states.index(JobState.CANCELLING) :] == [
        JobState.CANCELLING,
        JobState.CANCELLED_FORCED,
    ]


@needs_sigterm
def test_second_cancel_is_a_no_op(short_grace):
    job, states, finished = _started(SLEEP)
    job.cancel()
    job.cancel()
    _spin(lambda: finished)
    assert states.count(JobState.CANCELLING) == 1
    assert len(finished) == 1


def test_cancel_before_start_is_synchronous():
    job, states, finished = _job(SLEEP)
    job.cancel()
    assert job.state is JobState.CANCELLED
    assert len(finished) == 1
    job.cancel()  # terminal: no-op
    assert states == [JobState.CANCELLED]
    assert len(finished) == 1


class FakeJob:
    """Ignores terminate() and exits only after kill() plus `reap_s` seconds."""

    def __init__(self, reap_s: float):
        self.url = "https://example.com/fake"
        self.reap_s = reap_s
        self.killed_at: float | None = None
        self.events: list[str] = []

    @property
    def running(self) -> bool:
        return self.killed_at is None or time.monotonic() < self.killed_at + self.reap_s

    def cancel(self) -> None:
        self.events.append("cancel")

    def _kill(self) -> None:
        self.events.append("kill")
        self.killed_at = time.monotonic()

    def _wait(self, deadline: QDeadlineTimer) -> None:
        self.events.append("wait")
        while self.running and not deadline.hasExpired():
            time.sleep(0.005)


def test_shutdown_budget_is_shared(monkeypatch, caplog):
    monkeypatch.setattr(job_module, "CANCEL_GRACE_MS", 100)
    monkeypatch.setattr(job_module, "REAP_MS", 200)
    slow = [FakeJob(0.15) for _ in range(3)]  # reaped within the budget
    stuck = [FakeJob(60) for _ in range(3)]  # never reaped in time
    t0 = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="yoink.job"):
        job_module.shutdown(slow + stuck)  # type: ignore[arg-type]
    # One grace period plus one reap budget, not one per job.
    assert time.monotonic() - t0 < 0.5
    # Every survivor is killed before any reap wait starts.
    kill_times = [j.killed_at for j in slow + stuck]
    assert all(t is not None for t in kill_times)
    assert max(kill_times) - min(kill_times) < 0.05  # type: ignore[type-var, operator]
    assert all(not j.running for j in slow)
    assert len(caplog.records) == len(stuck)


@pytest.fixture
def window(monkeypatch, tmp_path):
    from yoink import binary
    from yoink.ui import main_window

    monkeypatch.setenv("YOINK_SETTINGS_DIR", str(tmp_path))
    monkeypatch.setattr(binary, "find_binary", lambda *_: None)
    window = main_window.MainWindow()
    yield window
    window.deleteLater()


def _add(window, job: DownloadJob) -> None:
    # The table half of MainWindow.start_download.
    window._add_row(job)
    job.state_changed.connect(lambda s, j=job: window._on_state(j, s))
    job.finished.connect(lambda j=job: window._on_finished(j))


@needs_sigterm
def test_removing_a_running_row_detaches_the_job(short_grace, window, monkeypatch):
    job, states, finished = _started(IGNORE_TERM, window)
    _add(window, job)
    errors: list[BaseException] = []
    monkeypatch.setattr(sys, "excepthook", lambda *exc: errors.append(exc[1]))

    job.cancel()
    window._remove(job)
    _spin(lambda: job.state.terminal, 2000)
    _spin(lambda: False, 100)  # let any late slot run
    assert job.state is JobState.CANCELLED_FORCED
    assert window.table.rowCount() == 0
    assert errors == []


@needs_sigterm
def test_close_waits_once_for_all_jobs(window, monkeypatch):
    grace = 300
    monkeypatch.setattr(job_module, "CANCEL_GRACE_MS", grace)
    jobs = [_started(IGNORE_TERM, window)[0] for _ in range(3)]
    for j in jobs:
        _add(window, j)
    t0 = time.monotonic()
    window.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 2 * grace / 1000  # one shared deadline, not one per job
    assert all(j._proc.state() == QProcess.ProcessState.NotRunning for j in jobs)
    assert all(j.state is JobState.CANCELLED_FORCED for j in jobs)


@needs_sigterm
def test_close_right_after_removing_a_running_row(window, monkeypatch):
    monkeypatch.setattr(job_module, "CANCEL_GRACE_MS", 300)
    job, states, finished = _started(IGNORE_TERM, window)
    _add(window, job)
    job.cancel()
    window._remove(job)
    window.close()  # the grace timer never got a chance to fire
    assert job._proc.state() == QProcess.ProcessState.NotRunning
    assert job.state is JobState.CANCELLED_FORCED
