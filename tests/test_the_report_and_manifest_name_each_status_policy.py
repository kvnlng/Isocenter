"""The manifest and the report name the policy each PHI status was recorded
under (#724).

A store scanned and anonymized under one policy and reopened under
another reported that its `REMEDIATION_*` rows ran "under the tag policy
in force", which was false: they ran under the policy the statuses
record. The manifest named no policy at all, so a reader of it could not
tell a cohort cleared under the floor from one cleared under `none`.

Owner rulings Q3/Q4 of 2026-12-15:

- each manifest item carries `phi_policy` and `phi_policy_base`, from the
  one policy the instance's patient, study and own status share, else
  `null` (the `(0012,0063)` marker's agreement rule, without its status
  and accepted conditions);
- section 5 gains a "PHI Status Policies" bullet after the PHI Scan
  bullet, counting current statuses per recorded policy and naming the
  policy in force;
- the Metadata Remediation bullet no longer says "under the tag policy in
  force".
"""
import json
import re

import pytest

from isocenter.entities import PhiStatus, ScanPolicy
from isocenter.manifest import ManifestItem
from isocenter.session import DicomSession as Session

from support.ct_small_files import write_ct

FLOOR_BASE = "floor over basic@2026c"


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _manifest(session, tmp_path, name="m.json"):
    path = tmp_path / name
    session.generate_manifest(str(path), format="json")
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def _report(session, tmp_path, name="r.md"):
    path = tmp_path / name
    session.generate_report(str(path))
    return path.read_text(encoding="utf-8")


def _section5(text):
    return text.split("## 5. Validation & Verification", 1)[1]


def _policy_line(text):
    [line] = [l for l in _section5(text).splitlines()
              if l.startswith("*   **PHI Status Policies:**")]
    return line


def _only(session):
    patient = session.store.patients[0]
    study = patient.studies[0]
    return patient, study, study.series[0].instances[0]


def _passed(tmp_path):
    """One CT, audited and anonymized under the floor, saved."""
    write_ct(tmp_path / "in" / "a.dcm", "PAT-724", "724")
    session = Session(str(tmp_path / "s.db"))
    session.ingest(str(tmp_path / "in"))
    session.anonymize(session.audit())
    session.save(sync=True)
    return session


def test_a_manifest_item_names_the_policy_its_three_statuses_share(tmp_path):
    with _passed(tmp_path) as session:
        _p, _s, instance = _only(session)
        [item] = _manifest(session, tmp_path)
        fingerprint = instance.phi_status_policy.fingerprint
    assert re.fullmatch(r"v1:[0-9a-f]{64}", item["phi_policy"]), item
    assert item["phi_policy"] == fingerprint
    assert item["phi_policy_base"] == FLOOR_BASE
    assert item["anonymized"] is True


def test_an_unscanned_instance_names_no_policy(tmp_path):
    """An ingest after the pass: its instance holds no status, so the
    triple shares none, and both keys are `null`."""
    with _passed(tmp_path) as session:
        write_ct(tmp_path / "late" / "b.dcm", "PAT-724-B", "7241")
        session.ingest(str(tmp_path / "late"))
        items = _manifest(session, tmp_path)
    by_patient = {item["patient_id"]: item for item in items}
    late = by_patient["PAT-724-B"]
    assert late["phi_policy"] is None and late["phi_policy_base"] is None
    others = [item for item in items if item is not late]
    assert [item["phi_policy_base"] for item in others] == [FLOOR_BASE]


def test_a_triple_under_two_policies_names_none(tmp_path):
    """The patient's status recorded under another policy: the three do
    not share one, so neither key names either. Killing mutation: the
    instance's policy alone."""
    with _passed(tmp_path) as session:
        patient, _s, _i = _only(session)
        patient.record_phi_status(PhiStatus.REMEDIATED,
                                  ScanPolicy("v1:" + "0" * 64, "x"))
        [item] = _manifest(session, tmp_path)
    assert item["phi_policy"] is None and item["phi_policy_base"] is None


def test_a_study_under_another_policy_names_none(tmp_path):
    """The study is read too, not only the patient and the instance."""
    with _passed(tmp_path) as session:
        _p, study, _i = _only(session)
        study.record_phi_status(PhiStatus.REMEDIATED,
                                ScanPolicy("v1:" + "1" * 64, "y"))
        [item] = _manifest(session, tmp_path)
    assert item["phi_policy"] is None and item["phi_policy_base"] is None


def test_the_html_manifest_shows_both(tmp_path):
    with _passed(tmp_path) as session:
        _p, _s, instance = _only(session)
        path = tmp_path / "m.html"
        session.generate_manifest(str(path), format="html")
        fingerprint = instance.phi_status_policy.fingerprint
    html = path.read_text(encoding="utf-8")
    assert "<th>PHI Policy Base</th>" in html
    assert "<th>PHI Policy</th>" in html
    assert f"<td>{FLOOR_BASE}</td>" in html
    assert f"<td>{fingerprint}</td>" in html


def test_a_manifest_item_built_by_hand_names_no_policy():
    """Guard: the two keys default to None, so a caller's item keeps its
    meaning."""
    item = ManifestItem("P", "1.2", "1.2.3", "1.2.3.4")
    assert item.phi_policy is None and item.phi_policy_base is None


def test_a_reopened_report_counts_the_statuses_by_their_recorded_policy(
        tmp_path):
    """The #724 shape: scanned under the floor, reopened under `none`.
    The bullet names the floor, with its counts, and the policy in force,
    and sits after the PHI Scan bullet and before the Pixel Scan one."""
    with _passed(tmp_path) as session:
        recorded = _only(session)[2].phi_status_policy.fingerprint
    config = tmp_path / "none.yaml"
    config.write_text("privacy_profile: none\n", encoding="utf-8")
    with Session(str(tmp_path / "s.db")) as session:
        session.load_config(str(config))
        in_force = session.configuration._scan_policy()  # pylint: disable=protected-access
        session.export(str(tmp_path / "out"), use_compression=False,
                       show_progress=False)
        text = _report(session, tmp_path)
    line = _policy_line(text)
    assert line == (
        f"*   **PHI Status Policies:** statuses current at this report were "
        f"recorded under 1 policy: {FLOOR_BASE} ({recorded[:15]}), "
        f"1 patient(s), 1 study(ies), 1 instance(s). The policy in force is "
        f"none ({in_force.fingerprint[:15]}).")
    section = _section5(text)
    assert (section.index("**PHI Scan")
            < section.index("**PHI Status Policies:**")
            < section.index("**Pixel Scan"))


def test_a_report_with_two_policies_names_each_most_instances_first(
        tmp_path):
    with _passed(tmp_path) as session:
        recorded = _only(session)[2].phi_status_policy
        write_ct(tmp_path / "late" / "b.dcm", "PAT-724-B", "7242")
        write_ct(tmp_path / "late" / "c.dcm", "PAT-724-C", "7243")
        session.ingest(str(tmp_path / "late"))
        other = ScanPolicy("v1:" + "f" * 64, "<other>")
        for patient in session.store.patients[1:]:
            for entity in [patient, *patient.studies,
                           *patient.studies[0].series[0].instances]:
                entity.record_phi_status(PhiStatus.CLEARED, other)
        line = _policy_line(_report(session, tmp_path))
    assert line.startswith(
        "*   **PHI Status Policies:** statuses current at this report were "
        "recorded under 2 policies: &lt;other&gt; (v1:ffffffffffff), "
        "2 patient(s), 2 study(ies), 2 instance(s); "
        f"{FLOOR_BASE} ({recorded.fingerprint[:15]}), 1 patient(s), "
        "1 study(ies), 1 instance(s). The policy in force is "), line


def test_a_report_with_no_current_status_says_so(tmp_path):
    write_ct(tmp_path / "in" / "a.dcm", "PAT-724", "724")
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(str(tmp_path / "in"))
        line = _policy_line(_report(session, tmp_path))
    assert line.startswith(
        "*   **PHI Status Policies:** no PHI status is current on any "
        "patient, study or instance. The policy in force is "
        f"{FLOOR_BASE} (v1:"), line


def test_the_metadata_line_does_not_claim_the_policy_in_force(tmp_path):
    with _passed(tmp_path) as session:
        text = _report(session, tmp_path)
    assert "under the tag policy in force" not in text
    [line] = [l for l in _section5(text).splitlines()
              if l.startswith("*   **Metadata Remediation:**")]
    assert "PHI Status Policies" in line, line
