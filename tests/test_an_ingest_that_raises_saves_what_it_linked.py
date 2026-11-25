"""An `ingest()` that raises saves the files it had linked (#666).

Ctrl-C during an ingest, or a pool failure that is not a dead worker
(`RuntimeError: cannot schedule new futures after shutdown`, which
`_ingest_results` re-raises), reached the caller with every file linked so
far unsaved. `close()` then dropped them with a `WARNING`, their frames
stayed in the sidecar until `compact()`, and the next ingest read every
file again (measured on 9646b338: 0 of 3 stored, all 3 read again).

Now `Session.ingest()` saves what this call linked, after the pass-lock
is released, logs one `WARNING` line naming the exception and the count,
and raises the same exception (owner ruling of 2026-11-25 on #666). No audit
row: an interruption is not a fact about the data, and a row would cost
every interrupted-then-resumed run its PASS. When the call linked nothing,
nothing is saved or logged. When the save itself fails, the original
exception is raised with a note naming the save's failure.

The interrupt is injected at `io_handlers._apply_patient_link`, the link
of one file, and the worker runs in-process.

Names `isocenter.session` and `isocenter.io_handlers`.
"""
import fcntl
import logging
import os
import sqlite3

import pytest

from isocenter import io_handlers
from isocenter.session import DicomSession

from support.ct_small_files import row_counts, write_ct


def _in_process(monkeypatch):
    monkeypatch.setattr(io_handlers, "run_parallel",
                        lambda fn, items, *args, **kwargs: [fn(x) for x in items])


def _three(folder, edit_first=None):
    paths = [write_ct(os.path.join(str(folder), f"{name}.dcm"), f"P-666-{n}",
                      666 + n)
             for n, name in enumerate("abc")]
    if edit_first is not None:
        import pydicom  # pylint: disable=import-outside-toplevel
        ds = pydicom.dcmread(paths[0])
        edit_first(ds)
        ds.save_as(paths[0])
    return paths


def _interrupt_at_link(monkeypatch, n, exc=KeyboardInterrupt):
    """Raise `exc` when the `n`th file (from 1) of this process is linked."""
    real = io_handlers._apply_patient_link
    calls = []

    def link(*args, **kwargs):
        calls.append(1)
        if len(calls) == n:
            raise exc()
        return real(*args, **kwargs)

    monkeypatch.setattr(io_handlers, "_apply_patient_link", link)
    return calls


def _instances(session):
    return [i for p in session.store.patients for st in p.studies
            for se in st.series for i in se.instances]


def _audit(db):
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT action_type, entity_uid, details FROM audit_log "
            "ORDER BY id").fetchall()


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING]


def test_a_ctrl_c_saves_the_file_linked_and_the_next_ingest_reads_the_rest(
        tmp_path, monkeypatch, caplog):
    """T5a. Red before 1.1: 0 stored, and the next ingest read all 3."""
    _in_process(monkeypatch)
    _three(tmp_path / "in")
    db = str(tmp_path / "s.db")
    with monkeypatch.context() as patch:
        _interrupt_at_link(patch, 2)
        session = DicomSession(persistence_file=db)
        try:
            with caplog.at_level(logging.WARNING, logger="isocenter"):
                with pytest.raises(KeyboardInterrupt):
                    session.ingest(str(tmp_path / "in"))
            said = _warnings(caplog)
        finally:
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="isocenter"):
                session.close()
            closing = _warnings(caplog)

    assert said == [
        "ingest() raised KeyboardInterrupt after linking 1 file(s); they "
        "were saved. Ingest the folder again to read the rest: files "
        "already in the store are skipped."]
    assert closing == [], "close() found unsaved work"
    assert row_counts(db) == (1, 1, 1, 1)
    assert _audit(db) == [], "an interruption writes no audit row"
    with DicomSession(persistence_file=db) as reopened:
        assert len(_instances(reopened)) == 1
        summary = reopened.ingest(str(tmp_path / "in"))
        assert (summary.ingested, summary.skipped, summary.failed) == (2, 1, 0)
        assert len(_instances(reopened)) == 3


def test_a_pool_failure_after_one_file_saves_that_file(tmp_path, monkeypatch):
    """T5b. The natural pool case: `_ingest_results` re-raises it."""
    _three(tmp_path / "in")

    def run_parallel(fn, items, **_kwargs):
        yield fn(items[0])
        yield RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(io_handlers, "run_parallel", run_parallel)
    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        with pytest.raises(RuntimeError, match="after shutdown"):
            session.ingest(str(tmp_path / "in"))
    assert row_counts(db) == (1, 1, 1, 1)


def test_a_save_that_fails_leaves_the_original_exception_with_a_note(
        tmp_path, monkeypatch, caplog):
    """T5c. The caller gets the interrupt, not the save's `OSError`."""
    _in_process(monkeypatch)
    _three(tmp_path / "in")
    _interrupt_at_link(monkeypatch, 2)
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        real_save = session.save

        def save(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(session, "save", save)
        with caplog.at_level(logging.WARNING, logger="isocenter"):
            with pytest.raises(KeyboardInterrupt) as raised:
                session.ingest(str(tmp_path / "in"))
        said = _warnings(caplog)
        monkeypatch.setattr(session, "save", real_save)
    sentence = (
        "ingest() raised KeyboardInterrupt after linking 1 file(s), and "
        "saving them failed (OSError: disk full); they are not saved. "
        "Call save() to try again before close().")
    assert said == [sentence]
    assert raised.value.__notes__ == [sentence]


def test_a_second_interrupt_during_the_save_is_not_caught(tmp_path, monkeypatch):
    """A Ctrl-C during the save propagates, with the first as its context."""
    _in_process(monkeypatch)
    _three(tmp_path / "in")
    _interrupt_at_link(monkeypatch, 2, exc=lambda: KeyboardInterrupt("first"))
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        real_save = session.save

        def save(*_args, **_kwargs):
            raise KeyboardInterrupt("second")

        monkeypatch.setattr(session, "save", save)
        with pytest.raises(KeyboardInterrupt) as raised:
            session.ingest(str(tmp_path / "in"))
        monkeypatch.setattr(session, "save", real_save)
    assert raised.value.args == ("second",)
    assert raised.value.__context__.args == ("first",)


def test_a_raise_before_any_link_saves_nothing_and_says_nothing(
        tmp_path, monkeypatch, caplog):
    """T5d. Nothing linked, so no save and no line."""
    _in_process(monkeypatch)
    _three(tmp_path / "in")
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        saves = []
        monkeypatch.setattr(session, "save",
                            lambda *a, **k: saves.append(1))

        def superseded():
            raise RuntimeError("injected")

        monkeypatch.setattr(session.store, "get_superseded_uids", superseded)
        with caplog.at_level(logging.WARNING, logger="isocenter"):
            with pytest.raises(RuntimeError, match="injected"):
                session.ingest(str(tmp_path / "in"))
        said = _warnings(caplog)
        monkeypatch.undo()
    assert saves == []
    assert said == []


def test_the_count_is_this_calls_links_not_earlier_edits(
        tmp_path, monkeypatch, caplog):
    """T5e. An instance edited before the call does not make it save."""
    _in_process(monkeypatch)
    write_ct(tmp_path / "first" / "x.dcm", "P-666-X", 6660)
    _three(tmp_path / "in")
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "first"))
        [held] = _instances(session)
        held.set_attr("0008,103e", "edited")
        assert held.has_unsaved_changes
        saves = []
        real_save = session.save
        monkeypatch.setattr(session, "save",
                            lambda *a, **k: saves.append(1))
        _interrupt_at_link(monkeypatch, 1)
        with caplog.at_level(logging.WARNING, logger="isocenter"):
            with pytest.raises(KeyboardInterrupt):
                session.ingest(str(tmp_path / "in"))
        said = _warnings(caplog)
        monkeypatch.setattr(session, "save", real_save)
    assert saves == []
    assert said == []


def test_a_linked_files_rows_are_saved_with_it(tmp_path, monkeypatch):
    """T5f. The first file is linked and counted. The second owes a HighBit
    row, and the interrupt falls once it is linked, before it is
    counted (`on_linked`). The save stores the whole graph, so it stores the second file
    too, and its row with it, because the row was queued before the link.

    Red if the rows are queued after the file is counted (after
    `on_linked`): the second file is then stored without the row that
    bars its PASS. Rows queued after the link but before the count are
    written before this interrupt falls, so this test passes under that
    mutant; `test_the_rows_are_queued_before_the_link` (T4f) is the one
    that kills it.
    """
    _in_process(monkeypatch)
    paths = _three(tmp_path / "in")
    import pydicom  # pylint: disable=import-outside-toplevel
    ds = pydicom.dcmread(paths[1])
    ds.HighBit = 11
    ds.save_as(paths[1])
    real = io_handlers.DicomImporter.import_files
    calls = []

    def import_files(*args, on_linked=None, **kwargs):
        def counted():
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            on_linked()
        return real(*args, on_linked=counted, **kwargs)

    monkeypatch.setattr(io_handlers.DicomImporter, "import_files",
                        staticmethod(import_files))
    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        with pytest.raises(KeyboardInterrupt):
            session.ingest(str(tmp_path / "in"))
    assert row_counts(db)[3] == 2
    assert [(a, e) for a, e, _d in _audit(db)] == [
        ("WARNING", ds.SOPInstanceUID)]


def test_the_save_runs_with_the_pass_lock_released(tmp_path, monkeypatch):
    """The save after a raise runs outside the pass-lock, where the save
    of a completed ingest runs. Red if it is moved inside it: an exclusive
    try-lock of the pass-lock then fails."""
    _in_process(monkeypatch)
    _three(tmp_path / "in")
    _interrupt_at_link(monkeypatch, 2)
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        real_save = session.save
        path = session.store_backend._pass_lock_path()
        free = []

        def save(*args, **kwargs):
            with open(path, "a+b") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    free.append(False)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                    free.append(True)
            return real_save(*args, **kwargs)

        monkeypatch.setattr(session, "save", save)
        with pytest.raises(KeyboardInterrupt):
            session.ingest(str(tmp_path / "in"))
        monkeypatch.setattr(session, "save", real_save)
    assert free == [True]
