"""A merge of patients sharing a Patient ID leaves the status a pass
recorded on a member behind, as an edit leaves it, rather than erasing it
(#1074).

When one member had never been scanned, the merge took the least-assured
*reading* of the group, UNSCANNED with no policy, and recorded it over the
survivor's REMEDIATED: the record was gone. The store wrote
`phi_status = 'unscanned'` with no `phi_status_edited`, a reopened session
read raw None, and grade condition 9 said "no PHI status is recorded on
it, by a scan or by a pass" of a patient a pass had stamped (measured on
`main` at 43f0b887, 3.12.14 and 3.14.7t, `X9/arch/p1/probe_c.*.log`).

Now the survivor is left the least-assured status *recorded* on any member,
under that member's policy, and then moved off its revision, as
`Session._keep_stale` and hydration's `_restore_statuses` leave a status an
edit made stale: it reads UNSCANNED, condition 8 counts it, and the store
keeps the status in `phi_status_edited`. Either member order: the revision
1 design left a never-scanned survivor at raw None while the stamped record
went away with the dropped member (`X9/arch/r2/probe_1074m.*.log`), so the
mirror order is pinned too.

Not changed: a group no member of which holds a recorded status (nothing
is left behind, and the survivor's revision does not move), and a group
whose least-assured member *reads* IDENTIFIED, REMEDIATED or CLEARED (that
status is recorded outright, under that member's policy, as before).

The group is built by a hand edit of a Patient ID, as the issue's
reproducer is: no public path reaches it (`X9/arch/p1/probe_e.*.log`).

**Why this file imports what it does.** `PhiStatus` is from
`isocenter.entities`, so this file is in that module's `TARGETS` row;
`DicomSession` charges the `session` row. `store.py` has no row.
"""
import re
import sqlite3

import pytest

from isocenter.entities import PhiStatus
from isocenter.session import DicomSession

from support.ct_small_files import write_ct


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _write(tmp_path):
    write_ct(tmp_path / "a" / "a.dcm", "MRN-1074-A", "10741",
             name="Abernathy^Quill", accession="ACC-1074-A")
    write_ct(tmp_path / "b" / "b.dcm", "MRN-1074-B", "10742",
             name="Brightwater^Odile", accession="ACC-1074-B")


def _group(tmp_path, session, mirror=False):
    """A passed and saved, B ingested after it and never scanned, then B
    given A's Patient ID by hand. `mirror` puts B first, so the survivor
    is the member never scanned."""
    _write(tmp_path)
    session.ingest(str(tmp_path / "a"))
    report = session.audit()
    session.anonymize(report)
    session.save(sync=True)
    session.ingest(str(tmp_path / "b"))
    first, second = session.store.patients
    assert first._phi_status is PhiStatus.REMEDIATED
    assert second._phi_status is None
    policy = first.phi_status_policy
    assert policy is not None
    if mirror:
        session.store.patients[:] = [second, first]
    second.patient_id = first.patient_id
    return report, policy


def _reasons(session, path):
    session.generate_report(str(path))
    text = path.read_text(encoding="utf-8")
    basis = text.split("## 5. Validation & Verification", 1)[1].split(
        "*   **Metadata Remediation:**", 1)[0]
    return re.findall(r"^    \*   (.*)$", basis, flags=re.M)


def _counts(reasons, marker):
    [line] = [r for r in reasons if marker in r]
    return re.search(r"\(patients (\d+), studies (\d+), instances (\d+)\)",
                     line).groups()


def _row(db):
    with sqlite3.connect(str(db)) as conn:
        return conn.execute(
            "SELECT phi_status, phi_status_edited FROM patients").fetchall()


@pytest.mark.parametrize("mirror", [False, True], ids=["issue_order", "mirror_order"])
def test_the_merge_leaves_the_passs_status_behind(tmp_path, mirror):
    """The issue's shape, merged directly, in either member order. The
    survivor reads UNSCANNED with no policy, and holds REMEDIATED under
    the pass's policy as the status left behind. Saved, its row carries
    `phi_status_edited = 'remediated'`. The Grade Basis names the patient
    under condition 8, and condition 9 no longer counts it, live and
    after a reopen. Red before the fix: raw UNSCANNED (issue order) or
    raw None (mirror order), the row `('unscanned', None)`, and
    `patients 1` under condition 9."""
    db = tmp_path / "s.db"
    session = DicomSession(str(db))
    try:
        _, policy = _group(tmp_path, session, mirror=mirror)
        session.store._merge_patients_sharing_an_id()
        [survivor] = session.store.patients
        assert survivor.phi_status is PhiStatus.UNSCANNED
        assert survivor.phi_status_policy is None
        assert survivor._phi_status is PhiStatus.REMEDIATED
        assert survivor._phi_status_policy == policy
        live = _reasons(session, tmp_path / "live.md")
        session.save(sync=True)
    finally:
        session.close()
    assert _row(db) == [("unscanned", "remediated")]
    assert _counts(live, "edited after the last PHI scan") == ("1", "0", "0")
    assert _counts(live, "never scanned") == ("0", "1", "1")
    with DicomSession(str(db)) as session:
        [survivor] = session.store.patients
        assert survivor._phi_status is PhiStatus.REMEDIATED
        assert survivor.phi_status is PhiStatus.UNSCANNED
        reopened = _reasons(session, tmp_path / "reopened.md")
    assert _counts(reopened, "edited after the last PHI scan") == ("1", "0", "0")
    assert _counts(reopened, "never scanned") == ("0", "1", "1")


def test_the_end_of_pass_merge_leaves_it_behind_too(tmp_path):
    """The same group merged by `anonymize(report)`'s end-of-pass merge,
    the issue's own reproducer (the kept report handed in again). Red
    before the fix: raw UNSCANNED."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        report, policy = _group(tmp_path, session)
        session.anonymize(report)
        [survivor] = session.store.patients
        assert survivor.phi_status is PhiStatus.UNSCANNED
        assert survivor._phi_status is PhiStatus.REMEDIATED
        assert survivor._phi_status_policy == policy
        session.save(sync=True)
    assert _row(tmp_path / "s.db") == [("unscanned", "remediated")]


def test_a_group_with_no_recorded_status_is_left_as_it_is(tmp_path):
    """Neither member was ever scanned: nothing is left behind, the
    survivor stays raw None, and its revision does not move. Kills a
    `mark_modified()` reached without a recorded status."""
    _write(tmp_path)
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "a"))
        session.ingest(str(tmp_path / "b"))
        first, second = session.store.patients
        second.patient_id = first.patient_id
        revision = first._revision
        session.store._merge_patients_sharing_an_id()
        [survivor] = session.store.patients
        assert survivor is first
        assert survivor._phi_status is None
        assert survivor._revision == revision


def test_a_survivor_already_left_stale_is_not_touched(tmp_path):
    """The survivor already holds the pass's status as one an edit left
    behind; its partner was never scanned. It already is what the merge
    would leave, so its revision does not move. Kills the re-record of a
    status the survivor already holds stale."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        _, policy = _group(tmp_path, session)
        survivor = session.store.patients[0]
        survivor.mark_modified()
        assert survivor.phi_status is PhiStatus.UNSCANNED
        revision = survivor._revision
        session.store._merge_patients_sharing_an_id()
        assert session.store.patients == [survivor]
        assert survivor._revision == revision
        assert (survivor._phi_status, survivor._phi_status_policy) == (
            PhiStatus.REMEDIATED, policy)


def test_the_least_assured_recorded_status_is_the_one_left(tmp_path):
    """The survivor CLEARED and current, its partner REMEDIATED under the
    pass's policy and left stale by an edit, so the group reads UNSCANNED:
    the survivor is left REMEDIATED under the pass's policy, the less
    assured of the two records. Kills "the survivor keeps its own" and a
    pick among the readings rather than the records."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        _, policy = _group(tmp_path, session)
        survivor, member = session.store.patients
        member.record_phi_status(PhiStatus.REMEDIATED, policy=policy)
        member.mark_modified()
        survivor.record_phi_status(PhiStatus.CLEARED, policy=None)
        session.store._merge_patients_sharing_an_id()
        assert session.store.patients == [survivor]
        assert survivor.phi_status is PhiStatus.UNSCANNED
        assert (survivor._phi_status, survivor._phi_status_policy) == (
            PhiStatus.REMEDIATED, policy)


def test_the_least_assured_record_is_left_when_it_comes_first(tmp_path):
    """The reverse order of the test above: the survivor, first in the
    group, holds REMEDIATED under the pass's policy left stale by an edit,
    and the member after it holds CLEARED. The survivor is left REMEDIATED
    and saved with `phi_status_edited = 'remediated'`. Kills a pick by
    list position (`recorded[-1]`) in place of the max by rank, which the
    test above cannot see because its rank agrees with its order."""
    db = tmp_path / "s.db"
    with DicomSession(str(db)) as session:
        _, policy = _group(tmp_path, session)
        survivor, member = session.store.patients
        survivor.mark_modified()
        member.record_phi_status(PhiStatus.CLEARED, policy=policy)
        session.store._merge_patients_sharing_an_id()
        assert session.store.patients == [survivor]
        assert survivor.phi_status is PhiStatus.UNSCANNED
        assert (survivor._phi_status, survivor._phi_status_policy) == (
            PhiStatus.REMEDIATED, policy)
        session.save(sync=True)
    assert _row(db) == [("unscanned", "remediated")]


def test_an_identified_member_still_wins(tmp_path):
    """A member reading IDENTIFIED: the survivor records IDENTIFIED under
    that member's policy, current, as before. Guards the arm this fix
    leaves alone."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        _, policy = _group(tmp_path, session)
        survivor, member = session.store.patients
        member.record_phi_status(PhiStatus.IDENTIFIED, policy=policy)
        session.store._merge_patients_sharing_an_id()
        assert session.store.patients == [survivor]
        assert survivor.phi_status is PhiStatus.IDENTIFIED
        assert survivor.phi_status_policy == policy
