"""A token of ours that the session's key does not open can be discarded,
so a patient whose key is lost can be locked again (#629).

Before this, a patient whose identity token the key did not open -- the
key lost, or another key enabled -- could not be locked again by any
call: the lock refuses rather than replace a token it cannot read
(#617), and with no key file at the path it refuses for the whole
session (Q8 of #617). The way out was to edit the graph by hand.

`Session.discard_identity_tokens(patient_id)` removes, from that
patient's instances only, every token of ours this key does not open:
a token another key wrote, a token that opens to no record, a token in
the layout releases before 1.0 wrote, and -- with no key file at the
path -- every token of ours (owner rulings Q7, Q8, Q10 on #629). A token
of a later scheme, which this key opens, is kept; a sequence this
library did not write is not ours and is kept. "Ours" is decided by
shape alone (`holds_a_token_of_ours`). Each call that removes anything
writes one WARNING row, counts only (Q9), and the row grades.

**Why this file imports what it does.** `isocenter.session` and
`isocenter.reversibility` are named, so their probe rows are charged;
`PhiStatus` comes from `isocenter.entities`, so that row is too.
"""
import json
import os
import sqlite3

import pytest
from cryptography.fernet import Fernet

from isocenter.entities import DicomItem, PhiStatus
from isocenter.reversibility import ReversibilityService
from isocenter.session import DicomSession

from support.ct_small_files import write_ct

PID_A, PID_B = "PAT-629-A", "PAT-629-B"
NAME_A, NAME_B = "Secret^A", "Secret^B"
TAGS = ["0010,0010", "0010,0020"]
SEQ, CONTENT, SYNTAX = "0400,0500", "0400,0520", "0400,0510"
PAYLOAD_SYNTAX = "1.2.840.10008.1.2"
ACTION = "discard_identity_tokens"


def no_key_refusal(path):
    """The Q8 refusal of #617, which since #629 names the way out."""
    return (f"lock_identities: there is no key file at {path}, and this session "
            "holds an identity token this library wrote, which a key created "
            "here could not open and a lock would replace. Enable reversible "
            "anonymization with the key the identities were locked with, or "
            "remove the tokens no key opens with discard_identity_tokens(); no "
            "key was created, and the token this call would have written is "
            "unchanged.")


def wrong_key_refusal(path):
    """The #617 refusal, which since #629 names the way out."""
    return ("lock_identities: this patient carries an identity token that the "
            f"key at {path} does not decrypt, and this lock would replace it. "
            "Enable reversible anonymization with the key the identity was "
            "locked with, or remove the tokens it does not open with "
            "discard_identity_tokens(); the token this call would have written "
            "is unchanged.")


def row_text(removed, total):
    """The one WARNING row a discard writes: counts only (Q9)."""
    return (f"discard_identity_tokens: removed the identity token from {removed} "
            f"of this patient's {total} instances, because it is not a token "
            "this key opens. The identities those tokens held cannot be "
            "recovered.")


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _instances(session, pid):
    patient = next(p for p in session.store.patients if p.patient_id == pid)
    return [inst for st in patient.studies for se in st.series
            for inst in se.instances]


def _token(instance):
    seq = instance.sequences.get(SEQ)
    if seq is None or not seq.items:
        return None
    return bytes(seq.items[0].attributes[CONTENT])


def _rows(db):
    """The discard's WARNING rows, as (entity_uid, details)."""
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT entity_uid, details FROM audit_log WHERE action_type = ?",
            ("WARNING",)).fetchall()
    return [r for r in rows if r[1].startswith(ACTION)]


def _grade(session, path):
    session.generate_report(str(path))
    report = path.read_text(encoding="utf-8")
    return [g for g in ("PASS", "REVIEW_REQUIRED", "FAIL") if f"**{g}**" in report]


def _embed(session, inst, token):
    session.reversibility_service.embed_identity_token(inst, token)


def _earlier_layout(inst, token):
    """The item every release through 0.9.8 wrote: the token in 0510."""
    item = DicomItem()
    item.set_attr(SYNTAX, token)
    item.set_attr(CONTENT, PAYLOAD_SYNTAX)
    seq = inst.add_sequence(SEQ)
    item._parent = inst
    seq.items[:] = [item]
    inst.mark_modified()


def _foreign(inst, content=b"NOT-OUR-TOKEN-AT-ALL"):
    item = DicomItem()
    item.set_attr(CONTENT, content)
    item.set_attr(SYNTAX, PAYLOAD_SYNTAX)
    seq = inst.add_sequence(SEQ)
    item._parent = inst
    seq.items[:] = [item]
    inst.mark_modified()


def _foreign_token(payload):
    """A token of ours by shape, written under a key nobody here holds."""
    return Fernet(Fernet.generate_key()).encrypt(json.dumps(payload).encode())


def _scheme_token(session, payload):
    """A token of ours under the session's key holding exactly `payload`."""
    session.key_manager.load_or_generate_key()
    session._key_for_locking()
    return session.reversibility_service.engine.encrypt(json.dumps(payload).encode())


@pytest.fixture(name="store")
def _store(tmp_path):
    """A saved store: both patients audited, then locked under `real.key`
    and persisted. Returns (db, real key path)."""
    write_ct(tmp_path / "in" / "a1.dcm", PID_A, "6291", name=NAME_A)
    write_ct(tmp_path / "in" / "a2.dcm", PID_A, "6292", name=NAME_A)
    write_ct(tmp_path / "in" / "b.dcm", PID_B, "6293", name=NAME_B)
    db, real = str(tmp_path / "s.db"), str(tmp_path / "real.key")
    with DicomSession(db) as session:
        session.ingest(str(tmp_path / "in"))
        session.audit()
        session.enable_reversible_anonymization(real)
        session.lock_identities(PID_A, tags_to_lock=TAGS, persist=True)
        session.lock_identities(PID_B, tags_to_lock=TAGS, persist=True)
        session.save(sync=True)
    return db, real


@pytest.fixture(name="bare")
def _bare(tmp_path):
    """An ingested store, nothing locked. Returns the db path."""
    write_ct(tmp_path / "in" / "a1.dcm", PID_A, "6294", name=NAME_A)
    write_ct(tmp_path / "in" / "a2.dcm", PID_A, "6295", name=NAME_A)
    db = str(tmp_path / "bare.db")
    with DicomSession(db) as session:
        session.ingest(str(tmp_path / "in"))
        session.save(sync=True)
    return db


def test_the_method_is_on_the_session():
    """The 29th frozen method (Q6), with one parameter."""
    import inspect
    params = list(inspect.signature(DicomSession.discard_identity_tokens).parameters)
    assert params == ["self", "patient_id"]


def test_under_another_key_the_tokens_are_removed_and_the_patient_locks_again(
        store, tmp_path):
    """The case #629 is for: the key enabled is not the one the tokens were
    locked with. The lock refuses with the sentence that names the way out;
    the discard removes the patient's tokens, returns the count of
    instances, writes one row, and the lock then succeeds. The other
    patient's token is untouched. Kills: a discard that removes nothing;
    a count of contents rather than instances; a walk over every patient."""
    db, _ = store
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))
        token_b = _token(_instances(session, PID_B)[0])
        with pytest.raises(RuntimeError) as caught:
            session.lock_identities(PID_A, tags_to_lock=TAGS)
        assert str(caught.value) == wrong_key_refusal(str(other))
        assert session.discard_identity_tokens(PID_A) == 2
        assert all(SEQ not in inst.sequences for inst in _instances(session, PID_A))
        assert _token(_instances(session, PID_B)[0]) == token_b
        session.lock_identities(PID_A, tags_to_lock=TAGS, persist=True)
        assert session.reversibility_service.recover_original_data(
            _instances(session, PID_A)[0])["0010,0020"] == PID_A
    [(uid, details)] = _rows(db)
    assert details == row_text(2, 2)


def test_the_row_names_no_patient_no_path_and_no_value(store, tmp_path):
    """Q9: counts only. With two tokens removed the row's entity is
    `MULTIPLE`, as the export's rows key a row that speaks for several
    instances (owner ruling of 2026-12-08); its text names no Patient ID,
    no name, no key path, no token. Kills: the first removed instance's
    UID standing for both."""
    db, real = store
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))
        insts = _instances(session, PID_A)
        tokens = [_token(i) for i in insts]
        assert session.discard_identity_tokens(PID_A) == 2
    [(uid, details)] = _rows(db)
    assert uid == "MULTIPLE"
    for secret in (PID_A, NAME_A, str(other), real, "other.key",
                   *(t.decode() for t in tokens)):
        assert secret not in details, details


def test_a_row_for_one_removed_token_names_that_instance(store, tmp_path):
    """With one token removed the row's entity is that instance's SOP
    Instance UID (owner ruling of 2026-12-08). PID_B has one instance.
    Kills: `MULTIPLE` written whatever the count."""
    db, _ = store
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))
        [inst] = _instances(session, PID_B)
        uid = inst.sop_instance_uid
        assert session.discard_identity_tokens(PID_B) == 1
    assert _rows(db) == [(uid, row_text(1, 1))]


def test_under_the_key_that_wrote_them_nothing_is_removed(store, tmp_path):
    """A token this key opens is kept: 0, no row, no revision moved, the
    token unchanged. Kills: a discard of every token of ours."""
    db, real = store
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(real)
        insts = _instances(session, PID_A)
        before = [(_token(i), i._revision) for i in insts]
        assert session.discard_identity_tokens(PID_A) == 0
        assert [(_token(i), i._revision) for i in insts] == before
    assert _rows(db) == []


def test_with_no_key_file_the_tokens_are_removed_and_no_key_is_created(
        store, tmp_path):
    """Q8: the call acts when no key file is at the path, and creates none.
    The session-wide refusal stays while another patient still holds a
    token of ours, and lifts once none does; the first lock after that
    creates the key. Kills: a discard that plans a key
    (`_key_for_planning`), or one that refuses for want of a key file."""
    db, _ = store
    gone = tmp_path / "gone.key"
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(gone))
        with pytest.raises(RuntimeError) as caught:
            session.lock_identities(PID_A, tags_to_lock=TAGS)
        assert str(caught.value) == no_key_refusal(str(gone))
        assert session.discard_identity_tokens(PID_A) == 2
        assert not gone.exists(), "the discard created a key"
        assert session.key_manager._planned_key is None
        with pytest.raises(RuntimeError) as caught:
            session.lock_identities(PID_A, tags_to_lock=TAGS)
        assert str(caught.value) == no_key_refusal(str(gone)), \
            "PID_B's token still stands in the way"
        assert session.discard_identity_tokens(PID_B) == 1
        session.lock_identities(PID_A, tags_to_lock=TAGS, persist=True)
        session.lock_identities(PID_B, tags_to_lock=TAGS, persist=True)
        assert gone.exists()
    assert [d for _, d in _rows(db)] == [row_text(2, 2), row_text(1, 1)]


def test_the_removal_is_stored_and_reads_back_after_a_reopen(store, tmp_path):
    """The removal reaches the store in the call, not at the next save:
    a reopened store holds no `(0400,0500)` and no token stamp on the
    patient's instances (the stamp is #584's re-key evidence)."""
    db, _ = store
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))
        session.discard_identity_tokens(PID_A)
        assert all(i._locked_token is None for i in _instances(session, PID_A))
    with DicomSession(db) as session:
        for inst in _instances(session, PID_A):
            assert SEQ not in inst.sequences
            assert inst._locked_token is None
        assert _token(_instances(session, PID_B)[0]) is not None


def test_the_status_an_instance_carried_is_carried_across_the_removal(store, tmp_path):
    """The token is this library's own write and not PHI: a status current
    before the discard is current after it, in memory and across a reopen,
    as the lock carries it (`embed_identity_token`). Kills: the status
    left stale by the removal's revision."""
    db, _ = store
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))
        before = [i.phi_status for i in _instances(session, PID_A)]
        assert all(s is not PhiStatus.UNSCANNED for s in before)
        session.discard_identity_tokens(PID_A)
        assert [i.phi_status for i in _instances(session, PID_A)] == before
    with DicomSession(db) as session:
        assert [i.phi_status for i in _instances(session, PID_A)] == before


def test_a_token_the_key_does_not_open_is_removed_and_its_sibling_is_kept(
        store, tmp_path):
    """Per token, not per patient: of a patient's two instances, the one
    whose token another key wrote is cleared and the one the key opens is
    kept. Kills: a patient-wide verdict from the first token."""
    db, real = store
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(real)
        kept, lost = _instances(session, PID_A)
        _embed(session, lost, _foreign_token({"0010,0010": NAME_A}))
        token = _token(kept)
        assert session.discard_identity_tokens(PID_A) == 1
        assert _token(kept) == token
        assert SEQ not in lost.sequences
    # The row names the one instance cleared, not the patient's first.
    assert _rows(db) == [(lost.sop_instance_uid, row_text(1, 2))]


def test_a_token_that_opens_to_no_record_is_removed(bare, tmp_path):
    """Q7: a token the key opens to no record holds nothing recoverable and
    blocks the lock (review of #633, P-2), so it is removed."""
    with DicomSession(bare) as session:
        session.enable_reversible_anonymization(str(tmp_path / "k.key"))
        inst = _instances(session, PID_A)[0]
        _embed(session, inst, _scheme_token(session, {"__isocenter_token__": 2}))
        assert session.discard_identity_tokens(PID_A) == 1
        assert SEQ not in inst.sequences


def test_a_token_of_a_later_scheme_is_kept_under_the_key_that_opens_it(bare, tmp_path):
    """Q7: a later release's token, which this key opens, holds a record
    that release can recover, so it stays. Kills: `_TokenOfALaterScheme`
    caught as its base `_TokenHoldsNoRecord`."""
    with DicomSession(bare) as session:
        session.enable_reversible_anonymization(str(tmp_path / "k.key"))
        inst = _instances(session, PID_A)[0]
        token = _scheme_token(session, {"0010,0010": NAME_A, "__isocenter_token__": 3})
        _embed(session, inst, token)
        assert session.discard_identity_tokens(PID_A) == 0
        assert _token(inst) == token
    assert _rows(bare) == []


def test_with_no_key_file_a_later_scheme_token_is_removed_too(bare, tmp_path):
    """Q7 against Q8, pinned as built: with no key file, no token can be
    opened, so a later scheme cannot be told from any other token of ours,
    and every token of ours goes. Confirmed by the owner on X9b's
    hand-back."""
    key = tmp_path / "k.key"
    with DicomSession(bare) as session:
        session.enable_reversible_anonymization(str(key))
        inst = _instances(session, PID_A)[0]
        _embed(session, inst, _scheme_token(session, {"0010,0010": NAME_A,
                                                      "__isocenter_token__": 3}))
        session.save(sync=True)
    os.remove(key)
    with DicomSession(bare) as session:
        session.enable_reversible_anonymization(str(key))
        assert session.discard_identity_tokens(PID_A) == 1
        assert not key.exists()


@pytest.mark.parametrize("key_file", [False, True], ids=["no-key-file", "key-file"])
def test_a_token_in_the_layout_before_1_0_is_removed(bare, tmp_path, key_file):
    """Q7: 1.x reads no token in that layout (owner ruling on #790), and
    the lock refuses rather than overwrite it, so it is removed, under any
    key and without one. With a key file the earlier-layout guard is what
    stands between the sentinel and the key's open, which would raise on
    it (review of X9b, B2): kills the guard deleted."""
    key = tmp_path / "k.key"
    if key_file:
        key.write_bytes(Fernet.generate_key())
    with DicomSession(bare) as session:
        session.enable_reversible_anonymization(str(key))
        inst = _instances(session, PID_A)[0]
        _earlier_layout(inst, _foreign_token({"0010,0010": NAME_A}))
        assert ReversibilityService.holds_an_earlier_layout_token(inst)
        assert session.discard_identity_tokens(PID_A) == 1
        assert SEQ not in inst.sequences


def test_a_sequence_this_library_did_not_write_is_kept(bare, tmp_path):
    """Q10: "ours" is decided by shape. A source file's own Encrypted
    Attributes Sequence holds no token of ours, so the call returns 0,
    writes no row, moves no revision, creates no key and leaves the
    sequence as it was."""
    key = tmp_path / "k.key"
    with DicomSession(bare) as session:
        session.enable_reversible_anonymization(str(key))
        inst = _instances(session, PID_A)[0]
        _foreign(inst)
        revision = inst._revision
        assert session.discard_identity_tokens(PID_A) == 0
        assert inst.sequences[SEQ].items[0].attributes[CONTENT] == b"NOT-OUR-TOKEN-AT-ALL"
        assert inst._revision == revision
        assert not key.exists()
    assert _rows(bare) == []


def test_what_is_removed_is_what_the_shape_test_calls_ours(store, tmp_path):
    """The discard and the lock's key-creation check answer one question:
    after a discard with no key file, no instance of the patient holds a
    token of ours by `holds_a_token_of_ours`."""
    db, _ = store
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(tmp_path / "gone.key"))
        insts = _instances(session, PID_A)
        assert all(ReversibilityService.holds_a_token_of_ours(i) for i in insts)
        session.discard_identity_tokens(PID_A)
        assert not any(ReversibilityService.holds_a_token_of_ours(i) for i in insts)


@pytest.fixture(name="passing")
def _passing(tmp_path):
    """A saved store that grades PASS: audited with the Patient ID kept (so
    the discard can name the patient after the pass), locked under
    `real.key`, then anonymized. Returns (db, real key path)."""
    write_ct(tmp_path / "in" / "a1.dcm", PID_A, "6296", name=NAME_A)
    write_ct(tmp_path / "in" / "a2.dcm", PID_A, "6297", name=NAME_A)
    db, real = str(tmp_path / "pass.db"), str(tmp_path / "real.key")
    with DicomSession(db) as session:
        session.ingest(str(tmp_path / "in"))
        session.configuration.set_phi_tag("0010,0020", "KEEP")
        report = session.audit()
        session.enable_reversible_anonymization(real)
        session.lock_identities(PID_A, tags_to_lock=TAGS, persist=True)
        session.anonymize(report)
        session.save(sync=True)
    return db, real


def test_the_row_grades_and_a_call_that_removes_nothing_does_not(passing, tmp_path):
    """Q9: the row is a WARNING, which grades REVIEW_REQUIRED; a call that
    removes nothing writes no row and leaves the grade as it was. The store
    grades PASS before either call, so only the row can move it (review of
    X9b, B4): kills the row written as INFO."""
    db, real = passing
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(real)
        assert _grade(session, tmp_path / "r0.md") == ["PASS"]
        assert session.discard_identity_tokens(PID_A) == 0
        assert _grade(session, tmp_path / "r1.md") == ["PASS"]
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))
        assert _grade(session, tmp_path / "r2.md") == ["PASS"]
        assert session.discard_identity_tokens(PID_A) == 2
        assert _grade(session, tmp_path / "r3.md") == ["REVIEW_REQUIRED"]
    assert "discard_identity_tokens" in (tmp_path / "r3.md").read_text(encoding="utf-8")


def test_a_failed_background_save_is_raised_before_anything_is_removed(store, tmp_path):
    """#941's shape: a background `save()` that failed and still fails is
    run again by the drain on entry and raises what it raises, before any
    token is removed and with no row. Kills: the drain deleted, which
    removes the tokens and raises nothing."""
    db, _ = store
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))
        [held] = _instances(session, PID_B)
        insts = _instances(session, PID_A)
        tokens = [_token(i) for i in insts]
        try:
            # A value the store refuses every time (#775), saved in the
            # background; the queue's own join, since the drain is under test.
            held.set_attr("0018,1150", {1, 2})
            assert session.save() is None
            session.persistence_manager.queue.join()
            with pytest.raises(TypeError) as raised:
                session.discard_identity_tokens(PID_A)
            assert "holds a set at 0018,1150" in str(raised.value)
            assert [_token(i) for i in insts] == tokens
        finally:
            held.set_attr("0018,1150", 7)
            session.save(sync=True)
    assert _rows(db) == []


@pytest.mark.parametrize("content", [b"", b"not a key"])
def test_a_key_file_that_holds_no_key_raises_and_removes_nothing(store, tmp_path, content):
    """An empty or malformed key file is the load's `ValueError`, raised
    before anything is removed: it is not "no key file". The file appears
    after `enable_reversible_anonymization()`, which refuses it itself."""
    db, _ = store
    bad = tmp_path / "bad.key"
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(bad))
        bad.write_bytes(content)
        tokens = [_token(i) for i in _instances(session, PID_A)]
        with pytest.raises(ValueError):
            session.discard_identity_tokens(PID_A)
        assert [_token(i) for i in _instances(session, PID_A)] == tokens
    assert _rows(db) == []


def test_a_store_write_that_fails_raises_and_writes_no_discard_row(
        store, tmp_path, monkeypatch):
    """The #599 shape: the removal is made in memory first and is not
    rolled back; a store write that fails raises as the store raised it
    (`update_attributes` records its own `ERROR` row), and no discard row
    is written, because the row is written only after the write succeeds.
    The instances stay modified, so a later save stores the removal.
    Kills: the row written before the store write."""
    db, _ = store
    other = tmp_path / "other.key"
    other.write_bytes(Fernet.generate_key())
    with DicomSession(db) as session:
        session.enable_reversible_anonymization(str(other))

        def fails(instances):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(session.store_backend, "update_attributes", fails)
        with pytest.raises(sqlite3.OperationalError):
            session.discard_identity_tokens(PID_A)
        insts = _instances(session, PID_A)
        assert all(SEQ not in i.sequences for i in insts)
        assert all(i.has_unsaved_changes for i in insts)
        assert _rows(db) == []
        monkeypatch.undo()
        session.save(sync=True)
    assert _rows(db) == []
    with DicomSession(db) as session:
        assert all(SEQ not in i.sequences for i in _instances(session, PID_A))


def test_reversibility_must_be_enabled_and_the_patient_must_be_held(bare):
    """The lock's sentence when reversibility is off; recovery's shape of
    sentence for a Patient ID nobody holds, which names no ID."""
    with DicomSession(bare) as session:
        with pytest.raises(RuntimeError) as caught:
            session.discard_identity_tokens(PID_A)
        assert str(caught.value) == ("Reversible anonymization not enabled. "
                                     "Call enable_reversible_anonymization() first.")
        session.enable_reversible_anonymization("k.key")
        with pytest.raises(ValueError) as caught:
            session.discard_identity_tokens("NOBODY-629")
        assert str(caught.value) == ("discard_identity_tokens: no patient in this "
                                     "session holds the Patient ID given")
        assert not os.path.exists("k.key")
