"""`export()` returns, names the instance that kills its worker, and writes
every other one (#887, #668).

Export always runs on `run_parallel(maxtasksperchild=25)`, which was a
`multiprocessing.Pool` that answered a dead worker by starting another and
waiting for the dead one's task for good: the out-of-memory killer on one
decoder held `export()` forever, before the pool's exit, where #860's bound
never ran. Since #885 each worker is a one-worker executor whose task's
future fails when it dies. Until #668 a death failed the stream with
`BrokenProcessPool`, reported as one `ERROR` row keyed `UNKNOWN`, and the
instances queued behind it were in neither `written_uids` nor `failures`
(measured at 9646b338: 4 of 8 written, 3 in neither). The export now runs
isolated (`run_parallel(isolate=True)`): the instance whose export ends a
fresh worker alone has one `ERROR` row keyed on its UID, and every other
instance is written.

The worker is killed by the initializer every worker runs,
`parallel.resolve_worker_initializer`, patched in the parent after ingest so
that only the export's pool gets it. The initializer replaces
`io_handlers._export_instance_worker` in the child; the task pickles that
function by reference, so the child resolves the replacement.
"""
import functools
import os
import signal
import sqlite3

import pytest

from isocenter import parallel
from isocenter.io_handlers import ExportError
from isocenter.session import DicomSession

from support.ct_small_files import write_ct
from support.project_secret import FIXED_A, load_fixed_secret
from test_parallel_contract import _gone, _no_child_left, _run_bounded


def _kill_the_worker_writing(uid):
    """Pool initializer: the worker that is handed instance `uid` SIGKILLs
    itself before it writes, as the out-of-memory killer would. Module
    scope: it pickles into the worker."""
    # pylint: disable=import-outside-toplevel
    from isocenter import io_handlers
    real = io_handlers._export_instance_worker

    def killed_on_uid(ctx):
        if getattr(ctx.instance, "sop_instance_uid", None) == uid:
            os.kill(os.getpid(), signal.SIGKILL)
        return real(ctx)

    io_handlers._export_instance_worker = killed_on_uid


def _kill_the_worker_after_writing(uid):
    """Pool initializer: the worker handed `uid` writes its file, renames it
    into place, and is then SIGKILLed before it returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import io_handlers
    real = io_handlers._export_instance_worker

    def killed_after(ctx):
        outcome = real(ctx)
        if getattr(ctx.instance, "sop_instance_uid", None) == uid:
            os.kill(os.getpid(), signal.SIGKILL)
        return outcome

    io_handlers._export_instance_worker = killed_after


def _cannot_start():
    raise RuntimeError("this worker cannot start")


def _error_rows(db):
    with sqlite3.connect(db) as conn:
        return [details for (details,) in conn.execute(
            "SELECT details FROM audit_log WHERE action_type = 'ERROR'")]


def _session_of_three(tmp_path):
    for index in range(3):
        write_ct(tmp_path / "in" / f"{index}.dcm", f"P887{index}",
                 f"887{index}")
    session = DicomSession(str(tmp_path / "s.db"))
    load_fixed_secret(session, tmp_path, FIXED_A)
    assert not session.ingest(str(tmp_path / "in")).failures
    session.save(sync=True)
    session.store_backend.flush_audit_queue()
    uids = sorted(instance.sop_instance_uid
                  for patient in session.store.patients
                  for study in patient.studies
                  for series in study.series
                  for instance in series.instances)
    assert len(uids) == 3, uids
    return session, uids


def _export_under(monkeypatch, session, out, initializer, started):
    with monkeypatch.context() as killing:
        killing.setattr(parallel, "resolve_worker_initializer",
                        lambda disable_gc=False: initializer)
        try:
            return _run_bounded(lambda: session.export(
                str(out), use_compression=False), 180)
        finally:
            for process in list(started):
                try:
                    process.kill()
                except (OSError, ValueError):
                    pass


@pytest.fixture
def started(monkeypatch):
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.2, raising=False)
    monkeypatch.setattr(parallel, "_BROKEN_POOL_GRACE_S", 2.0)
    processes = []
    # Every worker the recycling pool spawns, through its hook (#885).
    monkeypatch.setattr(parallel._SlotPool, "_started",
                        lambda self, process: processes.append(process))
    return processes


def test_an_export_whose_worker_is_killed_names_it_and_writes_the_rest(
        tmp_path, monkeypatch, started):
    """T12: three files, two workers, and every worker handed one chosen
    instance is SIGKILLed. `export()` returns with 2 written; exactly one
    `ERROR` row, keyed on the chosen instance, names its exit code; no row
    names `BrokenProcessPool`; the chosen instance is in
    `summary.failures`, in its plan position, and has no file; no worker of
    the export's pool is left.

    Killing mutation: the export not isolated (`UNKNOWN` row, instances
    lost); a death read from the worker's exit code alone, not its task's
    future.
    """
    db = str(tmp_path / "s.db")
    out = tmp_path / "out"
    session, uids = _session_of_three(tmp_path)
    try:
        chosen = uids[1]
        errors_before = _error_rows(db)
        outcome = _export_under(
            monkeypatch, session, out,
            functools.partial(_kill_the_worker_writing, chosen), started)
        assert not outcome["hung"], (
            "export() did not return: its recycling pool waited for good on "
            "the task a killed worker held (#887)")
        assert "error" not in outcome, outcome
        summary = outcome["value"]
        session.store_backend.flush_audit_queue()
        added = _error_rows(db)[len(errors_before):]
    finally:
        session.close()

    assert summary.written == 2, summary
    assert sorted(summary.written_uids) == sorted(u for u in uids
                                                  if u != chosen)
    assert [uid for uid, _ in summary.failures] == [chosen], summary.failures
    assert len(added) == 1, added
    assert added[0].startswith(f"Export failed for instance {chosen}: its "
                               f"export ended the worker process it ran on "
                               f"(exit code -9)"), added[0]
    assert not [row for row in added if "BrokenProcessPool" in row]
    written = [p.name for p in out.rglob("*") if p.is_file()]
    assert not [name for name in written if chosen in name], written
    assert _gone(started), "a worker of the export's pool is still running"
    assert _no_child_left()


def test_a_worker_killed_after_its_rename_is_read_back_and_counted(
        tmp_path, monkeypatch, started):
    """T13, owner ruling Q7: the worker writes the chosen instance's file,
    renames it into place, and is SIGKILLed before it returns, each time.
    The file is read back by its SOP Instance UID and the instance counts
    as written, with one `WARNING` row naming it and no `ERROR` row.

    Killing mutation: no read-back for a death (an `ERROR` row, 2 written).
    """
    db = str(tmp_path / "s.db")
    out = tmp_path / "out"
    session, uids = _session_of_three(tmp_path)
    try:
        chosen = uids[0]
        errors_before = _error_rows(db)
        outcome = _export_under(
            monkeypatch, session, out,
            functools.partial(_kill_the_worker_after_writing, chosen), started)
        assert not outcome["hung"] and "error" not in outcome, outcome
        summary = outcome["value"]
        session.store_backend.flush_audit_queue()
        added = _error_rows(db)[len(errors_before):]
        with sqlite3.connect(db) as conn:
            warned = [d for (u, d) in conn.execute(
                "SELECT entity_uid, details FROM audit_log WHERE "
                "action_type = 'WARNING'") if u == chosen]
    finally:
        session.close()
    assert summary.written == 3, summary
    assert added == [], added
    assert len(warned) == 1 and "ended the worker process" in warned[0], warned
    assert "counted as written" in warned[0], warned
    assert _gone(started)


def test_an_export_whose_workers_cannot_start_names_every_instance(
        tmp_path, monkeypatch, started):
    """T21: a raising initializer, so no worker can run anything. Each
    instance has its own "not run" `ERROR` row, and `ExportError` says none
    was written and 3 failed; nothing hangs.

    Killing mutation: no terminal stop (the export respawns for good), or
    one `UNKNOWN` row for all three.
    """
    db = str(tmp_path / "s.db")
    out = tmp_path / "out"
    session, uids = _session_of_three(tmp_path)
    try:
        errors_before = _error_rows(db)
        outcome = _export_under(monkeypatch, session, out, _cannot_start,
                                started)
        assert not outcome["hung"], outcome
        error = outcome.get("error")
        assert isinstance(error, ExportError), outcome
        assert "3 failed and none is reported as written" in str(error), \
            str(error)
        session.store_backend.flush_audit_queue()
        added = _error_rows(db)[len(errors_before):]
    finally:
        session.close()
    not_run = [row for row in added if "no worker process could start" in row]
    assert len(not_run) == 3, added
    assert sorted(u for u in uids if any(u in row for row in not_run)) == uids
    assert _gone(started)
