"""A configuration may name PS3.15 Annex E options, and an export names
the ones it applied in De-identification Method Code Sequence
`(0012,0064)` (#1135, CONFIG_VERSION 2.1; X13b-1).

Measured at a1173460 (the X13 brief, premise 1135-1, and the X13b v2
brief): nothing wrote `(0012,0064)`; a source's own items were exported
as found; there was no `profile_options` key, so a file naming one was
refused as an unknown top-level key.

The owner's rulings (X13 of 2026-12-14 and X13b v2 of 2026-12-16):

- **Q4 A (v2).** Four options now: Retain Longitudinal Temporal
  Information Full Dates, Retain Patient Characteristics, Retain Device
  Identity, Clean Descriptors. Clean Structured Content is X13b-2
  (`tests/test_sr_clean.py`); Modified Dates is deferred (#1255).
- **Q1 A (v2).** A code is written only if every cell of its column is
  honoured: K by KEEP; C by a clean (SCRUB with Q7's kinds on text), or
  by `basic@2026c`'s rule where the option's own section allows removal
  (E.3.5; E.3.8 for AE titles). A rule in force that differs from any
  cell withdraws that option's code; codes go only on a file remediated
  under exactly the policy in force.
- **Q2 A (v2), reversing Q9 A.** With `113106` written, `(0028,0303)` is
  `UNMODIFIED` (E.3.6).
- **Q6 A.** Options over an external profile are refused.
- **Q7 A.** Clean Descriptors' clean is SCRUB with names, dates, ids,
  phones and addresses.
- **Q8 B.** `113100` is never written.
- **Q10 A.** A source's `(0012,0064)` items are replaced when codes are
  written, and pass through when none are.
"""
import collections
import logging
from pathlib import Path

import pydicom
import pytest
import yaml
from pydicom.dataelem import DataElement

from isocenter import annex_e_options, config_manager
from isocenter.config_manager import ConfigLoader, claimed_profile_options
from isocenter.configuration import IsocenterConfiguration
from isocenter.profiles import BASIC_PROFILE
from isocenter.session import DicomSession

from support.annex_e_options import (KINDS, OFFERED, REMOVAL_ALLOWED, codes,
                                     derive, is_text, load_options,
                                     render_literal)
from support.annex_e import load_table
from test_an_export_says_how_it_was_de_identified import (
    _config, _markers, _source, _written)

ALL = ["clean_descriptors", "retain_long_full_dates",
       "retain_patient_characteristics", "retain_device_identity"]
CODES = 0x00120064
TEMPORAL = 0x00280303


@pytest.fixture(autouse=True)
def _threads_by_default(monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _run(tmp_path, body, name="s", source=None, between=None):
    """ingest, load_config(body), audit, anonymize, export: the file."""
    source = source or _source(tmp_path / f"{name}_in")
    out = tmp_path / f"{name}_out"
    with DicomSession(str(tmp_path / f"{name}.db")) as session:
        session.ingest(source)
        session.load_config(_config(tmp_path, f"{name}.yaml", **body))
        if between is not None:
            between(session)
        session.anonymize(session.audit())
        session.export(str(out), use_compression=False, show_progress=False)
    return _written(out)


def _codes(ds):
    element = ds.get(CODES)
    if element is None:
        return None
    return [(i.CodeValue, i.CodingSchemeDesignator, i.CodeMeaning)
            for i in element.value]


def _expected(*names):
    """The items the CID fixture says each option writes, in code order."""
    table = codes()
    return sorted((table[n][0], "DCM", table[n][1]) for n in names)


# -- the table ---------------------------------------------------------------

def test_the_honour_map_is_the_derivation_of_the_vendored_columns():
    """The literal equals the fixture's derivation, cell for cell. Kills
    a cell dropped from the literal, an action edited by hand, and a K
    mapped to anything but KEEP."""
    assert annex_e_options.HONOUR == derive()
    assert tuple(annex_e_options.HONOUR) == OFFERED


def test_every_cell_of_each_offered_column_has_an_allowed_action():
    """Q1 A: K is KEEP and only KEEP; C is SCRUB with Q7's kinds on text,
    or basic@2026c's rule in the two sections that allow removal; no other
    cell. Every non-blank cell has a rule."""
    vrs = {row["key"]: row["vr"] for row in load_table()["rows"]}
    counts = {}
    for row in load_options()["rows"]:
        for option in OFFERED:
            code = row[option]
            rule = annex_e_options.HONOUR[option].get(row["key"])
            if not code:
                assert rule is None, (option, row["key"])
                continue
            assert rule is not None, (option, row["key"])
            if code == "K":
                kind = "KEEP"
                assert rule["action"] == "KEEP"
            elif rule["action"] == "CLEAN":
                # Clean Structured Content's own clean, the content-item
                # walk (#1139), and on that option's cells only.
                kind = "CLEAN"
                assert option == "clean_structured_content"
                assert rule == {"action": "CLEAN", "name": row["name"]}
            elif rule["action"] == "SCRUB":
                kind = "SCRUB"
                assert is_text(row, vrs[row["key"]])
                assert rule["target"] == KINDS
            else:
                kind = "basic"
                assert option in REMOVAL_ALLOWED, (option, row["key"])
                assert rule == BASIC_PROFILE[row["key"]]
            counts.setdefault(option, collections.Counter())[kind] += 1
    # Counted from the derivation and checked by hand against the 2026c
    # page's columns and pydicom 3.0.2's VRs (X13b-1).
    assert counts == {
        "clean_structured_content": {"CLEAN": 4},
        "retain_long_full_dates": {"KEEP": 169},
        "retain_patient_characteristics": {"KEEP": 14, "SCRUB": 5},
        "retain_device_identity": {"KEEP": 48, "basic": 11},
        "clean_descriptors": {"SCRUB": 128, "basic": 12},
    }


def test_the_literal_renders_from_the_derivation():
    """The `HONOUR` block of the module is `render_literal()`'s text."""
    source = Path(annex_e_options.__file__).read_text(encoding="utf-8")
    assert render_literal() in source


def test_the_option_codes_are_the_cid_7050_rows():
    """Each offered option's code and meaning are read from the vendored
    CID 7050 fixture, and none is 113100 (Q8 B)."""
    assert {name: annex_e_options.OPTIONS[name] for name in OFFERED} == codes()
    every = {row[0] for row in annex_e_options.OPTIONS.values()}
    every |= set(annex_e_options.NOT_OFFERED.values())
    assert "113100" not in every
    assert sorted(every) == [str(code) for code in range(113101, 113113)]
    assert annex_e_options.CODING_SCHEME == "DCM"


# -- loading -------------------------------------------------------------------

def test_an_option_resolves_into_phi_tags_and_moves_the_fingerprint(tmp_path):
    """Q15 A: the options resolve into `phi_tags`, which the v1
    fingerprint hashes; the file's own rule still wins over an option."""
    plain = ConfigLoader.load_unified_config(
        _config(tmp_path, "a.yaml", privacy_profile="basic"))[0]
    tags = ConfigLoader.load_unified_config(_config(
        tmp_path, "b.yaml", privacy_profile="basic",
        profile_options=["retain_patient_characteristics"],
        phi_tags={"0010,1030": {"action": "REMOVE"}}))[0]
    assert plain["0010,1010"]["action"] == "REMOVE"
    assert tags["0010,1010"]["action"] == "KEEP"
    assert tags["0010,2110"] == {"action": "SCRUB", "target": KINDS,
                                 "name": "Allergies"}
    assert tags["0010,1030"]["action"] == "REMOVE", "the file's rule wins"
    one = IsocenterConfiguration(phi_tags=plain)._scan_policy().fingerprint
    two = IsocenterConfiguration(phi_tags=tags)._scan_policy().fingerprint
    assert one != two


def test_options_apply_over_the_floor_too(tmp_path):
    """A file with no profile line is the floor, and options apply over
    it: Study Date's JITTER becomes the option's KEEP."""
    tags = ConfigLoader.load_unified_config(_config(
        tmp_path, "f.yaml", profile_options=["retain_long_full_dates"]))[0]
    assert tags["0008,0020"]["action"] == "KEEP"
    assert claimed_profile_options(tags, ["retain_long_full_dates"])[0] == (
        "retain_long_full_dates",)


@pytest.mark.parametrize("body, said", [
    ({"profile_options": "clean_descriptors"}, "must be a list"),
    ({"profile_options": [1]}, "each option is a name"),
    ({"profile_options": ["clean_desc"]}, "did you mean 'clean_descriptors'"),
    ({"profile_options": ["retain_uids"]},
     "a PS3.15 option this version does not apply (DCM 113110)"),
    ({"profile_options": ["retain_long_modified_dates"]},
     "a PS3.15 option this version does not apply (DCM 113107)"),
    ({"profile_options": ["clean_graphics"]},
     "a PS3.15 option this version does not apply (DCM 113103)"),
    ({"profile_options": ["clean_descriptors", "clean_descriptors"]}, "twice"),
    ({"privacy_profile": "none", "profile_options": ["clean_descriptors"]},
     "'privacy_profile: none' names none"),
    ({"privacy_profile": "basic", "profile_options": ["retain_long_full_dates"],
      "date_jitter": {"min_days": -10, "max_days": -1}},
     "the range would shift nothing the option names"),
])
def test_a_configuration_the_options_cannot_apply_to_is_refused(tmp_path, body, said):
    with pytest.raises(ValueError, match="profile_options") as raised:
        ConfigLoader.load_unified_config(_config(tmp_path, "c.yaml", **body))
    assert said in str(raised.value)


def test_full_dates_with_the_default_range_written_out_loads(tmp_path):
    ConfigLoader.load_unified_config(_config(
        tmp_path, "c.yaml", profile_options=["retain_long_full_dates"],
        date_jitter={"min_days": -365, "max_days": -1}))


def test_options_over_an_external_profile_are_refused(tmp_path):
    """Q6 A: an external profile's rows are not Table E.1-1's."""
    external = tmp_path / "mine.yaml"
    external.write_text("phi_tags:\n  0010,0010: {action: REMOVE}\n",
                        encoding="utf-8")
    with pytest.raises(ValueError, match="an external file"):
        ConfigLoader.load_unified_config(_config(
            tmp_path, "c.yaml", privacy_profile=str(external),
            profile_options=["clean_descriptors"]))


def test_an_options_scrub_on_a_tag_pydicom_does_not_know_loads_only_as_written(tmp_path):
    """The option's SCRUB on `0010,0042` (UT in PS3.6; pydicom 3.0.2 has no
    entry) loads; a user's SCRUB with any other target there is still
    refused for having no VR."""
    ConfigLoader.load_unified_config(_config(
        tmp_path, "a.yaml", privacy_profile="basic",
        phi_tags={"0010,0042": {"action": "SCRUB", "target": list(reversed(KINDS))}}))
    with pytest.raises(ValueError, match="not in the dictionary"):
        ConfigLoader.load_unified_config(_config(
            tmp_path, "b.yaml", privacy_profile="basic",
            phi_tags={"0010,0042": {"action": "SCRUB", "target": ["names"]}}))
    with pytest.raises(ValueError, match="not in the dictionary"):
        ConfigLoader.load_unified_config(_config(
            tmp_path, "c.yaml", privacy_profile="basic",
            phi_tags={"0010,0043": {"action": "SCRUB", "target": KINDS}}))


def test_a_rule_that_differs_on_one_cell_withdraws_only_that_code_at_load(
        tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        ConfigLoader.load_unified_config(_config(
            tmp_path, "c.yaml", privacy_profile="basic", profile_options=ALL,
            phi_tags={"0010,1010": {"action": "REMOVE"}}))
    said = [r.getMessage() for r in caplog.records if "profile_options" in r.getMessage()]
    assert len(said) == 1
    assert "retain_patient_characteristics" in said[0] and "0010,1010" in said[0]
    assert "113108" in said[0]


# -- the stamp ------------------------------------------------------------------

def test_applied_options_are_stamped_in_0064_in_code_order(tmp_path):
    """Each item holds the code, `DCM` and the Code Meaning, read from the
    CID fixture, in code order whatever order the file names them in."""
    ds = _run(tmp_path, {"privacy_profile": "basic",
                         "profile_options": list(reversed(ALL))})
    assert _codes(ds) == _expected(*ALL)
    assert ds[CODES].VR == "SQ"
    assert _markers(ds)["removed"] == "YES"


def test_113100_is_never_written(tmp_path):
    """Q8 B, and Q10 A: a source's own 113100 item is replaced by the
    option codes."""
    ds = _run(tmp_path, {"privacy_profile": "basic",
                         "profile_options": ["clean_descriptors"]},
              source=_source(tmp_path / "prior", prior=True))
    assert _codes(ds) == _expected("clean_descriptors")


def test_no_option_writes_no_0064_and_a_sources_items_pass_through(tmp_path):
    """A pin of today's output, and Q10 A's second half."""
    assert _codes(_run(tmp_path, {"privacy_profile": "basic"}, name="a")) is None
    ds = _run(tmp_path, {"privacy_profile": "basic"}, name="b",
              source=_source(tmp_path / "prior", prior=True))
    assert _codes(ds) == [("113100", "DCM",
                           "Basic Application Confidentiality Profile")]


@pytest.mark.parametrize("rule, withdrawn", [
    ({"0010,1010": {"action": "REMOVE"}}, "retain_patient_characteristics"),
    ({"0008,1030": {"action": "SCRUB", "target": ["names"]}}, "clean_descriptors"),
    ({"0018,1000": {"action": "REPLACE"}}, "retain_device_identity"),
    ({"0008,0020": {"action": "JITTER"}}, "retain_long_full_dates"),
])
def test_a_rule_that_differs_on_one_cell_withdraws_only_that_code(
        tmp_path, rule, withdrawn):
    """Q1 A: a rule more protective than the option withdraws it too."""
    ds = _run(tmp_path, {"privacy_profile": "basic", "profile_options": ALL,
                         "phi_tags": rule})
    assert _codes(ds) == _expected(*(n for n in ALL if n != withdrawn))


def test_a_rule_on_0064_suppresses_the_stamp(tmp_path):
    ds = _run(tmp_path, {"privacy_profile": "basic", "profile_options": ALL,
                         "phi_tags": {"0012,0064": {"action": "KEEP"}}},
              source=_source(tmp_path / "prior", prior=True))
    assert _codes(ds) == [("113100", "DCM",
                           "Basic Application Confidentiality Profile")]


def test_no_0064_on_a_file_remediated_under_an_earlier_policy_in_the_session(tmp_path):
    """The accepted set holds every policy this session audited under; the
    codes need the policy in force exactly. Kills `in accepted` for
    `== in force`."""
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in"))
        session.load_config(_config(tmp_path, "a.yaml", privacy_profile="basic"))
        session.anonymize(session.audit())
        session.load_config(_config(tmp_path, "b.yaml", privacy_profile="basic",
                                    profile_options=["clean_descriptors"]))
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert _markers(ds)["removed"] == "YES", "setup: the earlier policy is accepted"
    assert _codes(ds) is None


def test_an_option_finding_left_open_leaves_no_codes_on_that_file(tmp_path):
    """A SCRUB finding not handed in leaves the instance IDENTIFIED, so the
    file carries no marker and no code."""
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in", edit=lambda ds: setattr(
            ds, "StudyDescription", "CT chest Dr Smith 4826153907")))
        session.load_config(_config(tmp_path, "c.yaml", privacy_profile="basic",
                                    profile_options=["clean_descriptors"]))
        report = session.audit()
        left = [f for f in report.findings if f.tag == "0008,1030"]
        assert left, "setup: the option's SCRUB raised a finding"
        session.anonymize([f for f in report.findings if f not in left])
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert _codes(ds) is None and _markers(ds)["removed"] is None


def test_clean_descriptors_scrubs_a_description_it_used_to_empty(tmp_path):
    ds = _run(tmp_path, {"privacy_profile": "basic",
                         "profile_options": ["clean_descriptors"]},
              source=_source(tmp_path / "in", edit=lambda ds: setattr(
                  ds, "StudyDescription", "CT chest 2024-01-15")))
    assert ds.StudyDescription == "CT chest"


def test_full_dates_keeps_every_column_date_and_writes_unmodified(tmp_path):
    """Q2 A: with 113106 written, `(0028,0303)` is UNMODIFIED, over a
    source's REMOVED too; and the dates the column names are as found."""
    def edit(ds):
        ds.LongitudinalTemporalInformationModified = "REMOVED"
        ds.AcquisitionDate = "20010203"
    source = pydicom.dcmread(Path(_source(tmp_path / "peek")) / "ct.dcm")
    ds = _run(tmp_path, {"privacy_profile": "basic",
                         "profile_options": ["retain_long_full_dates"]},
              source=_source(tmp_path / "in", edit=edit))
    assert ds[TEMPORAL].value == "UNMODIFIED"
    assert ds.StudyDate == source.StudyDate and ds.AcquisitionDate == "20010203"
    assert ds.StudyTime == source.StudyTime
    assert _codes(ds) == _expected("retain_long_full_dates")


def test_without_full_dates_no_unmodified_is_written(tmp_path):
    """UNMODIFIED rides 113106 alone: withdrawn, the file's dates decide
    as before (#978), and the basic profile's file carries REMOVED."""
    ds = _run(tmp_path, {"privacy_profile": "basic", "profile_options":
                         ["retain_long_full_dates"],
                         "phi_tags": {"0008,0022": {"action": "REMOVE"}}})
    assert _codes(ds) is None
    assert ds.get(TEMPORAL) is None or ds[TEMPORAL].value != "UNMODIFIED"


@pytest.mark.parametrize("rule", [{"action": "KEEP"}, {"action": "REMOVE"}, {}],
                         ids=["KEEP", "REMOVE", "empty"])
def test_a_rule_on_0028_0303_withdraws_full_dates(tmp_path, caplog, rule):
    """Owner ruling D1 A on the X13b-1 review: E.3.6 requires the
    UNMODIFIED, so a rule of any action on `(0028,0303)` withdraws 113106,
    with the load's log line, as a cell that differs does; a source's
    REMOVED stays under KEEP. `{}` is a rule the loader accepts (REPLACE),
    and the planner reads the key as ruled, so the claim must too (R1 of
    the delta review: it read the rule's truth, and `{}` is falsy)."""
    def edit(ds):
        ds.LongitudinalTemporalInformationModified = "REMOVED"
    with caplog.at_level(logging.WARNING, logger="isocenter"):
        ds = _run(tmp_path, {"privacy_profile": "basic",
                             "profile_options": ["retain_long_full_dates",
                                                 "retain_device_identity"],
                             "phi_tags": {"0028,0303": rule}},
                  source=_source(tmp_path / "in", edit=edit))
    assert _codes(ds) == _expected("retain_device_identity")
    assert ds.get(TEMPORAL) is None or ds[TEMPORAL].value != "UNMODIFIED"
    if rule.get("action") == "KEEP":
        assert ds[TEMPORAL].value == "REMOVED"
    if rule.get("action") == "REMOVE":
        assert ds.get(TEMPORAL) is None
    said = [r.getMessage() for r in caplog.records
            if "profile_options" in r.getMessage()]
    assert len(said) == 1 and "0028,0303" in said[0] and "113106" in said[0]

def test_patient_characteristics_scrubs_an_element_pydicom_does_not_know(tmp_path):
    """`0010,0042` written Explicit VR UT: the option's SCRUB reads it as
    text (point 5 of the v2 brief), and the file carries 113108."""
    def edit(ds):
        ds.PatientName = "DOE^JANE"
        ds.add(DataElement(0x00100042, "UT", "noted by DOE 4826153907"))
    ds = _run(tmp_path, {"privacy_profile": "basic",
                         "profile_options": ["retain_patient_characteristics"]},
              source=_source(tmp_path / "in", edit=edit))
    assert str(ds[0x00100042].value) == "noted"
    assert _codes(ds) == _expected("retain_patient_characteristics")


# -- saving ---------------------------------------------------------------------

def test_save_writes_profile_options_and_not_their_rules(tmp_path):
    config = _config(tmp_path, "c.yaml", privacy_profile="basic",
                     profile_options=["retain_device_identity", "clean_descriptors"],
                     phi_tags={"0010,1010": {"action": "KEEP"}})
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.load_config(config)
        before = session.configuration._scan_policy().fingerprint
        session.configuration.config_path = str(tmp_path / "saved.yaml")
        session.configuration.save()
        written = yaml.safe_load((tmp_path / "saved.yaml").read_text())
        assert written["profile_options"] == ["retain_device_identity",
                                              "clean_descriptors"]
        assert set(written["phi_tags"]) == {"0010,1010"}
        session.load_config(str(tmp_path / "saved.yaml"))
        assert session.configuration._scan_policy().fingerprint == before
        assert session.configuration.profile_options == [
            "retain_device_identity", "clean_descriptors"]


def test_create_config_names_the_options(tmp_path):
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.load_config(_config(tmp_path, "c.yaml",
                                    profile_options=["clean_descriptors"]))
        before = session.configuration._scan_policy().fingerprint
        session.create_config(str(tmp_path / "scaffold.yaml"))
        written = yaml.safe_load((tmp_path / "scaffold.yaml").read_text())
        assert written["profile_options"] == ["clean_descriptors"]
        assert not set(written["phi_tags"]) & set(
            annex_e_options.HONOUR["clean_descriptors"])
        session.load_config(str(tmp_path / "scaffold.yaml"))
        assert session.configuration._scan_policy().fingerprint == before


def test_save_refuses_options_assigned_by_hand_that_would_not_load(tmp_path):
    configuration = IsocenterConfiguration(config_path=str(tmp_path / "x.yaml"))
    configuration.profile_options = ["retain_uids"]
    with pytest.raises(ValueError, match="does not apply"):
        configuration.save()
    assert not (tmp_path / "x.yaml").exists()


def test_a_load_with_no_options_clears_the_last_files(tmp_path):
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.load_config(_config(tmp_path, "a.yaml",
                                    profile_options=["clean_descriptors"]))
        session.load_config(_config(tmp_path, "b.yaml", privacy_profile="basic"))
        assert session.configuration.profile_options is None


def test_options_assigned_by_hand_apply_nothing_and_claim_nothing():
    configuration = IsocenterConfiguration()
    configuration.profile_options = ["clean_descriptors"]
    claimed, departures = config_manager.claimed_profile_options(
        configuration.phi_tags, configuration.profile_options)
    assert claimed == () and "clean_descriptors" in departures


# -- the review of X13b-1 (2026-12-16) ----------------------------------------

def _review_source(tmp_path):
    def edit(ds):
        ds.PatientAge = "045Y"
        ds.AcquisitionDate = "20010203"
        ds.StudyDescription = "CT chest"
        ds.DeviceSerialNumber = "SN12345"
    return _source(tmp_path / "in", edit=edit)


def _basic_then(tmp_path, second, reopen):
    """A pass under basic, then a pass under `second`, in one session or
    across a reopen; the export's file."""
    out = tmp_path / "out"
    db = str(tmp_path / "s.db")
    with DicomSession(db) as session:
        session.ingest(_review_source(tmp_path))
        session.load_config(_config(tmp_path, "a.yaml", privacy_profile="basic"))
        session.anonymize(session.audit())
        if reopen:
            session.save(sync=True)
        else:
            session.load_config(_config(tmp_path, "b.yaml", **second))
            session.anonymize(session.audit())
            session.export(str(out), use_compression=False, show_progress=False)
    if reopen:
        with DicomSession(db) as session:
            session.load_config(_config(tmp_path, "b.yaml", **second))
            session.anonymize(session.audit())
            session.export(str(out), use_compression=False, show_progress=False)
    return _written(out)


@pytest.mark.parametrize("reopen", [False, True], ids=["same", "reopen"])
@pytest.mark.parametrize("option", ["retain_long_full_dates",
                                    "retain_patient_characteristics",
                                    "retain_device_identity"])
def test_a_retain_options_code_is_withheld_over_what_an_earlier_pass_took(
        tmp_path, option, reopen):
    """Owner ruling D2 A (S1 of the review): the second pass records a
    status under the policy in force, so the exact-policy gate passes; the
    stored remediation record, which accumulates across passes and
    survives a reopen, names a `K` cell the first pass removed or
    replaced, and the code is withheld on that file. Full Dates' file then
    carries what `_longitudinal_temporal_marker` decides, never
    UNMODIFIED."""
    ds = _basic_then(tmp_path, {"privacy_profile": "basic",
                                "profile_options": [option]}, reopen)
    assert _markers(ds)["removed"] == "YES", "setup: the file carries markers"
    assert _codes(ds) is None
    assert ds.get(TEMPORAL) is None or ds[TEMPORAL].value != "UNMODIFIED"


@pytest.mark.parametrize("reopen", [False, True], ids=["same", "reopen"])
def test_clean_descriptors_is_claimed_over_an_earlier_removal(tmp_path, reopen):
    """E.3.5 says the option "specifies what needs to be removed": a
    description an earlier pass emptied is cleaned (the reviewer's
    judgement), so the code stays."""
    ds = _basic_then(tmp_path, {"privacy_profile": "basic",
                                "profile_options": ["clean_descriptors"]}, reopen)
    assert _codes(ds) == _expected("clean_descriptors")


def test_full_dates_is_withheld_when_the_store_shifted_a_date_outside_its_column(
        tmp_path):
    """S2 of the review: a JITTER on Birth Date, which the column does not
    name, shifts a date in the file, so `(0028,0303)` is MODIFIED and
    113106 is withheld."""
    def edit(ds):
        ds.PatientBirthDate = "19700101"
    ds = _run(tmp_path, {"privacy_profile": "basic",
                         "profile_options": ["retain_long_full_dates"],
                         "phi_tags": {"0010,0030": {"action": "JITTER"}}},
              source=_source(tmp_path / "in", edit=edit))
    assert ds.PatientBirthDate != "19700101", "setup: the date was shifted"
    assert ds[TEMPORAL].value == "MODIFIED"
    assert _codes(ds) is None


def test_no_unmodified_on_a_file_remediated_under_an_earlier_policy(tmp_path):
    """Kills writing UNMODIFIED on Full Dates alone, without the code
    (M3b): the file was remediated under basic, so it carries no code and
    basic's REMOVED."""
    out = tmp_path / "out"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in"))
        session.load_config(_config(tmp_path, "a.yaml", privacy_profile="basic"))
        session.anonymize(session.audit())
        session.load_config(_config(tmp_path, "b.yaml", privacy_profile="basic",
                                    profile_options=["retain_long_full_dates"]))
        session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert _markers(ds)["removed"] == "YES", "setup: the earlier policy is accepted"
    assert _codes(ds) is None
    assert ds[TEMPORAL].value == "REMOVED"


def test_an_upper_case_key_assigned_by_hand_withdraws_its_option(tmp_path):
    """S3 of the review: the scan reads `0018,700A` as `0018,700a`, so the
    claim does too, and Detector ID's REMOVE withdraws 113109."""
    def edit(ds):
        ds.DetectorID = "DET-77"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in", edit=edit))
        session.load_config(_config(tmp_path, "c.yaml", privacy_profile="basic",
                                    profile_options=["retain_device_identity"]))
        session.configuration.phi_tags["0018,700A"] = {"action": "REMOVE"}
        session.anonymize(session.audit())
        session.export(str(tmp_path / "out"), use_compression=False,
                       show_progress=False)
    ds = _written(tmp_path / "out")
    assert "DetectorID" not in ds, "setup: the scan applied the upper-case key"
    assert _codes(ds) is None


def test_an_upper_case_key_on_a_cell_that_is_not_kept_withdraws_its_option(tmp_path):
    """S3 on a cell the per-file withholding cannot see (R2 of the delta
    review): `0008,103E` KEEP, assigned in upper case, keeps Series
    Description as found, which Clean Descriptors' SCRUB would clean, and
    nothing is in the remediation record; only a claim that reads keys as
    the scan does withdraws 113105. Kills an exact-key claim."""
    def edit(ds):
        ds.SeriesDescription = "Dr Smith 4826153907"
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in", edit=edit))
        session.load_config(_config(tmp_path, "c.yaml", privacy_profile="basic",
                                    profile_options=["clean_descriptors"]))
        session.configuration.phi_tags["0008,103E"] = {"action": "KEEP"}
        session.anonymize(session.audit())
        session.export(str(tmp_path / "out"), use_compression=False,
                       show_progress=False)
    ds = _written(tmp_path / "out")
    assert ds.SeriesDescription == "Dr Smith 4826153907", (
        "setup: the scan applied the upper-case KEEP")
    assert _codes(ds) is None


def test_a_cell_deleted_from_phi_tags_withdraws_its_option(tmp_path):
    """Kills a claim that skips a cell with no rule (M1b): Study
    Description is left as found, so 113105 is not written."""
    with DicomSession(str(tmp_path / "s.db")) as session:
        session.ingest(_source(tmp_path / "in", edit=lambda ds: setattr(
            ds, "StudyDescription", "CT chest Dr Smith 4826153907")))
        session.load_config(_config(tmp_path, "c.yaml", privacy_profile="basic",
                                    profile_options=["clean_descriptors"]))
        del session.configuration.phi_tags["0008,1030"]
        session.anonymize(session.audit())
        session.export(str(tmp_path / "out"), use_compression=False,
                       show_progress=False)
    ds = _written(tmp_path / "out")
    assert ds.StudyDescription == "CT chest Dr Smith 4826153907"
    assert _codes(ds) is None


def test_every_cell_two_offered_options_share_has_one_rule():
    """Two options naming one tag must agree, or naming both would apply
    one and claim the other."""
    seen = {}
    for option in OFFERED:
        for tag, rule in annex_e_options.HONOUR[option].items():
            if tag in seen:
                assert config_manager._rule_apart_from_name(rule) == \
                    config_manager._rule_apart_from_name(seen[tag][1]), (
                        tag, option, seen[tag][0])
            else:
                seen[tag] = (option, rule)


def _udi_only(ds):
    """CT_small with none of Retain Device Identity's K cells but a UDI
    Sequence (0018,100A)."""
    for tag in annex_e_options.HONOUR["retain_device_identity"]:
        number = int(tag.replace(",", ""), 16)
        if number in ds:
            del ds[number]
    udi = pydicom.Dataset()
    udi.UniqueDeviceIdentifier = "(01)00643169007222"
    ds.UDISequence = pydicom.Sequence([udi])


def test_retain_device_identity_keeps_a_udi_sequence_and_claims_113109(tmp_path):
    """The pin beside the next test: the same source in one pass."""
    ds = _run(tmp_path, {"privacy_profile": "basic",
                         "profile_options": ["retain_device_identity"]},
              source=_source(tmp_path / "in", edit=_udi_only))
    assert ds.UDISequence[0].UniqueDeviceIdentifier == "(01)00643169007222"
    assert _codes(ds) == _expected("retain_device_identity")


@pytest.mark.parametrize("reopen", [False, True], ids=["same", "reopen"])
def test_a_retain_options_code_is_withheld_over_a_sequence_an_earlier_pass_removed(
        tmp_path, reopen):
    """S3 of the review of X13b-2: Retain Device Identity's K cells include
    UDI Sequence (0018,100A), which basic removes. The record of the
    removal (#1139) withholds 113109 on the file, as D2 A asks. Every other
    K cell of the option is taken out of the source, so the sequence is the
    only thing the record can name."""
    edit = _udi_only
    out = tmp_path / "out"
    db = str(tmp_path / "s.db")
    second = {"privacy_profile": "basic", "profile_options": ["retain_device_identity"]}
    with DicomSession(db) as session:
        session.ingest(_source(tmp_path / "in", edit=edit))
        session.load_config(_config(tmp_path, "a.yaml", privacy_profile="basic"))
        session.anonymize(session.audit())
        session.save(sync=True)
        if not reopen:
            session.load_config(_config(tmp_path, "b.yaml", **second))
            session.anonymize(session.audit())
            session.export(str(out), use_compression=False, show_progress=False)
    if reopen:
        with DicomSession(db) as session:
            session.load_config(_config(tmp_path, "b.yaml", **second))
            session.anonymize(session.audit())
            session.export(str(out), use_compression=False, show_progress=False)
    ds = _written(out)
    assert "UDISequence" not in ds
    assert _markers(ds)["removed"] == "YES", "setup: the file carries markers"
    assert _codes(ds) is None
