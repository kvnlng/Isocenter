"""`audit()` and `scan_pixel_content()` stop at the time bound (#673, stage
2; owner rulings Q3 and Q5 on X4, 2026-11-25).

Measured at 9646b338 with `ISOCENTER_TASK_TIMEOUT=5`: a patient whose PHI
scan never finished held `audit()` for good, and an image whose OCR read
never finished held `scan_pixel_content()` for good. Both run on
`run_parallel`'s own process pool, where one task's own time cannot be read;
the bound is how long the call has waited on one result. Past it every
worker is sent SIGKILL and the call raises a plain `RuntimeError` naming
the bound, with nothing recorded: `audit()` stamps CLEARED on every entity
without a finding, so a patient skipped would grade PASS (Q3).

A worker death in `audit()` is unchanged: `BrokenProcessPool`, nothing
recorded (#668's ruling names `export()` and `redact()` only).

The run is forced into processes, so 3.14t measures what it claims to.
"""
import functools
import multiprocessing
import os
import signal
import time
from concurrent.futures.process import BrokenProcessPool

import pytest

from isocenter import parallel
from isocenter.session import DicomSession

from support.ct_small_files import write_ct
from support.project_secret import FIXED_A, load_fixed_secret
# pylint: disable=wrong-import-order
from test_parallel_contract import _run_bounded

BOUND = 6
# The bound of the two recycling-pool tests. That pool times a task from
# when its worker is handed it, so a worker's first task includes the
# worker's start (numpy and pydicom imported). The wedged task must start
# before the bound runs out for its one start to be counted: with 6 s a
# slow spawn could leave none, and "at most one start" then also passed
# with none, where a run alone would be missed (review round 2 of X4).
RECYCLING_BOUND = 12


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("ISOCENTER_MAX_WORKERS", "ISOCENTER_CHUNKSIZE",
                 "ISOCENTER_MAX_TASKS_PER_CHILD", "ISOCENTER_DISABLE_GC",
                 "ISOCENTER_FORCE_THREADS", "ISOCENTER_WORKER_FAULTHANDLER",
                 "ISOCENTER_TASK_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.setenv("ISOCENTER_FORCE_PROCESSES", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setattr(parallel, "_BROKEN_POOL_GRACE_S", 2.0)


def _bad_scan(patient_id, how):
    """Pool initializer: `audit()`'s scan of `patient_id` never returns
    (`how == "wedge"`) or SIGKILLs its worker (`"die"`)."""
    # pylint: disable=import-outside-toplevel
    from isocenter import session as module
    real = module.scan_worker

    def scan(args):
        if args[0].patient_id == patient_id:
            if how == "wedge":
                while True:
                    time.sleep(3600)
            os.kill(os.getpid(), signal.SIGKILL)
        return real(args)
    module.scan_worker = scan


def _wedged_verify():
    """Pool initializer: `scan_pixel_content()`'s read never returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import session as module

    def verify(_args):
        while True:
            time.sleep(3600)
    module._verify_worker = verify  # pylint: disable=protected-access


def _wedged_scan_logging(patient_id, log):
    """Pool initializer: `audit()`'s scan of `patient_id` appends a line to
    `log` each time it starts, then never returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import session as module
    real = module.scan_worker

    def scan(args):
        if args[0].patient_id == patient_id:
            with open(log, "a", encoding="utf-8") as handle:
                handle.write("start\n")
            while True:
                time.sleep(3600)
        return real(args)
    module.scan_worker = scan


def _wedged_verify_logging(log):
    """Pool initializer: `scan_pixel_content()`'s read appends a line to
    `log` each time it starts, then never returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import session as module

    def verify(_args):
        with open(log, "a", encoding="utf-8") as handle:
            handle.write("start\n")
        while True:
            time.sleep(3600)
    module._verify_worker = verify  # pylint: disable=protected-access


def _starts(log):
    """The lines `log` holds, one per start of the wedged task."""
    try:
        with open(log, encoding="utf-8") as handle:
            return handle.read().split()
    except FileNotFoundError:
        return []


def _session_of(tmp_path, db, patients=4):
    for i in range(patients):
        write_ct(str(tmp_path / "in" / f"{i}.dcm"), f"P{i}", f"44{i}")
    session = DicomSession(db)
    load_fixed_secret(session, tmp_path, FIXED_A)
    session.ingest(str(tmp_path / "in"))
    return session


def _children():
    return {child.pid for child in multiprocessing.active_children()}


def _no_new_child_left(before, seconds=30):
    """No child of this process that was not there before the call. The
    session's shared ingest pool keeps its warm workers until `close()`, so
    "no child at all" would read them as the call's (they are not)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _children() <= before:
            return True
        time.sleep(0.05)
    return _children() <= before


def _statuses(session):
    return sorted({p.phi_status.name for p in session.store.patients})


@pytest.mark.parametrize("store", ["file", "memory"])
def test_an_audit_whose_scan_never_finishes_raises_and_records_nothing(
        tmp_path, monkeypatch, store):
    """T17: one patient's scan never returns. `audit()` raises a
    `RuntimeError` naming the bound and the variable within the bound plus
    the grace, every patient stays UNSCANNED, and no worker is left. On a
    `:memory:` store too: a GIL build runs `audit()` there in processes
    (m12).

    Killing mutation: no `task_timeout` on `audit()`'s dispatch (it waits
    for good), or the stop caught and the rest recorded.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    db = str(tmp_path / "s.db") if store == "file" else ":memory:"
    session = _session_of(tmp_path, db)
    try:
        before = _children()
        monkeypatch.setattr(parallel, "resolve_worker_initializer",
                            lambda disable_gc=False: functools.partial(
                                _bad_scan, "P2", "wedge"))
        started = time.monotonic()
        outcome = _run_bounded(session.audit, 120)
        elapsed = time.monotonic() - started
        assert not outcome["hung"], "audit() waited for good"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        text = str(error)
        assert text.startswith("audit() did not finish"), text
        assert f"{BOUND} s bound (ISOCENTER_TASK_TIMEOUT)" in text, text
        assert "Nothing was recorded" in text, text
        assert elapsed < BOUND + 2 + 20, elapsed
        assert _statuses(session) == ["UNSCANNED"]
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_a_worker_that_dies_in_audit_still_raises_and_records_nothing(
        tmp_path, monkeypatch):
    """T18, the control: a death in `audit()` is not isolated. It raises
    `BrokenProcessPool` and records nothing, as before.

    Killing mutation: `audit()` given `isolate=True` (it would record the
    other patients CLEARED and name nothing).
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    session = _session_of(tmp_path, str(tmp_path / "s.db"))
    try:
        before = _children()
        monkeypatch.setattr(parallel, "resolve_worker_initializer",
                            lambda disable_gc=False: functools.partial(
                                _bad_scan, "P2", "die"))
        outcome = _run_bounded(session.audit, 120)
        assert not outcome["hung"]
        assert isinstance(outcome.get("error"), BrokenProcessPool), outcome
        assert type(outcome["error"]) is not RuntimeError
        assert _statuses(session) == ["UNSCANNED"]
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_a_pixel_scan_whose_read_never_finishes_raises(tmp_path,
                                                       monkeypatch):
    """Owner ruling Q5: `scan_pixel_content()` gets the bound. An OCR read
    that never returns makes it raise a `RuntimeError` naming the call and
    the bound, with nothing returned, and no worker is left.

    Measured at 9646b338 (m14): still running at 60 s with a bound of 5 s.
    Killing mutation: no `task_timeout` on its dispatch.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    session = _session_of(tmp_path, str(tmp_path / "s.db"), patients=2)
    try:
        session.configuration.rules = [
            {"serial_number": "*", "redaction_zones": [[0, 8, 0, 8]]}]
        before = _children()
        monkeypatch.setattr(parallel, "resolve_worker_initializer",
                            lambda disable_gc=False: _wedged_verify)
        outcome = _run_bounded(session.scan_pixel_content, 120)
        assert not outcome["hung"], "scan_pixel_content() waited for good"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        assert str(error).startswith("scan_pixel_content() did not finish")
        assert f"{BOUND} s bound (ISOCENTER_TASK_TIMEOUT)" in str(error)
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_an_audit_on_the_recycling_pool_raises_at_the_first_stop(
        tmp_path, monkeypatch):
    """Q3 under `ISOCENTER_MAX_TASKS_PER_CHILD`, which puts `audit()` on the
    recycling pool: the first wait past the bound is the answer. `audit()`
    raises the same `RuntimeError`, records nothing, and the wedged
    patient's scan started once: no run alone (review round 1 of X4, which
    measured `_TaskDidNotFinish` after a second run alone on 3.12 and
    3.14t).

    Killing mutation: `retry_alone=False` left off `audit()`'s dispatch
    (two starts and `_TaskDidNotFinish`), or `_TaskDidNotFinish` caught
    and turned into the `RuntimeError` (two starts).
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(RECYCLING_BOUND))
    monkeypatch.setenv("ISOCENTER_MAX_TASKS_PER_CHILD", "5")
    log = str(tmp_path / "starts.log")
    session = _session_of(tmp_path, str(tmp_path / "s.db"))
    try:
        before = _children()
        monkeypatch.setattr(parallel, "resolve_worker_initializer",
                            lambda disable_gc=False: functools.partial(
                                _wedged_scan_logging, "P2", log))
        outcome = _run_bounded(session.audit, 120)
        assert not outcome["hung"], "audit() waited for good"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        text = str(error)
        assert text.startswith("audit() did not finish"), text
        assert f"{RECYCLING_BOUND} s bound (ISOCENTER_TASK_TIMEOUT)" in text, text
        assert "Nothing was recorded" in text, text
        assert _starts(log) == ["start"], _starts(log)
        assert _statuses(session) == ["UNSCANNED"]
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_a_pixel_scan_on_the_recycling_pool_raises_at_the_first_stop(
        tmp_path, monkeypatch):
    """Q5 under `ISOCENTER_MAX_TASKS_PER_CHILD`: as `audit()`, the first
    wait past the bound raises the `RuntimeError` naming the call, and the
    read started once: no run alone.

    Killing mutation: `retry_alone=False` left off its dispatch.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(RECYCLING_BOUND))
    monkeypatch.setenv("ISOCENTER_MAX_TASKS_PER_CHILD", "5")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "1")
    log = str(tmp_path / "starts.log")
    session = _session_of(tmp_path, str(tmp_path / "s.db"), patients=2)
    try:
        session.configuration.rules = [
            {"serial_number": "*", "redaction_zones": [[0, 8, 0, 8]]}]
        before = _children()
        monkeypatch.setattr(parallel, "resolve_worker_initializer",
                            lambda disable_gc=False: functools.partial(
                                _wedged_verify_logging, log))
        outcome = _run_bounded(session.scan_pixel_content, 120)
        assert not outcome["hung"], "scan_pixel_content() waited for good"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        assert str(error).startswith("scan_pixel_content() did not finish")
        assert f"{RECYCLING_BOUND} s bound (ISOCENTER_TASK_TIMEOUT)" in str(error)
        assert _starts(log) == ["start"], _starts(log)
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()
