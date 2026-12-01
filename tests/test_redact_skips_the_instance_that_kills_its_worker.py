"""`redact()` skips the instance that kills its worker, and `export()`
withholds it while a zone covers it (#668; owner rulings Q1, Q6 on X4,
2026-11-25).

Measured at 9646b338 on 3.12 (8 instances, 2 workers, the worker handed one
instance SIGKILLed): `redact()` redacted 3 of 8, raised `RedactionError`
counting 1 failure keyed `UNKNOWN`, and the next `export()` wrote all 8, the
instance `redact()` never redacted included, with no row naming it.

Now the redaction runs isolated (`run_parallel(isolate=True)`): the
instances behind the dead worker are redacted, and the one that ends a fresh
worker alone is skipped. It gets one `ERROR` row keyed on its SOP Instance
UID, and a mark, `io_handlers.REDACTION_NOT_DONE_ATTR`, which `export()`
reads: while a configured zone covers its series the instance is withheld
with one `WARNING` row. A later `redact()` that redacts it clears the mark.
The same holds for the `burned_in_text` reads of `redact()` and of
`export(check_burned_in=True)`, whose culprit is read as unread.

Processes are forced (`ISOCENTER_FORCE_PROCESSES=1`): on 3.14t `redact()`
runs in threads by default, where the initializer that kills the worker
never runs and nothing would die.
"""
import functools
import glob
import multiprocessing
import os
import signal
import sqlite3
import time

import pytest

from isocenter import entities, io_handlers, parallel, pixel_analysis, services
from isocenter import session as session_module
from isocenter.services import RedactionError
from isocenter.session import DicomSession

from support.ct_small_files import write_ct
from support.project_secret import FIXED_A, load_fixed_secret
# pylint: disable=wrong-import-order
from test_parallel_contract import _no_child_left, _run_bounded

RULE = {"serial_number": "*", "redaction_zones": [[0, 8, 0, 8]]}
BOUND = 6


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
    monkeypatch.setattr(parallel, "_POOL_WATCH_S", 0.2)
    monkeypatch.setattr(parallel, "_BROKEN_POOL_GRACE_S", 2.0)


# --- pool initializers (module scope: they pickle into spawned workers) -----

def _end_redacting(uid, how="die", outcome_for=None):
    """The worker handed `uid`'s redaction task SIGKILLs itself (`how ==
    "die"`) or never returns (`"wedge"`). `outcome_for`, a UID, gets an
    `ok=False` outcome instead of its redaction, as a zone that could not
    be applied does."""
    # pylint: disable=import-outside-toplevel
    from isocenter import services as module
    real = module.RedactionService.execute_redaction_task

    def task(self, item):
        if item.get("original_sop_uid") == uid:
            if how == "wedge":
                while True:
                    time.sleep(3600)
            os.kill(os.getpid(), signal.SIGKILL)
        if outcome_for is not None and item.get("original_sop_uid") == outcome_for:
            return module.RedactionOutcome(
                ok=False, sop_instance_uid=outcome_for,
                error="the zone could not be applied")
        return real(self, item)
    module.RedactionService.execute_redaction_task = task


def _end_reading(uid, how="die"):
    """The worker handed `uid`'s burned-in text read SIGKILLs itself, or
    never returns."""
    # pylint: disable=import-outside-toplevel
    from isocenter import session as module
    real = module._burned_in_text_worker  # pylint: disable=protected-access

    def read(args):
        if getattr(args[0], "sop_instance_uid", None) == uid:
            if how == "wedge":
                while True:
                    time.sleep(3600)
            os.kill(os.getpid(), signal.SIGKILL)
        return real(args)
    module._burned_in_text_worker = read  # pylint: disable=protected-access


# --- helpers ------------------------------------------------------------------

def _instances(session):
    return [i for p in session.store.patients for st in p.studies
            for se in st.series for i in se.instances]


def _rows(db, kind=None):
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT action_type, entity_uid, details "
                            "FROM audit_log ORDER BY id").fetchall()
    return [r for r in rows if kind is None or r[0] == kind]


def _cohort(tmp_path, n=8):
    for i in range(n):
        write_ct(str(tmp_path / "in" / f"{i}.dcm"), f"P{i}", f"66{i}")


def _open(tmp_path, db=None):
    session = DicomSession(db or str(tmp_path / "s.db"))
    load_fixed_secret(session, tmp_path, FIXED_A)
    return session


def _killing(monkeypatch, initializer):
    monkeypatch.setattr(parallel, "resolve_worker_initializer",
                        lambda disable_gc=False: initializer)


def _redact_with_one_culprit(tmp_path, monkeypatch, how="die"):
    """Ingest 8, rule on every series, redact with `how` on the middle
    instance. Returns `(session, culprit, outcome)`; the session is open."""
    _cohort(tmp_path)
    session = _open(tmp_path)
    session.ingest(str(tmp_path / "in"))
    session.configuration.rules = [dict(RULE)]
    session.save(sync=True)
    culprit = sorted(i.sop_instance_uid for i in _instances(session))[4]
    with monkeypatch.context() as patch:
        _killing(patch, functools.partial(_end_redacting, culprit, how))
        outcome = _run_bounded(
            lambda: session.redact(show_progress=False), 240)
    return session, culprit, outcome


def _by_source_uid(session, uid):
    for inst in _instances(session):
        if uid in (inst.sop_instance_uid,
                   inst.attributes.get(entities.SOURCE_SOP_UID_ATTR)):
            return inst
    raise AssertionError(uid)


# --- redact() ------------------------------------------------------------------

def test_redact_skips_the_culprit_and_export_withholds_it(tmp_path,
                                                          monkeypatch):
    """T7: one culprit of 8. `redact()` returns 7 and raises nothing; one
    `ERROR` row keyed on the culprit's UID says its redaction ended the
    worker; the culprit holds the mark and no hash, and its revision moved
    so the mark is saved. After `save()` and a reopen, `export()` writes 7
    files, withholds the culprit with one `WARNING` row, and counts it in
    the `EXPORT` row's withheld clause.

    Killing mutation: the death read as the pool's failure (`RedactionError`,
    3 of 8); the mark not written, or written with `set_attr` (lower-cased,
    so the gate never finds it); no `mark_modified()` (the reopen loses it).
    """
    db = str(tmp_path / "s.db")
    session, culprit, outcome = _redact_with_one_culprit(tmp_path,
                                                         monkeypatch)
    try:
        assert not outcome["hung"], outcome
        assert "error" not in outcome, outcome.get("error")
        assert outcome["value"] == 7
        session.store_backend.flush_audit_queue()
        errors = _rows(db, "ERROR")
        assert [uid for _, uid, _ in errors] == [culprit], errors
        assert errors[0][2].startswith(
            f"Redaction skipped instance {culprit}: its redaction ended the "
            f"worker process it ran on (exit code -9)"), errors[0][2]
        assert "export() withholds it while a configured zone covers it" \
            in errors[0][2]
        hashed = [i for i in _instances(session)
                  if i.attributes.get(io_handlers.REDACTION_HASH_ATTR)]
        assert len(hashed) == 7
        inst = _by_source_uid(session, culprit)
        assert inst.sop_instance_uid == culprit
        assert inst.attributes.get(io_handlers.REDACTION_NOT_DONE_ATTR) \
            == "ended its worker"
        assert inst.has_unsaved_changes
        session.save(sync=True)
    finally:
        session.close()
    assert _no_child_left(), multiprocessing.active_children()

    out = tmp_path / "out"
    # Reopened, not given its secret again: the store holds it.
    with DicomSession(db) as reopened:
        reopened.configuration.rules = [dict(RULE)]
        assert _by_source_uid(reopened, culprit).attributes.get(
            io_handlers.REDACTION_NOT_DONE_ATTR) == "ended its worker"
        summary = reopened.export(str(out), use_compression=False,
                                  show_progress=False)
        reopened.store_backend.flush_audit_queue()
    files = glob.glob(str(out / "**" / "*.dcm"), recursive=True)
    assert summary.written == 7 and len(files) == 7
    assert not [f for f in files if culprit in f]
    held = [r for r in _rows(db, "WARNING") if r[1] == culprit
            and "redact() could not redact it" in r[2]]
    assert len(held) == 1, _rows(db, "WARNING")
    assert "withheld instance " + culprit in held[0][2]
    assert "(ended its worker)" in held[0][2]
    exported = [r for r in _rows(db, "EXPORT") if "DICOM export to" in r[2]]
    assert exported[-1][2].endswith(
        "; 1 more withheld because redact() could not redact them."), \
        exported[-1][2]


def test_a_redaction_that_never_finishes_twice_is_skipped(tmp_path,
                                                          monkeypatch):
    """T8: the culprit's task never returns. Past the bound twice, the
    second time alone, it is skipped like a death: `redact()` returns 7,
    one `ERROR` row names the bound, and the mark says "did not finish".

    Measured at 9646b338: still running at 90 s with a bound of 5 s.
    Killing mutation: no `task_timeout` on the redaction dispatch.
    """
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    db = str(tmp_path / "s.db")
    session, culprit, outcome = _redact_with_one_culprit(
        tmp_path, monkeypatch, how="wedge")
    try:
        assert not outcome["hung"], "redact() waited for good"
        assert "error" not in outcome, outcome.get("error")
        assert outcome["value"] == 7
        session.store_backend.flush_audit_queue()
        errors = _rows(db, "ERROR")
        assert [uid for _, uid, _ in errors] == [culprit], errors
        assert (f"its redaction did not finish within the {BOUND} s bound "
                f"(ISOCENTER_TASK_TIMEOUT) twice") in errors[0][2]
        assert _by_source_uid(session, culprit).attributes.get(
            io_handlers.REDACTION_NOT_DONE_ATTR) == "did not finish"
    finally:
        session.close()
    assert _no_child_left(), multiprocessing.active_children()


def test_a_redact_that_redacts_the_culprit_clears_the_mark(tmp_path,
                                                          monkeypatch):
    """T9: `redact()` again without the kill redacts the culprit and clears
    its mark, and the next export writes all 8.

    Killing mutation: the mark never cleared (the culprit stays withheld).
    """
    db = str(tmp_path / "s.db")
    session, culprit, outcome = _redact_with_one_culprit(tmp_path,
                                                         monkeypatch)
    try:
        assert outcome.get("value") == 7, outcome
        assert session.redact(show_progress=False) == 1
        inst = _by_source_uid(session, culprit)
        assert io_handlers.REDACTION_NOT_DONE_ATTR not in inst.attributes
        assert inst.attributes.get(io_handlers.REDACTION_HASH_ATTR)
        summary = session.export(str(tmp_path / "out"), use_compression=False,
                                 show_progress=False)
        assert summary.written == 8
        session.store_backend.flush_audit_queue()
        assert not [r for r in _rows(db, "WARNING")
                    if "redact() could not redact it" in r[2]]
    finally:
        session.close()


def test_a_mark_no_zone_covers_withholds_nothing(tmp_path, monkeypatch):
    """T10, owner ruling Q1: once no rule's zone covers the culprit's
    series, it is written like any instance no rule covers, with no
    withhold row; the mark stays for a later `redact()`.

    Killing mutation: the zone condition dropped from the gate (the culprit
    is withheld for good once its rule is gone).
    """
    db = str(tmp_path / "s.db")
    session, culprit, outcome = _redact_with_one_culprit(tmp_path,
                                                         monkeypatch)
    try:
        assert outcome.get("value") == 7, outcome
        session.configuration.rules = []
        summary = session.export(str(tmp_path / "out"), use_compression=False,
                                 show_progress=False)
        assert summary.written == 8
        session.store_backend.flush_audit_queue()
        assert not [r for r in _rows(db, "WARNING")
                    if "redact() could not redact it" in r[2]]
        assert _by_source_uid(session, culprit).attributes.get(
            io_handlers.REDACTION_NOT_DONE_ATTR) == "ended its worker"
    finally:
        session.close()


def test_the_skip_does_not_stale_the_culprits_phi_status(tmp_path,
                                                         monkeypatch):
    """T11: `audit()` and `anonymize()` before the pass. The mark is written
    inside the status carry, so the culprit's recorded status is still
    current after the skip. The mark is not part of the attestation.

    Killing mutation: the mark left out of `_REDACTION_SKIPPED_ATTRS` (the
    carry reads it as a caller's edit and the status goes stale).
    """
    assert io_handlers.REDACTION_NOT_DONE_ATTR not in \
        services._ATTESTATION_ATTRS  # pylint: disable=protected-access
    assert io_handlers.REDACTION_NOT_DONE_ATTR in \
        services._REDACTION_SKIPPED_ATTRS  # pylint: disable=protected-access
    _cohort(tmp_path, 4)
    session = _open(tmp_path)
    try:
        session.ingest(str(tmp_path / "in"))
        session.anonymize(session.audit())
        session.configuration.rules = [dict(RULE)]
        session.save(sync=True)
        culprit = sorted(i.sop_instance_uid for i in _instances(session))[1]
        before = _by_source_uid(session, culprit).phi_status
        with monkeypatch.context() as patch:
            _killing(patch, functools.partial(_end_redacting, culprit))
            outcome = _run_bounded(
                lambda: session.redact(show_progress=False), 240)
        assert outcome.get("value") == 3, outcome
        inst = _by_source_uid(session, culprit)
        assert inst.attributes.get(io_handlers.REDACTION_NOT_DONE_ATTR)
        assert inst.phi_status == before
        assert inst.phi_status.name != "UNSCANNED"
    finally:
        session.close()


def test_a_skip_is_listed_in_a_redaction_error_raised_for_a_zone(tmp_path,
                                                                 monkeypatch):
    """Owner ruling Q6: a pass with one skip and one zone that could not be
    applied raises `RedactionError`, which lists both and counts 2 of 8.
    A skip alone never raises (T7). The message has one period before
    "See" (X6 §9: it read `.. See`).

    Killing mutation: the skip left out of `failures`.
    """
    _cohort(tmp_path)
    session = _open(tmp_path)
    try:
        session.ingest(str(tmp_path / "in"))
        session.configuration.rules = [dict(RULE)]
        uids = sorted(i.sop_instance_uid for i in _instances(session))
        culprit, failing = uids[4], uids[6]
        with monkeypatch.context() as patch:
            _killing(patch, functools.partial(
                _end_redacting, culprit, "die", failing))
            outcome = _run_bounded(
                lambda: session.redact(show_progress=False), 240)
        error = outcome.get("error")
        assert isinstance(error, RedactionError), outcome
        assert error.attempted == 8
        assert sorted(uid for uid, _ in error.failures) == sorted(
            [culprit, failing])
        assert str(error).startswith("Redaction failed for 2 of 8 instances")
        assert ".. See" not in str(error), str(error)
    finally:
        session.close()


def test_a_mark_cleared_by_a_redact_that_changes_nothing_survives_a_reopen(
        tmp_path, monkeypatch):
    """A `redact()` whose task for a marked instance returns with nothing to
    change (its attestation hash is current) clears the mark, and the clear
    reaches the store: after `save()` and a reopen the mark is gone and the
    next export writes all 8.

    The path is redact; `redact(force=True)` with the culprit killed (it
    keeps its hash from the first pass and gains the mark); save; reopen;
    `redact()` (hash skip, `ok=True`); save; reopen. Only the clear changes
    the instance, so nothing else moves its revision.

    Killing mutation: the `mark_modified()` after the mark is deleted
    (the clear is in memory only; the reopen brings the mark back and the
    export withholds the instance). Adopted from review round 3 of X4.
    """
    db = str(tmp_path / "s.db")
    _cohort(tmp_path)
    session = _open(tmp_path, db)
    try:
        session.ingest(str(tmp_path / "in"))
        session.configuration.rules = [dict(RULE)]
        assert session.redact(show_progress=False) == 8
        culprit = sorted(i.sop_instance_uid for i in _instances(session))[4]
        with monkeypatch.context() as patch:
            _killing(patch, functools.partial(_end_redacting, culprit))
            outcome = _run_bounded(lambda: session.redact(
                show_progress=False, force=True), 240)
        assert "error" not in outcome, outcome.get("error")
        assert io_handlers.REDACTION_NOT_DONE_ATTR in _by_source_uid(
            session, culprit).attributes
        session.save(sync=True)
    finally:
        session.close()
    assert _no_child_left(), multiprocessing.active_children()

    with DicomSession(db) as reopened:
        reopened.configuration.rules = [dict(RULE)]
        inst = _by_source_uid(reopened, culprit)
        assert io_handlers.REDACTION_NOT_DONE_ATTR in inst.attributes
        reopened.redact(show_progress=False)
        assert io_handlers.REDACTION_NOT_DONE_ATTR not in inst.attributes
        assert inst.has_unsaved_changes
        reopened.save(sync=True)

    with DicomSession(db) as again:
        again.configuration.rules = [dict(RULE)]
        assert io_handlers.REDACTION_NOT_DONE_ATTR not in _by_source_uid(
            again, culprit).attributes, "the cleared mark came back"
        summary = again.export(str(tmp_path / "out"), use_compression=False,
                               show_progress=False)
    assert summary.written == 8


ESC_UID = "1.2.826.0.1.668\x1b[31m"


def test_a_skip_row_holds_printable_text(tmp_path):
    """X8a's rule (#1076, #1021) on the skip row: a SOP Instance UID holding
    ESC (reachable only through a caller's assignment) is written in the
    row's text as its escape. The row's key stays the UID as held, as the
    export `ERROR` row's does.

    Killing mutation: the skip row's text built without `printable` (a raw
    ESC in the store and the report).
    """
    _cohort(tmp_path, 1)
    db = str(tmp_path / "s.db")
    session = _open(tmp_path, db)
    try:
        session.ingest(str(tmp_path / "in"))
        (inst,) = _instances(session)
        inst.sop_instance_uid = ESC_UID
        marker = parallel._TaskEndedItsWorker(  # pylint: disable=protected-access
            {"original_sop_uid": ESC_UID}, -9)
        reported = session._skip_instances_not_redacted(  # pylint: disable=protected-access
            [marker], {ESC_UID: inst}, [], 600)
        session.store_backend.flush_audit_queue()
        rows = _rows(db, "ERROR")
        assert [r[1] for r in rows] == [ESC_UID], rows
        assert "\x1b" not in rows[0][2], rows[0][2]
        assert rows[0][2].startswith(
            "Redaction skipped instance 1.2.826.0.1.668\\x1b[31m: "), rows[0][2]
        assert ["\x1b" in detail for _uid, detail in reported] == [False]
    finally:
        session.close()


def test_a_withhold_row_for_a_skip_holds_printable_text(tmp_path):
    """The same rule on `export()`'s withhold row for a marked instance:
    the UID in the text is its escape, and the key is the UID as held.

    Killing mutation: the withhold row built without `printable`.
    """
    _cohort(tmp_path, 2)
    db = str(tmp_path / "s.db")
    session = _open(tmp_path, db)
    try:
        session.ingest(str(tmp_path / "in"))
        session.configuration.rules = [dict(RULE)]
        inst = sorted(_instances(session), key=lambda i: i.sop_instance_uid)[0]
        inst.sop_instance_uid = ESC_UID
        inst.attributes[io_handlers.REDACTION_NOT_DONE_ATTR] = \
            "ended its worker"
        inst.mark_modified()
        summary = session.export(str(tmp_path / "out"),
                                 use_compression=False, show_progress=False)
        session.store_backend.flush_audit_queue()
        assert summary.written == 1, summary
        held = [r for r in _rows(db, "WARNING")
                if "redact() could not redact it" in r[2]]
        assert [r[1] for r in held] == [ESC_UID], _rows(db, "WARNING")
        assert "\x1b" not in held[0][2], held[0][2]
        assert "withheld instance 1.2.826.0.1.668\\x1b[31m: " in held[0][2]
    finally:
        session.close()


def test_a_redaction_error_has_one_period_before_see():
    """X6 §9: a first failure whose detail ends in a period read `.. See`.

    Killing mutation: the period always appended.
    """
    text = str(RedactionError([("1.2.3", "Redaction failed for 1.2.3: it "
                                         "broke.")], 1))
    assert "broke. See the audit log" in text, text
    assert ".. See" not in text


# --- the burned-in text reads ---------------------------------------------------

def _needs_ocr():
    reason = pixel_analysis._ocr_unavailable_reason()  # pylint: disable=protected-access
    if reason is not None:
        pytest.skip(f"Requires the 'ocr' extra and a tesseract binary: {reason}")


def _ocr_config(tmp_path, action="redact"):
    path = tmp_path / "ocr.yaml"
    path.write_text(f"privacy_profile: basic\nburned_in_text:\n"
                    f"  action: {action}\n  scope: all\n", encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("how", ["die", "wedge"])
def test_a_read_that_ends_its_worker_in_redact_is_read_as_unread(
        tmp_path, monkeypatch, how):
    """T14 and T16: `redact()` under `burned_in_text`, and the read of one
    instance kills its worker (or never returns, past the bound twice).
    `redact()` returns; the culprit has the unread row; every other
    instance's record names its own UID (the zip against the entries stays
    aligned); a plain `export()` withholds the culprit through the record
    gate.

    Measured at 9646b338: a bare `BrokenProcessPool`, nothing redacted and
    no row (death); still running at 60 s (wedge). Killing mutation: the
    markers dropped from the stream (the zip pairs every later read with the
    wrong entry).
    """
    _needs_ocr()
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    _cohort(tmp_path, 4)
    db = str(tmp_path / "s.db")
    session = _open(tmp_path, db)
    try:
        session.ingest(str(tmp_path / "in"))
        session.load_config(_ocr_config(tmp_path))
        session.save(sync=True)
        uids = sorted(i.sop_instance_uid for i in _instances(session))
        culprit = uids[1]
        # Each read as the parent pairs it with its instance. The record
        # holds no UID, and the four copies hold the same pixels, so a
        # record cannot say whose read it was: the read's own `entity_uid`
        # (set by the worker from the instance it read) can.
        paired = []
        real_read_of = session_module._read_of  # pylint: disable=protected-access

        lengths = []

        def spying_read_of(reads, instances):
            instances = list(instances)
            outcomes = list(real_read_of(reads, instances))
            lengths.append((len(instances), len(outcomes)))
            paired.extend((inst.sop_instance_uid, out.entity_uid)
                          for inst, out in zip(instances, outcomes))
            return iter(outcomes)

        with monkeypatch.context() as patch:
            _killing(patch, functools.partial(_end_reading, culprit, how))
            patch.setattr(session_module, "_read_of", spying_read_of)
            outcome = _run_bounded(
                lambda: session.redact(show_progress=False), 300)
        assert not outcome["hung"], outcome
        assert "error" not in outcome, outcome.get("error")
        # The first read covers all four, one read per instance, and every
        # read names the instance it is zipped with: the marker kept its
        # place, and no later read moved up into the culprit's.
        assert lengths and lengths[0] == (4, 4), lengths
        assert all(n_in == n_out for n_in, n_out in lengths), lengths
        assert culprit in {inst_uid for inst_uid, _ in paired[:4]}, paired
        assert all(inst_uid == read_uid for inst_uid, read_uid in paired), \
            paired
        session.store_backend.flush_audit_queue()
        unread = [r for r in _rows(db, "WARNING") if r[1] == culprit
                  and r[2].startswith(f"redact() could not read {culprit}")]
        assert len(unread) == 1, _rows(db)
        for inst in _instances(session):
            record = session_module.burned_in_text_record(inst)
            if inst.sop_instance_uid == culprit:
                assert record is None
            else:
                assert record is not None, inst.sop_instance_uid
        summary = session.export(str(tmp_path / "out"), use_compression=False,
                                 show_progress=False)
        assert summary.written == 3
        session.store_backend.flush_audit_queue()
        assert [r for r in _rows(db, "WARNING") if r[1] == culprit
                and "withheld instance" in r[2]]
    finally:
        session.close()
    assert _no_child_left(), multiprocessing.active_children()


def test_a_pre_export_read_that_ends_its_worker_withholds_only_it(
        tmp_path, monkeypatch):
    """T15: `export(check_burned_in=True)` after `anonymize()`, and the
    read of one instance kills its worker. The export returns; the culprit
    is withheld with the pre-export read's "could not read its pixels in
    full" row, and the others are written.

    Measured at 9646b338: a bare `BrokenProcessPool`, nothing written and no
    row. Killing mutation: the read not isolated.
    """
    _needs_ocr()
    _cohort(tmp_path, 4)
    db = str(tmp_path / "s.db")
    session = _open(tmp_path, db)
    try:
        session.ingest(str(tmp_path / "in"))
        session.load_config(_ocr_config(tmp_path, "withhold"))
        session.anonymize()
        culprit = sorted(i.sop_instance_uid for i in _instances(session))[2]
        with monkeypatch.context() as patch:
            _killing(patch, functools.partial(_end_reading, culprit))
            outcome = _run_bounded(lambda: session.export(
                str(tmp_path / "out"), use_compression=False,
                show_progress=False, check_burned_in=True), 300)
        assert not outcome["hung"], outcome
        assert "error" not in outcome, outcome.get("error")
        assert outcome["value"].written == 3
        session.store_backend.flush_audit_queue()
        assert [r for r in _rows(db, "WARNING") if r[1] == culprit
                and "could not read its pixels in full" in r[2]]
    finally:
        session.close()
    assert _no_child_left(), multiprocessing.active_children()


class _Entry:   # pylint: disable=too-few-public-methods
    def __init__(self, uid):
        self.sop_instance_uid = uid


def test_a_marker_maps_to_its_own_entry_and_a_pool_failure_raises():
    """T14b: the reads' mapping. A `_TaskNotDone` in the stream is an unread
    outcome for its own entry; any other exception value (the trailing
    `OSError` `yield_exceptions` hands back for a pool failure) is raised,
    never zipped against the next entry.

    Killing mutation: every `Exception` value mapped to an unread outcome.
    """
    read = session_module._read_of  # pylint: disable=protected-access
    ok = session_module._BurnedInTextRead(  # pylint: disable=protected-access
        entity_uid="1", read=True, failure=None, boxes=())
    marker = parallel._TaskEndedItsWorker(("args",), -9)
    mapped = list(read([ok, marker], [_Entry("1"), _Entry("2")]))
    assert mapped[0] is ok
    assert mapped[1].entity_uid == "2" and mapped[1].read is False
    assert mapped[1].failure and "ended the worker process" in mapped[1].failure
    with pytest.raises(OSError):
        list(read([ok, OSError(24, "Too many open files")],
                  [_Entry("1"), _Entry("2")]))


# --- an OCR-only redaction task (no zone) -------------------------------------

def _fake_ocr_and_end_redacting(uid):
    """Pool initializer: OCR is `FakeTesseract` (it finds the ink), and the
    worker handed `uid`'s redaction task SIGKILLs itself."""
    # pylint: disable=import-outside-toplevel
    import test_redact_blanks_burned_in_text as fake
    pixel_analysis.HAS_OCR = True
    pixel_analysis.pytesseract = fake.FakeTesseract()
    _end_redacting(uid)


def test_an_ocr_only_culprit_is_withheld_by_the_record_gate(tmp_path,
                                                            monkeypatch):
    """T7b: `burned_in_text` with `action: redact` and no rule, so the
    culprit's redaction task blanks OCR boxes only and carries no zone. Its
    task kills its worker: `redact()` returns, the culprit holds the mark,
    and a plain `export()` withholds it through the record gate's "no
    redaction has blanked" row (the mark alone would not: no zone covers
    it), and writes the other image.

    Measured at 9646b338 with the same kill: `RedactionError`. Killing
    mutation: an OCR-only culprit counted as redacted (its record's
    `redaction` written), so the record gate lets it through.
    """
    # pylint: disable=import-outside-toplevel
    import test_redact_blanks_burned_in_text as fake
    monkeypatch.setattr(pixel_analysis, "HAS_OCR", True)
    monkeypatch.setattr(pixel_analysis, "pytesseract", fake.FakeTesseract())
    src = tmp_path / "in"
    src.mkdir()
    fake.write_image(src / "i0.dcm", sop_uid=fake.ONE,
                     ink=[(0, *fake.INK_BOX)])
    fake.write_image(src / "i1.dcm", sop_uid=fake.TWO,
                     ink=[(0, *fake.INK_BOX)])
    config = tmp_path / "ocr.yaml"
    config.write_text("privacy_profile: basic\nburned_in_text:\n"
                      "  action: redact\n  scope: all\n", encoding="utf-8")
    db = str(tmp_path / "s.db")
    session = _open(tmp_path, db)
    try:
        session.ingest(str(src))
        session.load_config(str(config))
        assert session.configuration.rules == []
        session.save(sync=True)
        with monkeypatch.context() as patch:
            _killing(patch, functools.partial(_fake_ocr_and_end_redacting,
                                              fake.ONE))
            outcome = _run_bounded(
                lambda: session.redact(show_progress=False), 240)
        assert not outcome["hung"], outcome
        assert "error" not in outcome, outcome.get("error")
        assert outcome["value"] == 1
        inst = _by_source_uid(session, fake.ONE)
        assert inst.attributes.get(io_handlers.REDACTION_NOT_DONE_ATTR) \
            == "ended its worker"
        summary = session.export(str(tmp_path / "out"), use_compression=False,
                                 show_progress=False)
        session.store_backend.flush_audit_queue()
        assert summary.written == 1
        held = [r for r in _rows(db, "WARNING") if r[1] == fake.ONE
                and "that no redaction has blanked" in r[2]]
        assert len(held) == 1, _rows(db, "WARNING")
        # Not the mark's row: no zone covers the culprit.
        assert not [r for r in _rows(db, "WARNING")
                    if "redact() could not redact it" in r[2]]
    finally:
        session.close()
    assert _no_child_left(), multiprocessing.active_children()


def test_a_pre_export_read_that_never_finishes_withholds_only_it(
        tmp_path, monkeypatch):
    """T16 for `export(check_burned_in=True)`: the pre-export read of one
    image never returns. Past the bound twice, the second time alone, it is
    read as "could not read its pixels in full" and withheld; the others
    are written, and the call returns.

    Measured at 9646b338: still running at 60 s with a bound of 5 s.
    Killing mutation: no `task_timeout` on the pre-export read.
    """
    _needs_ocr()
    monkeypatch.setenv("ISOCENTER_TASK_TIMEOUT", str(BOUND))
    _cohort(tmp_path, 4)
    db = str(tmp_path / "s.db")
    session = _open(tmp_path, db)
    try:
        session.ingest(str(tmp_path / "in"))
        session.load_config(_ocr_config(tmp_path, "withhold"))
        session.anonymize()
        culprit = sorted(i.sop_instance_uid for i in _instances(session))[2]
        with monkeypatch.context() as patch:
            _killing(patch, functools.partial(_end_reading, culprit, "wedge"))
            outcome = _run_bounded(lambda: session.export(
                str(tmp_path / "out"), use_compression=False,
                show_progress=False, check_burned_in=True), 300)
        assert not outcome["hung"], "export() waited for good"
        assert "error" not in outcome, outcome.get("error")
        assert outcome["value"].written == 3
        session.store_backend.flush_audit_queue()
        assert [r for r in _rows(db, "WARNING") if r[1] == culprit
                and "could not read its pixels in full" in r[2]]
    finally:
        session.close()
    assert _no_child_left(), multiprocessing.active_children()
