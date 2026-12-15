"""`export_dataframe(expand_metadata=True)` writes the same frame before and
after a reopen (#737).

Measured at e1d4b4a5 on CT_small: 25 of the CSV's columns differed between
a live session and the same store reopened, all of VR DS.

- A multi-valued standard element is a pydicom `MultiValue` live and a
  `list` after a reopen, and the CSV wrote the two differently
  (`[0.661468, 0.661468]` against `['0.661468', '0.661468']`).
- A private DS or IS is `DSfloat`/`IS` live and came back from the private
  tier as `str` (`_VERTICAL_VR_PARSERS` parses only the binary VRs), so a
  number became text, in the CSV and in Parquet's schema.

Owner ruling Q5 of 2026-12-15: a `MultiValue` cell becomes a `list` in the
frame, and a private DS/IS reloads as a number holding its source text,
falling back to the text where the text does not build one.
"""
import contextlib
import os
import sqlite3
import warnings

import pandas as pd
import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.valuerep import DSfloat, IS

from isocenter import persistence
from isocenter.session import DicomSession as Session

#: Bundled files with private DS or IS elements.
SOURCES = ["CT_small.dcm", "MR_small.dcm", "rtdose.dcm"]
ROOT = "1.2.826.0.1.3680043.10.737"


@pytest.fixture(autouse=True)
def _threads(monkeypatch):
    monkeypatch.setenv("ISOCENTER_MAX_WORKERS", "2")
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    monkeypatch.setenv("ISOCENTER_SHOW_PROGRESS", "0")
    monkeypatch.delenv("ISOCENTER_FORCE_PROCESSES", raising=False)
    monkeypatch.delenv("ISOCENTER_MAX_TASKS_PER_CHILD", raising=False)


def _inputs(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    for name in SOURCES:
        ds = pydicom.dcmread(get_testdata_file(name))
        ds.save_as(str(src / name))
    return str(src)


def _frames(tmp_path, suffix):
    """The frame written live, then after a reopen, in `suffix`."""
    db = str(tmp_path / "s.db")
    with Session(db) as session:
        session.ingest(_inputs(tmp_path))
        session.save(sync=True)
        live = tmp_path / f"live{suffix}"
        session.export_dataframe(str(live), expand_metadata=True)
    with Session(db) as session:
        reopened = tmp_path / f"reopened{suffix}"
        session.export_dataframe(str(reopened), expand_metadata=True)
    return live, reopened


def test_the_csv_is_identical_before_and_after_a_reopen(tmp_path):
    """The issue's own test, column by column. Red at e1d4b4a5: 25 columns
    differ on CT_small.

    Not byte for byte: the columns come in another order after a reopen
    (a live graph holds its private tags among the standard ones, a
    reloaded one after them), which is not what #737 asked about and is
    left as found."""
    live, reopened = _frames(tmp_path, ".csv")
    a = pd.read_csv(live, dtype=str).sort_values("SOPInstanceUID")
    b = pd.read_csv(reopened, dtype=str).sort_values("SOPInstanceUID")
    assert sorted(a.columns) == sorted(b.columns)
    differing = [c for c in a.columns
                 if not a[c].fillna("<na>").tolist()
                 == b[c].fillna("<na>").tolist()]
    assert differing == []


def test_the_parquet_schema_is_identical_before_and_after_a_reopen(tmp_path):
    pyarrow = pytest.importorskip("pyarrow.parquet")
    live, reopened = _frames(tmp_path, ".parquet")
    def fields(path):
        schema = pyarrow.read_schema(str(path))
        return sorted((f.name, str(f.type)) for f in schema)

    assert fields(live) == fields(reopened)


def test_a_multi_valued_element_is_a_list_in_the_live_frame(tmp_path):
    """A `MultiValue` cell is a `list`, its elements unchanged."""
    with Session(str(tmp_path / "s.db")) as session:
        session.ingest(_inputs(tmp_path))
        frame = session.get_cohort_report(expand_metadata=True)
        ct = frame[frame["Modality"] == "CT"].iloc[0]
    spacing = ct["0028,0030"]
    assert type(spacing) is list
    assert [type(v) for v in spacing] == [DSfloat, DSfloat]
    assert [str(v) for v in spacing] == ["0.661468", "0.661468"]


def _store_with_private(tmp_path, values):
    """A store holding one instance whose private tags are `values`,
    `{tag: (vr, value)}`, as the private tier holds them."""
    src = tmp_path / "in"
    src.mkdir()
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    for tag, (vr, value) in values.items():
        group, element = (int(part, 16) for part in tag.split(","))
        ds.add_new((group, element), vr, value)
    ds.save_as(str(src / "a.dcm"))
    db = str(tmp_path / "s.db")
    with Session(db) as session:
        session.ingest(str(src))
        session.save(sync=True)
    return db


def _reloaded(db):
    with Session(db) as session:
        return session.store.patients[0].studies[0].series[0] \
            .instances[0].attributes


def test_a_private_ds_and_is_reload_as_numbers_with_their_text(tmp_path):
    """Red at e1d4b4a5: each reloads as `str`."""
    attrs = _reloaded(_store_with_private(tmp_path, {}))
    single = attrs["0019,1003"]
    assert type(single) is DSfloat
    assert str(single) == "373.750000"
    many = attrs["0043,1018"]
    assert type(many) is list and many
    assert all(type(v) is DSfloat for v in many)


def test_a_private_is_reloads_as_an_is(tmp_path):
    db = _store_with_private(tmp_path, {"0029,1010": ("LO", "ACME"),
                                        "0029,1011": ("IS", "42"),
                                        "0029,1012": ("IS", ["7", "8"])})
    attrs = _reloaded(db)
    assert type(attrs["0029,1011"]) is IS and attrs["0029,1011"] == 42
    assert [type(v) for v in attrs["0029,1012"]] == [IS, IS]
    assert attrs["0029,1012"] == [7, 8]


def test_a_private_ds_holding_a_word_reloads_as_the_word():
    """Guard: a REPLACE can write `ANONYMIZED` over a private DS whose
    recorded VR is still DS; text that does not build a number is kept,
    as is an empty value."""
    read = persistence._vertical_atom_value  # pylint: disable=protected-access
    assert type(read("DS", "ANONYMIZED")) is str
    assert read("DS", "ANONYMIZED") == "ANONYMIZED"
    assert type(read("DS", "")) is str and read("DS", "") == ""
    assert type(read("IS", "1.5x")) is str
    assert type(read("IS", "")) is str and read("IS", "") == ""
    assert read("DS", None) is None


def _raw_elements(out, tags):
    """Each tag's bytes as written, never decoded."""
    [path] = [os.path.join(r, f) for r, _d, files in os.walk(out)
              for f in files if f.endswith(".dcm")]
    ds = pydicom.dcmread(path)
    return {tag: (ds.get_item(tag).VR, ds.get_item(tag).value)
            for tag in tags}


def test_a_reopened_private_ds_exports_the_same_bytes(tmp_path):
    """Guard: `_merge` writes a `DSfloat` from its source text, so the
    element bytes do not move with the reload's type."""
    tags = (0x00191003, 0x00431018, 0x00291011, 0x00291012)
    db = _store_with_private(tmp_path, {"0029,1010": ("LO", "ACME"),
                                        "0029,1011": ("IS", "42"),
                                        "0029,1012": ("IS", ["7", "8"])})
    with Session(db) as session:
        session.export(str(tmp_path / "a"), use_compression=False,
                       show_progress=False)
    with Session(db) as session:
        session.export(str(tmp_path / "b"), use_compression=False,
                       show_progress=False)
    live = tmp_path / "live"
    src = tmp_path / "in"
    with Session(str(tmp_path / "live.db")) as session:
        session.ingest(str(src))
        session.export(str(live), use_compression=False, show_progress=False)
    first = _raw_elements(tmp_path / "a", tags)
    assert first[0x00191003] == ("DS", b"373.750000")
    assert first == _raw_elements(tmp_path / "b", tags)
    assert first == _raw_elements(live, tags)


@pytest.mark.parametrize("text", ["\uff11", "1.5\xa0", "\u0661"])
def test_a_private_ds_holding_non_ascii_text_reloads_as_that_text(
        tmp_path, text):
    """Review of X14 (R1): Python's `float()` reads a fullwidth or
    Arabic-Indic digit and strips a trailing NBSP, so the DS builder made
    a number of text that is no DS. The reopened value is the text the
    live session held."""
    db = _store_with_private(tmp_path, {})
    with Session(db) as session:
        instance = session.store.patients[0].studies[0].series[0] \
            .instances[0]
        instance.set_attr("0019,1003", text)
        live = instance.attributes["0019,1003"]
        session.save(sync=True)
    reopened = _reloaded(db)["0019,1003"]
    assert type(reopened) is str
    assert reopened == live == text


def test_a_non_conformant_private_ds_reloads_as_its_number_quietly(
        tmp_path, monkeypatch):
    """A source's private DS over 16 characters builds with validation
    off. `DSfloat` checks the length only under
    `reading_validation_mode = RAISE` (its default mode, read when no mode
    is passed), where the default builder raises and the value would fall
    back to text; under WARN it says nothing either way. So the pin is
    under RAISE: still a `DSfloat` holding the text, and no warning."""
    long_text = "1.23456789012345678"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        db = _store_with_private(tmp_path, {
            "0029,1010": ("LO", "ACME"), "0029,1011": ("DS", long_text)})
    monkeypatch.setattr(pydicom.config.settings, "reading_validation_mode",
                        pydicom.config.RAISE)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        attrs = _reloaded(db)
    assert type(attrs["0029,1011"]) is DSfloat
    assert str(attrs["0029,1011"]) == long_text
    assert [str(w.message) for w in caught
            if issubclass(w.category, UserWarning)
            and "DS" in str(w.message)] == []


def _export_rows_and_element(session, out, tag):
    """Export to `out`; the element `tag` as written (None when absent)
    and the `DATA_LOSS` rows this export wrote naming it."""
    with contextlib.closing(sqlite3.connect(session.persistence_file)) as conn:
        before = conn.execute("SELECT max(rowid) FROM audit_log").fetchone()[0]
    session.export(str(out), use_compression=False, show_progress=False)
    session.store_backend.flush_audit_queue()
    with contextlib.closing(sqlite3.connect(session.persistence_file)) as conn:
        rows = conn.execute(
            "SELECT details FROM audit_log WHERE action_type='DATA_LOSS' "
            "AND rowid > ?", (before or 0,)).fetchall()
    [path] = [os.path.join(r, f) for r, _d, files in os.walk(out)
              for f in files if f.endswith(".dcm")]
    element = pydicom.dcmread(path).get(tag)
    named = [d for (d,) in rows if "0019,1003" in d]
    return (None if element is None else element.value), len(named)


@pytest.mark.parametrize("text", ["\uff11", "1.5\xa0"])
def test_non_ascii_private_ds_exports_the_same_live_and_reopened(
        tmp_path, text):
    """R1 against X13a's per-element gates (#1217): a private DS holding
    non-ASCII text costs its element at export live, and, because the
    reload keeps it as text, the same after a reopen. Had the reload built
    a `DSfloat` of `'1.5\xa0'`, whose `original_string` drops the NBSP,
    the reopened export would write `1.5`."""
    db = _store_with_private(tmp_path, {})
    config = tmp_path / "keep.yaml"
    config.write_text("privacy_profile: none\nremove_private_tags: false\n",
                      encoding="utf-8")
    with Session(db) as session:
        session.load_config(str(config))
        session.store.patients[0].studies[0].series[0].instances[0] \
            .set_attr("0019,1003", text)
        live = _export_rows_and_element(session, tmp_path / "live",
                                        0x00191003)
        session.save(sync=True)
    with Session(db) as session:
        session.load_config(str(config))
        reopened = _export_rows_and_element(session, tmp_path / "re",
                                            0x00191003)
    assert live == (None, 1)
    assert reopened == live

