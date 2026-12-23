import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QEventLoop, QProcess
from PySide6.QtWidgets import QApplication

from yoink import job as job_module
from yoink.job import DownloadJob, JobState

# Each child prints a line once it is ready, so tests do not race its startup.
SLEEP = "import time; print('ready', flush=True); time.sleep(30)"
IGNORE_TERM = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); time.sleep(30)"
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


def _job(script: str) -> tuple[DownloadJob, list[JobState], list[None]]:
    job = DownloadJob(Path(sys.executable), ["-c", script], "https://example.com/v")
    states: list[JobState] = []
    finished: list[None] = []
    job.state_changed.connect(states.append)
    job.finished.connect(lambda: finished.append(None))
    return job, states, finished


def _started(script: str) -> tuple[DownloadJob, list[JobState], list[None]]:
    job, states, finished = _job(script)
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


@needs_sigterm
def test_wait_for_exit_kills_after_deadline():
    job, states, finished = _started(IGNORE_TERM)
    job.cancel()
    job.wait_for_exit(200)
    assert job._proc.state() == QProcess.ProcessState.NotRunning
    assert job.state is JobState.CANCELLED_FORCED


@pytest.fixture
def window(monkeypatch, tmp_path):
    from yoink import binary
    from yoink.ui import main_window

    monkeypatch.setenv("YOINK_SETTINGS_DIR", str(tmp_path))
    monkeypatch.setattr(binary, "find_binary", lambda *_: None)
    return main_window.MainWindow()


def _add(window, job: DownloadJob) -> None:
    # The table half of MainWindow.start_download.
    window._add_row(job)
    job.state_changed.connect(lambda s, j=job: window._on_state(j, s))
    job.finished.connect(lambda j=job: window._on_finished(j))


@needs_sigterm
def test_removing_a_running_row_detaches_the_job(short_grace, window, monkeypatch):
    job, states, finished = _started(IGNORE_TERM)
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
    from yoink.ui import main_window

    grace = 300
    monkeypatch.setattr(job_module, "CANCEL_GRACE_MS", grace)
    monkeypatch.setattr(main_window, "CANCEL_GRACE_MS", grace)
    jobs = [_started(IGNORE_TERM)[0] for _ in range(3)]
    for j in jobs:
        _add(window, j)
    t0 = time.monotonic()
    window.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 2 * grace / 1000  # one shared deadline, not one per job
    assert all(j._proc.state() == QProcess.ProcessState.NotRunning for j in jobs)
    assert all(j.state is JobState.CANCELLED_FORCED for j in jobs)
