"""`DicomExporter.write_tree()` and `discover_redaction_zones()` stop at the
time bound (#1210; owner rulings Q1-Q8 on X1210, 2026-12-09).

Measured at 6f4365c9 with `ISOCENTER_TASK_TIMEOUT=6`: an instance whose
export never finished held `write_tree()` for good, on its own pool and on
a caller's `ProcessPoolExecutor`; `discover_redaction_zones()` ran on
threads, which no bound can stop, and on processes under
`ISOCENTER_MAX_TASKS_PER_CHILD` it waited for good too. `#673` bounded
`export()`, `redact()`, `audit()` and `scan_pixel_content()` and left
these two out.

Now `write_tree()` runs as `export_batch()` does (Q1, mode D): its own pool
is the recycling pool with each task isolated, an instance not written
within the bound twice is one failure named in this library's words, and
the call raises its `RuntimeError` naming the count. Each failure is an
`ERROR` row when a store is handed in (Q2). `discover_redaction_zones()`
runs on processes on a file store and raises a plain `RuntimeError` at the
first wait past the bound (Q4). On a free-threaded build, under
`ISOCENTER_FORCE_THREADS`, and for discovery on a `:memory:` store (Q8),
both still run on threads, unbounded (Q3, Q5).

The runs are forced into processes, so 3.14t measures what it claims to.
"""
import functools
import multiprocessing
import os
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor

import pydicom
import pytest

from isocenter import parallel, pixel_analysis
from isocenter import io_handlers
from isocenter import session as session_module
from isocenter.io_handlers import DicomExporter
from isocenter.session import DicomSession

from support.ct_small_files import write_ct
from support.project_secret import FIXED_A, load_fixed_secret
# pylint: disable=wrong-import-order
from test_parallel_contract import _run_bounded

BOUND = 6
# As in `test_a_scan_past_the_bound_stops_the_call.py`: the recycling pool
# times a task from when its worker is handed it, so a worker's first task
# includes the worker's start.
RECYCLING_BOUND = 12
MARK = "X1210-MARK"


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


def _uid(suffix):
    """The SOP Instance UID `write_ct` gives the file of `suffix`."""
    return f"1.2.826.0.1.3680043.10.9999.{suffix}.1.1"


def _wedged_export(uid):
    """Pool initializer: the export of `uid` never returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import io_handlers as module
    real = module._export_instance_worker  # pylint: disable=protected-access

    def export(ctx):
        if ctx.instance.sop_instance_uid == uid:
            while True:
                time.sleep(3600)
        return real(ctx)
    module._export_instance_worker = export  # pylint: disable=protected-access


def _wedged_discover():
    """Pool initializer: every OCR read of discovery never returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import session as module

    def discover(_args):
        while True:
            time.sleep(3600)
    module._discover_worker = discover  # pylint: disable=protected-access


def _wedged_discover_logging(log):
    """Pool initializer: discovery's read appends a line to `log` each
    time it starts, then never returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import session as module

    def discover(_args):
        with open(log, "a", encoding="utf-8") as handle:
            handle.write("start\n")
        while True:
            time.sleep(3600)
    module._discover_worker = discover  # pylint: disable=protected-access


def _starts(log):
    """The lines `log` holds, one per start of the wedged task."""
    try:
        with open(log, encoding="utf-8") as handle:
            return handle.read().split()
    except FileNotFoundError:
        return []


def _one_patient_session(tmp_path, db, instances):
    """One patient, `instances` CT files, each its own study; suffixes
    `550`, `551`, ... in plan order."""
    for i in range(instances):
        write_ct(str(tmp_path / "in" / f"{i}.dcm"), "P0", f"55{i}" if i < 10
                 else f"5{i}")
    session = DicomSession(db)
    load_fixed_secret(session, tmp_path, FIXED_A)
    session.ingest(str(tmp_path / "in"))
    return session


def _suffixes(instances):
    return [f"55{i}" if i < 10 else f"5{i}" for i in range(instances)]


def _children():
    return {child.pid for child in multiprocessing.active_children()}


def _no_new_child_left(before, seconds=30):
    """No child of this process that was not there before the call."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _children() <= before:
            return True
        time.sleep(0.05)
    return _children() <= before


def _written(out):
    return sorted(p.name[:-len(".dcm")] for p in out.rglob("*.dcm"))


def _audit_errors(db_path):
    """Straight out of sqlite after close (#218)."""
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT entity_uid, details FROM audit_log "
            "WHERE action_type='ERROR'").fetchall()


def _write_tree(session, out, **kwargs):
    return functools.partial(
        DicomExporter.write_tree, session.store.patients[0], str(out),
        show_progress=False, **kwargs)


def _wedge(monkeypatch, initializer):
    monkeypatch.setattr(parallel, "resolve_worker_initializer",
                        lambda disable_gc=False: initializer)


# --- write_tree ----------------------------------------------------------


def test_a_write_tree_whose_export_never_finishes_raises(tmp_path,
                                                         monkeypatch):
    """#1: one instance whose export never returns. `write_tree()` raises
    its `RuntimeError` naming the bound and the variable, within two
    bounds (the run alone) plus the grace, and no worker is left.

    Measured at 6f4365c9: still waiting at 120 s.
    Killing mutation: no `task_timeout` on `write_tree()`'s dispatch.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    session = _one_patient_session(tmp_path, str(tmp_path / "s.db"), 1)
    out = tmp_path / "out"
    try:
        before = _children()
        _wedge(monkeypatch, functools.partial(_wedged_export, _uid("550")))
        started = time.monotonic()
        outcome = _run_bounded(_write_tree(session, out), 120)
        elapsed = time.monotonic() - started
        assert not outcome["hung"], "write_tree() waited for good"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        text = str(error)
        assert text.startswith("Export incomplete. 1 failed."), text
        assert "ISOCENTER_TASK_TIMEOUT" in text, text
        assert "its export did not finish" in text, text
        assert elapsed < 2 * BOUND + 2 + 20, elapsed
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_a_write_tree_past_the_bound_writes_every_other_instance(
        tmp_path, monkeypatch):
    """#2: twelve instances, the third never finishes. The call raises
    naming one failure, and every other planned file is written.

    Killing mutation: `isolate=False` on the dispatch. Measured: the
    pool then stops whole at the first wait past the bound, and the
    count reads more than one failure. The file assertion alone does not
    kill it on every run (the other worker may have written the rest
    before the stop); the count does.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    session = _one_patient_session(tmp_path, str(tmp_path / "s.db"), 12)
    out = tmp_path / "out"
    wedged = _uid("552")
    try:
        before = _children()
        _wedge(monkeypatch, functools.partial(_wedged_export, wedged))
        outcome = _run_bounded(_write_tree(session, out), 120)
        assert not outcome["hung"], "write_tree() waited for good"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        assert str(error).startswith("Export incomplete. 1 failed."), (
            str(error))
        expected = sorted(_uid(s) for s in _suffixes(12) if _uid(s) != wedged)
        assert _written(out) == expected, _written(out)
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_a_write_tree_stop_is_said_in_this_librarys_words(tmp_path,
                                                          monkeypatch):
    """#3: the raise names what happened to the instance, never the pool's
    marker class (Q6: no read-back, the outcome is built from the marker).

    Killing mutation: the `_TaskNotDone` mapping removed, so the marker
    itself is the failure and its `str()` or class reaches the message.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    session = _one_patient_session(tmp_path, str(tmp_path / "s.db"), 1)
    out = tmp_path / "out"
    try:
        _wedge(monkeypatch, functools.partial(_wedged_export, _uid("550")))
        outcome = _run_bounded(_write_tree(session, out), 120)
        assert not outcome["hung"], "write_tree() waited for good"
        text = str(outcome.get("error"))
        assert "_TaskDidNotFinish" not in text, text
        assert "_TaskEndedItsWorker" not in text, text
        assert "_TaskNotDone" not in text, text
        assert "its export did not finish" in text, text
    finally:
        monkeypatch.undo()
        session.close()


def test_a_write_tree_stop_is_an_error_row_for_that_instance(tmp_path,
                                                             monkeypatch):
    """#4 (Q2): with a store handed in, the instance not written within
    the bound is one `ERROR` row keyed on its UID, and the others none.

    Killing mutation: `_report_export_failures` not called by
    `write_tree()` (no row at all).
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    db = str(tmp_path / "s.db")
    session = _one_patient_session(tmp_path, db, 3)
    out = tmp_path / "out"
    wedged = _uid("551")
    try:
        _wedge(monkeypatch, functools.partial(_wedged_export, wedged))
        outcome = _run_bounded(
            _write_tree(session, out, store_backend=session.store_backend),
            120)
        assert not outcome["hung"], "write_tree() waited for good"
        assert type(outcome.get("error")) is RuntimeError, outcome
    finally:
        monkeypatch.undo()
        session.close()
    rows = _audit_errors(db)
    assert len(rows) == 1, rows
    assert rows[0][0] == wedged, rows
    assert "its export did not finish" in rows[0][1], rows


def test_a_write_tree_failure_on_threads_is_an_error_row(tmp_path,
                                                         monkeypatch):
    """#5 (Q2): the same row for a worker's own raise, on threads, where
    there is no bound.

    Killing mutation: `_report_export_failures` not called by
    `write_tree()`.
    """
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES")
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    db = str(tmp_path / "s.db")
    session = _one_patient_session(tmp_path, db, 2)
    out = tmp_path / "out"
    bad = _uid("551")
    # Inside the worker's `try`, so the failure is its outcome and the row
    # is keyed on the instance. A raise from the whole worker would be a
    # bare exception, keyed "UNKNOWN", as `session.export()` keys it.
    real = io_handlers._build_export_dataset  # pylint: disable=protected-access

    def exploding(ctx, *args):
        if ctx.instance.sop_instance_uid == bad:
            raise RuntimeError("export worker exploded")
        return real(ctx, *args)

    monkeypatch.setattr(io_handlers, "_build_export_dataset", exploding)
    try:
        with pytest.raises(RuntimeError, match="Export incomplete. 1 failed"):
            _write_tree(session, out,
                        store_backend=session.store_backend)()
    finally:
        monkeypatch.undo()
        session.close()
    rows = _audit_errors(db)
    assert len(rows) == 1, rows
    assert rows[0][0] == bad, rows
    assert "export worker exploded" in rows[0][1], rows


def test_write_tree_under_force_threads_runs_in_this_process(tmp_path,
                                                             monkeypatch):
    """#6, a guard (§5): `ISOCENTER_FORCE_THREADS` still puts `write_tree()`
    on threads, so a worker patched in this process is the one that runs
    and every file holds its mark. Green before and after the change.

    Killing mutation: `maxtasksperchild` handed to `write_tree()`'s
    dispatch, which outranks the variable and sends the work to spawned
    processes the patch does not reach.
    """
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES")
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    session = _one_patient_session(tmp_path, str(tmp_path / "s.db"), 2)
    out = tmp_path / "out"
    real = io_handlers._export_instance_worker  # pylint: disable=protected-access

    def marking(ctx):
        ctx.instance.set_attr("0008,1030", MARK)
        return real(ctx)

    monkeypatch.setattr(io_handlers, "_export_instance_worker", marking)
    try:
        _write_tree(session, out)()
    finally:
        monkeypatch.undo()
        session.close()
    files = sorted(out.rglob("*.dcm"))
    assert len(files) == 2, files
    for path in files:
        assert pydicom.dcmread(str(path)).StudyDescription == MARK, path


def _wedge_one_in_a_callers_pool(uid):
    """`ProcessPoolExecutor` initializer: as `_wedged_export`."""
    _wedged_export(uid)


def test_a_write_tree_on_a_callers_executor_stops_at_the_bound(
        tmp_path, monkeypatch):
    """#11 (Q7): a caller's `ProcessPoolExecutor` is bounded too. Its
    workers are killed at the first wait past the bound, and the call
    raises naming the bound. Every instance whose result had not come back
    is counted failed with one `ERROR` row, never under the pool's class
    name. Measured: an ordered map loses the results behind the wedged
    one, so a file can be on disk and counted failed (Q6: no read-back);
    the count is therefore at least the files not written.

    Measured at 6f4365c9: waiting for good.
    Killing mutation: no `task_timeout` on the dispatch.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    db = str(tmp_path / "s.db")
    session = _one_patient_session(tmp_path, db, 8)
    out = tmp_path / "out"
    wedged = _uid("551")
    executor = ProcessPoolExecutor(
        2, initializer=_wedge_one_in_a_callers_pool, initargs=(wedged,))
    try:
        outcome = _run_bounded(
            _write_tree(session, out, executor=executor,
                        store_backend=session.store_backend), 120)
        assert not outcome["hung"], "write_tree() waited for good"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        text = str(error)
        assert "ISOCENTER_TASK_TIMEOUT" in text, text
        assert "_RanPastTheBound" not in text, text
        written = _written(out)
        assert wedged not in written, written
        failed = int(text.split(" failed.")[0].rsplit(" ", 1)[1])
        assert failed >= 8 - len(written), (failed, written)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        monkeypatch.undo()
        session.close()
    rows = _audit_errors(db)
    assert len(rows) == failed, (rows, failed)
    assert wedged in {uid for uid, _ in rows}, rows
    for uid, details in rows:
        assert uid != "UNKNOWN", rows
        assert "_RanPastTheBound" not in details, rows
        assert "ISOCENTER_TASK_TIMEOUT" in details, rows


def test_a_write_tree_stop_says_the_bound_once(tmp_path, monkeypatch):
    """Review N1: an instance with no result behind the pool's stop is
    described by the pool's own text, `_RanPastTheBound`'s, which opens
    "no result came back for <n> s". The row and the raise carry that
    text once; a prefix of this module's own must not say it again.

    The pool is not run: `run_parallel` hands back the stop alone, as a
    caller's executor does when the first wait runs past the bound.

    Measured at 8565d065: the phrase twice in the row and in the raise.
    Killing mutation: the prefix "no result came back for it: " restored.
    """
    phrase = "no result came back for"
    db = str(tmp_path / "s.db")
    session = _one_patient_session(tmp_path, db, 2)
    stop = parallel._RanPastTheBound(BOUND, BOUND + 0.5)  # pylint: disable=protected-access
    monkeypatch.setattr(io_handlers, "run_parallel",
                        lambda *args, **kwargs: [stop])
    try:
        with pytest.raises(RuntimeError) as raised:
            _write_tree(session, tmp_path / "out",
                        store_backend=session.store_backend)()
    finally:
        session.close()
    text = str(raised.value)
    assert text.count(phrase) == 1, text
    assert "ISOCENTER_TASK_TIMEOUT" in text, text
    rows = _audit_errors(db)
    assert len(rows) == 2, rows
    for _uid_, details in rows:
        assert details.count(phrase) == 1, details
        assert "ISOCENTER_TASK_TIMEOUT" in details, details


# --- discover_redaction_zones -------------------------------------------


def test_a_discovery_whose_read_never_finishes_raises(tmp_path, monkeypatch,
                                                      ocr_present):
    """#7 (Q4): on a file store discovery runs on processes, and an OCR
    read that never returns makes it raise a plain `RuntimeError` naming
    the call and the bound, with nothing returned and no worker left.

    Measured at 6f4365c9: discovery ran on threads (`force_threads=True`),
    where the initializer does not run and nothing is bounded.
    Killing mutation: `force_threads=True` kept, or no `task_timeout`.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    session = _one_patient_session(tmp_path, str(tmp_path / "s.db"), 2)
    try:
        before = _children()
        _wedge(monkeypatch, _wedged_discover)
        outcome = _run_bounded(
            functools.partial(session.discover_redaction_zones, ""), 120)
        assert not outcome["hung"], "discover_redaction_zones() waited"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        text = str(error)
        assert text.startswith("discover_redaction_zones() did not finish"), (
            text)
        assert f"{BOUND} s bound (ISOCENTER_TASK_TIMEOUT)" in text, text
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_a_discovery_on_the_recycling_pool_raises_at_the_first_stop(
        tmp_path, monkeypatch, ocr_present):
    """#8 (Q4) under `ISOCENTER_MAX_TASKS_PER_CHILD`: the first wait past
    the bound raises the same `RuntimeError`, and the read started once:
    no run alone.

    Killing mutation: `retry_alone=False` left off the dispatch (two
    starts, and `_TaskDidNotFinish` in place of a result).
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(RECYCLING_BOUND))
    monkeypatch.setenv("ISOCENTER_MAX_TASKS_PER_CHILD", "5")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "1")
    log = str(tmp_path / "starts.log")
    session = _one_patient_session(tmp_path, str(tmp_path / "s.db"), 2)
    try:
        before = _children()
        _wedge(monkeypatch, functools.partial(_wedged_discover_logging, log))
        outcome = _run_bounded(
            functools.partial(session.discover_redaction_zones, ""), 120)
        assert not outcome["hung"], "discover_redaction_zones() waited"
        error = outcome.get("error")
        assert type(error) is RuntimeError, outcome
        text = str(error)
        assert text.startswith("discover_redaction_zones() did not finish"), (
            text)
        assert f"{RECYCLING_BOUND} s bound (ISOCENTER_TASK_TIMEOUT)" in text
        assert _starts(log) == ["start"], _starts(log)
        assert _no_new_child_left(before), (before, _children())
    finally:
        monkeypatch.undo()
        session.close()


def test_a_discovery_on_a_memory_store_stays_on_threads(monkeypatch,
                                                        ocr_present):
    """#13, a guard (Q8, §5): on a `:memory:` store discovery keeps its
    threads, even under `ISOCENTER_FORCE_PROCESSES`, so a worker patched
    in this process is the one that runs. Green before and after.

    Killing mutation: `force_threads` dropped for a `:memory:` store.
    """
    calls = []

    def recording(args):
        instance, _cmd = args
        calls.append(instance.sop_instance_uid)
        return (instance.sop_instance_uid,
                pixel_analysis._InstanceOcr([], True, None))  # pylint: disable=protected-access

    monkeypatch.setattr(session_module, "_discover_worker", recording)
    with DicomSession(":memory:") as session:
        os.makedirs("in")
        write_ct(os.path.join("in", "0.dcm"), "P0", "550")
        session.ingest("in")
        result = session.discover_redaction_zones("")
    assert calls == [_uid("550")], calls
    assert result.n_sources == 1


# --- the documented promise ----------------------------------------------


def test_the_environment_page_names_both_calls_as_bounded():
    """#10: `docs/environment.md` no longer says the two calls have no
    limit, and names both under `ISOCENTER_TASK_TIMEOUT`.

    Killing mutation: the old sentence left in place.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "docs", "environment.md"),
              encoding="utf-8") as handle:
        text = handle.read()
    row = next(line for line in text.splitlines()
               if line.startswith("| **`ISOCENTER_TASK_TIMEOUT`**"))
    assert "write_tree()" in row, row
    assert "discover_redaction_zones()" in row, row
    flat = " ".join(text.split())
    assert "have no limit" not in flat
    assert "no time bound" not in flat or "write_tree()" not in flat.split(
        "no time bound")[0][-200:]
