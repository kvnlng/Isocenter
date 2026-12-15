"""A local or dummy lead code is not written as a lead name (#973).

`WaveformChannel.wfdb_description` returned a Channel Source Code Value
verbatim whenever the table did not name it, whatever its scheme. So a
site's own code under a `99...` scheme, or under no scheme at all, went
into the `.hea` signal line and the Murmur `lead` as written, though a
local code is free text an operator typed (PS3.3 reserves `99` for local
schemes; `waveform.KNOWN_CODING_SCHEMES` says why). And a value-less
REPLACE on Code Value (0008,0100) wrote the SH dummy, `ANONYMIZED`, as
every lead's name. Measured on main at 52f74724 (the X12 probe): case A
`['BED7-JONES', 'II']`, case A2 (empty scheme) `['FOO', 'II']`, case B
`['ANONYMIZED', 'ANONYMIZED']`.

Owner ruling Q2 on X12: an untrusted Code Value (empty, under a scheme
`_is_known_coding_scheme` does not know, or equal to
`config_manager._vr_dummy("0008,0100")`) falls back to the uncoded path:
the kept Channel Label when it is a lead name, else `ch<N>`. A code under
a known scheme that the table does not name is still written verbatim;
that is not changed.
"""
import json
import os
import sqlite3

import pydicom
import pytest
import yaml

from isocenter import Session
from isocenter.config_manager import _vr_dummy
from isocenter.exporters.wfdb import _signal_descriptions
from isocenter.murmur import build_annotations
from isocenter.waveform import Waveform, WaveformChannel

WARNED = ("WARNING", "ERROR", "DATA_LOSS")


@pytest.mark.parametrize("scheme", ["", "99LOCAL", "99MDC", "L", "SCP-ECG"])
def test_a_local_scheme_code_is_not_a_lead_name(scheme):
    # The label is not a lead name ("Lead X" would be: Frank's X lead).
    channel = WaveformChannel(source_code="BED7-JONES", source_scheme=scheme,
                              label="Bed 7")
    # Measured at 52f74724: "BED7-JONES" for each scheme.
    assert channel.wfdb_description(0) == "ch0"
    assert channel.wfdb_description() == "signal"


def test_a_local_code_with_a_lead_label_is_named_by_the_label():
    channel = WaveformChannel(source_code="BED7-JONES",
                              source_scheme="99LOCAL", label="V2")
    assert channel.wfdb_description(0) == "V2"


@pytest.mark.parametrize("pad", ["", " ", "  "])
def test_the_sh_dummy_as_code_value_is_no_code(pad):
    dummy = _vr_dummy("0008,0100")
    channel = WaveformChannel(source_code=f"{pad}{dummy}{pad}",
                              source_scheme="MDC")
    # Measured at 52f74724: the dummy itself.
    assert channel.wfdb_description(0) == "ch0"


@pytest.mark.parametrize("code", ["", "  "], ids=["empty", "blank"])
def test_an_empty_code_under_a_published_scheme_is_no_code(code):
    """The non-empty arm of `_names_a_code`: a published scheme does not
    make an empty or blank Code Value a name. Without that arm the code is
    returned as held, an empty or blank signal description."""
    channel = WaveformChannel(source_code=code, source_scheme="MDC")
    assert channel.wfdb_description(0) == "ch0"


def test_a_known_scheme_code_no_table_names_is_still_written():
    """What #973 does not change: a code under a published scheme is a
    term somebody else defined, written verbatim when the table does not
    name it."""
    channel = WaveformChannel(source_code="MDC_ECG_LEAD_I",
                              source_scheme="SRT", label="anything")
    assert channel.wfdb_description(0) == "MDC_ECG_LEAD_I"


# -- The session ----------------------------------------------------------

def _dataset(channels, patient_id):
    """(scheme, Code Value, Code Meaning, Channel Label) per channel; an
    empty label deletes the element (the fixture copies the meaning)."""
    from scripts.generate_waveform_test_data import (add_annotation,
                                                     build_ecg_dataset)
    ds = build_ecg_dataset(
        num_samples=64, patient_id=patient_id,
        channels=[(code, meaning) for _s, code, meaning, _l in channels])
    defs = ds.WaveformSequence[0].ChannelDefinitionSequence
    for chdef, (scheme, _code, _meaning, label) in zip(defs, channels):
        chdef.ChannelSourceSequence[0].CodingSchemeDesignator = scheme
        if label:
            chdef.ChannelLabel = label
        else:
            del chdef.ChannelLabel
    for number in range(1, len(channels) + 1):
        add_annotation(ds, 10 * number, channel=number)
    return ds


def _exported(tmp_path, channels, name, config=None):
    """Ingest one file, audit and anonymize under `config` when given, and
    export it as WFDB: `(session, .hea path)`."""
    source = tmp_path / f"src_{name}"
    source.mkdir()
    pydicom.dcmwrite(str(source / "x.dcm"), _dataset(channels, f"P-{name}"),
                     enforce_file_format=True)
    session = Session(str(tmp_path / f"{name}.db"))
    session.ingest(str(source))
    if config is not None:
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        session.load_config(str(path))
        session.anonymize(session.audit())
    records = session.export(str(tmp_path / f"out_{name}"), format="wfdb")
    assert len(records) == 1, records
    return session, records[0]


def _header_names(hea, n_signals):
    with open(hea, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    return [line.split(None, 8)[8] for line in lines[1:1 + n_signals]]


def _leads(hea):
    with open(os.path.splitext(hea)[0] + ".annotations.json",
              encoding="utf-8") as handle:
        return [finding.get("lead") for finding in json.load(handle)["findings"]]


def _rows(session):
    session.store_backend.flush_audit_queue()
    with sqlite3.connect(session.store_backend.db_path) as conn:
        return conn.execute(
            "SELECT action_type, entity_uid, details FROM audit_log "
            "ORDER BY id").fetchall()


CODED_I_II = [("MDC", "2:1", "Lead I", "I"), ("MDC", "2:2", "Lead II", "II")]


@pytest.mark.parametrize("rules, names", [
    # `basic` REMOVEs Channel Label (003a,0203), so nothing is left to
    # name the signal but its position.
    pytest.param({}, ["ch0", "ch1"], id="label-removed-by-basic"),
    # A kept label that is a lead name wins over `ch<N>` (ruling Q2).
    pytest.param({"003a,0203": {"action": "KEEP"}}, ["I", "II"],
                 id="label-kept"),
])
def test_a_replace_on_code_value_writes_no_anonymized_lead(
        tmp_path, rules, names):
    config = {"privacy_profile": "basic",
              "phi_tags": {"0008,0100": {"action": "REPLACE"}, **rules}}
    session, hea = _exported(tmp_path, CODED_I_II, "b", config)
    try:
        # Measured at 52f74724: ['ANONYMIZED', 'ANONYMIZED'].
        written = _header_names(hea, 2)
        assert written == names
        assert _vr_dummy("0008,0100") not in written
        assert _leads(hea) == names
    finally:
        session.close()


def test_a_replace_on_the_scheme_designator_writes_no_lead_code(tmp_path):
    config = {"privacy_profile": "basic",
              "phi_tags": {"0008,0102": {"action": "REPLACE"}}}
    session, hea = _exported(
        tmp_path,
        [("MDC", "MDC_ECG_LEAD_I", "Lead I", ""),
         ("MDC", "MDC_ECG_LEAD_II", "Lead II", "")], "scheme", config)
    try:
        assert _header_names(hea, 2) == ["ch0", "ch1"]
        assert _leads(hea) == ["ch0", "ch1"]
    finally:
        session.close()


ROW_LOCAL_II = (
    "WFDB record: channel 2 resolves to the lead name II, which another "
    "signal of the record carries without a lead code, so it is written as "
    "its Channel Source Code Value. A name shared by more than one signal "
    "cannot say which lead each of them is.")


def test_a_local_code_labelled_ii_beside_a_coded_ii_clashes(tmp_path):
    channels = [("99LOCAL", "BED7-JONES", "my II", "II"),
                ("MDC", "2:2", "Lead II", "")]
    waveform = Waveform(
        sampling_frequency=500, num_channels=2, num_samples=4,
        channels=[WaveformChannel(label=label, source_code=code,
                                  source_scheme=scheme, source_meaning=meaning)
                  for scheme, code, meaning, label in channels])
    assert _signal_descriptions(waveform) == (["II", "2:2"], {"II": [2]})

    session, hea = _exported(tmp_path, channels, "local")
    try:
        assert _header_names(hea, 2) == ["II", "2:2"]
        uid = session.store.patients[0].studies[0].series[0] \
            .instances[0].sop_instance_uid
        warned = [row for row in _rows(session) if row[0] in WARNED]
        assert warned == [("WARNING", uid, ROW_LOCAL_II)]
    finally:
        session.close()


def test_build_annotations_without_a_list_agrees_with_the_header(tmp_path):
    """A direct `build_annotations` call computes its own list; it must say
    what the header says, and both must be `ch0`: agreement alone held at
    52f74724, when both said `BED7-JONES`."""
    session, hea = _exported(
        tmp_path, [("99LOCAL", "BED7-JONES", "Lead X", ""),
                   ("MDC", "2:2", "Lead II", "")], "a")
    try:
        instance = session.store.patients[0].studies[0].series[0].instances[0]
        waveform = Waveform.from_dicom_item(
            instance.sequences["5400,0100"].items[0])
        own = build_annotations(instance, waveform, "isocenter/test")
        leads = [finding.get("lead") for finding in own["findings"]]
        assert leads == _header_names(hea, 2) == ["ch0", "II"]
    finally:
        session.close()
