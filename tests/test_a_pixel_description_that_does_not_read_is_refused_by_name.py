"""A pixel description that cannot be read is refused in this library's words (#942, #1056).

Two kinds of file with Pixel Data were refused in the interpreter's words:

- **Two values** in Photometric Interpretation, Number of Frames, Rows,
  Columns, Bits Allocated or Bits Stored. pydicom's reader compares or
  hashes the value and raises CPython's `TypeError` (`'<' not supported
  between instances of 'int' and 'list'`), and for Photometric
  Interpretation that text differs between 3.12 (`unhashable type:
  'MultiValue'`) and 3.14t (`cannot use 'pydicom.multival.MultiValue' as
  a dict key ...`), so the fingerprint could not hold the file.
- **A Number of Frames that is not a number** (`1A`, `nan`, blank): the
  reason was `invalid literal for int() with base 10: '1A'`, Python's
  `int()` quoting the file's value.

Rule A (owner ruling 2026-11-25, X8-Q1) asks pydicom's own reader first and
speaks only where it answers with a `TypeError`, CPython's words; two
values in Samples per Pixel or Pixel Representation keep pydicom's own
sentence, which names the element (the 2026-10-11 ruling). Decided by
class, never by text. Rule B (X8-Q2) cannot ask: pydicom's answer for these
values is a `ValueError` from `int()`, the class of its own sentences, so
it speaks unasked. #870's own sentence for an infinite count drops the
file's text and CPython's `(caused by ...)` tail (X8-Q3).

Every expected reason here is a literal, so a run on either interpreter
fails on any other text.
"""
import os
import sqlite3

import pydicom
import pytest
from pydicom.data import get_testdata_file
from pydicom.dataelem import RawDataElement
from pydicom.tag import Tag

from isocenter import imagecodecs_handler
from isocenter.io_handlers import ingest_worker
from isocenter.session import DicomSession

PI, NOF, ROWS, COLS = 0x00280004, 0x00280008, 0x00280010, 0x00280011
SPP, PLANAR, BA, BS, HB, PR = (0x00280002, 0x00280006, 0x00280100,
                               0x00280101, 0x00280102, 0x00280103)


def _two_values(name):
    return (f"ValueError: {name} holds 2 values and takes one; the image's "
            f"pixels are read by it, and none is chosen for it.")


NOT_A_WHOLE_NUMBER = (
    "ValueError: NumberOfFrames (0028,0008) does not hold a whole number; "
    "the frame count divides Pixel Data into frames, so the image cannot be "
    "read without one.")

INFINITE = (
    "ValueError: NumberOfFrames (0028,0008) reads as infinite; the frame "
    "count divides Pixel Data into frames, so the image cannot be read "
    "without a finite one")

SPP_TWO = ("Decompression Failed: ValueError: A (0028,0002) 'Samples per "
           "Pixel' value of '[1, 1]' is invalid, it must be 1 or 3")
PR_TWO = ("Decompression Failed: ValueError: A (0028,0103) 'Pixel "
          "Representation' value of '[1, 1]' is invalid, it must be 0 or 1")
BS_17 = ("Decompression Failed: ValueError: A (0028,0101) 'Bits Stored' "
         "value of '17' is invalid, it must be in the range (1, 64) and no "
         "greater than the (0028,0100) 'Bits Allocated' value of '16'")


def _is(text):
    """A raw IS element holding `text` as written, padded to even length."""
    def edit(ds):
        raw = text.encode()
        if len(raw) % 2:
            raw += b" "
        ds[NOF] = RawDataElement(Tag(NOF), "IS", len(raw), raw, 0, False, True)
    return edit


def _value(tag, vr, value):
    def edit(ds):
        ds[tag] = pydicom.DataElement(tag, vr, value,
                                      validation_mode=pydicom.config.IGNORE)
    return edit


def _no_pixels(ds):
    del ds.PixelData


def _write(folder, name, *edits, source="CT_small.dcm"):
    ds = pydicom.dcmread(get_testdata_file(source))
    for edit in edits:
        edit(ds)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(str(folder), name)
    with pydicom.config.disable_value_validation():
        ds.save_as(path)
    return path


def _reason(tmp_path, *edits, source="CT_small.dcm"):
    path = _write(tmp_path / "src", "a.dcm", *edits, source=source)
    result = ingest_worker(path)
    return result[-1]


# -- T1a: two values, element by element (X8-Q1) ---------------------------

TWO_VALUES = [
    pytest.param(_value(PI, "CS", "MONOCHROME2\\MONOCHROME1"),
                 "PhotometricInterpretation (0028,0004)", id="pi"),
    pytest.param(_is("1\\2"), "NumberOfFrames (0028,0008)", id="frames"),
    pytest.param(_value(ROWS, "US", [128, 128]), "Rows (0028,0010)", id="rows"),
    pytest.param(_value(COLS, "US", [128, 128]), "Columns (0028,0011)",
                 id="columns"),
    pytest.param(_value(BA, "US", [16, 16]), "BitsAllocated (0028,0100)",
                 id="bits-allocated"),
    pytest.param(_value(BS, "US", [16, 16]), "BitsStored (0028,0101)",
                 id="bits-stored"),
]


@pytest.mark.parametrize("edit, name", TWO_VALUES)
def test_two_values_pydicom_answers_in_cpythons_words_are_named(
        tmp_path, edit, name):
    """T1a. Red before #942: `Decompression Failed: TypeError: ...`."""
    assert _reason(tmp_path, edit) == _two_values(name)


@pytest.mark.parametrize("edit, expected", [
    pytest.param(_value(SPP, "US", [1, 1]), SPP_TWO, id="samples-per-pixel"),
    pytest.param(_value(PR, "US", [1, 1]), PR_TWO, id="pixel-representation"),
])
def test_two_values_pydicom_names_in_its_own_sentence_keep_it(
        tmp_path, edit, expected):
    """T1a. pydicom answers these in a `ValueError` naming the element."""
    assert _reason(tmp_path, edit) == expected


def test_the_header_refusal_hands_back_pydicoms_exception(tmp_path):
    """T1a2. `_header_refusal` returns the verdict and what was raised;
    `_header_verdict` reads the same verdict from it."""
    pi = pydicom.dcmread(_write(tmp_path, "pi.dcm", _value(
        PI, "CS", "MONOCHROME2\\MONOCHROME1")))
    spp = pydicom.dcmread(_write(tmp_path, "spp.dcm", _value(SPP, "US", [1, 1])))
    good = pydicom.dcmread(get_testdata_file("CT_small.dcm"))

    verdict, exc = imagecodecs_handler._header_refusal(pi)
    assert verdict == imagecodecs_handler.HEADER_REFUSED
    assert type(exc) is TypeError
    verdict, exc = imagecodecs_handler._header_refusal(spp)
    assert verdict == imagecodecs_handler.HEADER_REFUSED
    assert type(exc) is ValueError and "'Samples per Pixel'" in str(exc)
    assert imagecodecs_handler._header_refusal(good) == (
        imagecodecs_handler.HEADER_ACCEPTED, None)

    for ds in (pi, spp):
        assert imagecodecs_handler._header_verdict(ds) == (
            imagecodecs_handler.HEADER_REFUSED)


# -- T1b: a frame count that is not a number (X8-Q2) -----------------------

@pytest.mark.parametrize("source", ["CT_small.dcm", "MR_small_RLE.dcm"])
@pytest.mark.parametrize("text", ["1A", "nan", "  "], ids=["1A", "nan", "blank"])
def test_a_frame_count_that_is_not_a_number_is_named(tmp_path, source, text):
    """T1b. Red before #1056: `invalid literal for int() ... '1A'`."""
    reason = _reason(tmp_path, _is(text), source=source)
    assert reason == NOT_A_WHOLE_NUMBER
    assert "'1A'" not in reason and "int()" not in reason


def test_a_frame_count_of_one_and_a_half_under_jpeg_ls_is_still_ingested(
        tmp_path):
    """T1b. `1.5` is #1215's, not this rule's: unchanged under JPEG-LS."""
    assert _reason(tmp_path, _is("1.5"),
                   source="MR_small_jpeg_ls_lossless.dcm") is None


# -- T1c: controls ----------------------------------------------------------

@pytest.mark.parametrize("edit", [
    pytest.param(_value(HB, "US", [15, 15]), id="high-bit-two"),
    pytest.param(_value(PLANAR, "US", [0, 0]), id="planar-two-one-sample"),
    pytest.param(_is("0"), id="frames-0"),
    pytest.param(_is(""), id="frames-zero-length"),
    pytest.param(_is(" 1 "), id="frames-spaced-1"),
])
def test_what_ingests_today_still_ingests(tmp_path, edit):
    """T1c. Red if the table or Rule B is widened."""
    assert _reason(tmp_path, edit) is None


FOUR_SOURCES = ["CT_small.dcm", "MR_small_RLE.dcm", "JPEG2000.dcm",
                "MR_small_jpeg_ls_lossless.dcm"]


@pytest.mark.parametrize("source", FOUR_SOURCES)
@pytest.mark.parametrize("vr, text", [
    ("LO", "1"), ("SH", "1"), ("CS", "1"), ("UT", "1"), ("LO", " 1 "),
    ("LO", "+1"),
], ids=["lo-1", "sh-1", "cs-1", "ut-1", "lo-spaced-1", "lo-plus-1"])
def test_a_whole_number_under_a_text_vr_still_ingests(
        tmp_path, source, vr, text):
    """T1c. A count stated under a text VR reaches the worker as a `str`.

    pydicom reads it with `int()` and these hold a whole number, so the file
    was ingested at 9646b338. Rule B refuses only what that `int()` refused
    (X8-Q2: only the wording changes). Red if Rule B refuses every `str`
    (review of X8a, round 1, finding 1).
    """
    assert _reason(tmp_path, _value(NOF, vr, text), source=source) is None


@pytest.mark.parametrize("source", FOUR_SOURCES)
@pytest.mark.parametrize("vr, text", [("LO", ""), ("LO", "1A"), ("SH", "nan"),
                                      ("LO", "1.5")],
                         ids=["lo-empty", "lo-1A", "sh-nan", "lo-1.5"])
def test_a_text_vr_count_pydicom_could_not_read_is_named(
        tmp_path, source, vr, text):
    """T1b. Refused at 9646b338 by `int()` quoting the value; now by name.

    LO `1.5` is here, not with IS `1.5` (#1215's, unchanged): `int()` refused
    the `str` at 9646b338 (review of X8a, round 2, finding 1).
    """
    assert _reason(tmp_path, _value(NOF, vr, text),
                   source=source) == NOT_A_WHOLE_NUMBER


@pytest.mark.parametrize("source", FOUR_SOURCES)
def test_a_negative_count_under_a_text_vr_keeps_pydicoms_sentence(
        tmp_path, source):
    """T1c. `-1` reads as a whole number; pydicom's own sentence names it."""
    assert _reason(tmp_path, _value(NOF, "LO", "-1"), source=source) == (
        "Decompression Failed: ValueError: A (0028,0008) 'Number of Frames' "
        "value of '-1' is invalid, it must be greater than or equal to 1")


@pytest.mark.parametrize("edit", [
    pytest.param(edit, id=f"{label}-no-pixels") for edit, label in [
        (_value(PI, "CS", "MONOCHROME2\\MONOCHROME1"), "pi"),
        (_is("1\\2"), "frames"),
        (_value(ROWS, "US", [128, 128]), "rows"),
        (_value(COLS, "US", [128, 128]), "columns"),
        (_value(BA, "US", [16, 16]), "bits-allocated"),
        (_value(BS, "US", [16, 16]), "bits-stored"),
        (_value(SPP, "US", [1, 1]), "samples-per-pixel"),
        (_value(PR, "US", [1, 1]), "pixel-representation"),
        (_is("1A"), "frames-1A"),
        (_is("  "), "frames-blank"),
    ]
])
def test_a_file_with_no_pixel_data_is_ingested_whatever_these_hold(
        tmp_path, edit):
    """T1c. The gate: without Pixel Data these elements lay nothing out."""
    assert _reason(tmp_path, edit, _no_pixels) is None


# -- T1d: #870's sentence (X8-Q3) and its place ----------------------------

@pytest.mark.parametrize("text", ["inf", "+inf", "-inf", "1e400"])
def test_an_infinite_frame_count_is_refused_in_870s_sentence_alone(
        tmp_path, text):
    """T1d. No file text, no `(caused by OverflowError ...)`; and not Rule
    B's sentence, which it would be if the new check ran first."""
    reason = _reason(tmp_path, _is(text))
    assert reason == INFINITE
    assert "inf'" not in reason and "caused by" not in reason


# -- T1e: precedence --------------------------------------------------------

PI_TWO = _value(PI, "CS", "MONOCHROME2\\MONOCHROME1")


@pytest.mark.parametrize("edits, expected", [
    pytest.param((_value(0x00100020, "LO", "A\\B"), PI_TWO),
                 "ValueError: Patient ID (0010,0020) holds 2 values and "
                 "takes one; the file is linked by it, and none is chosen "
                 "for it.", id="747-first"),
    pytest.param((_value(0x00080018, "OB", b"1.2.3.4\0"), PI_TWO),
                 "ValueError: SOP Instance UID (0008,0018) is written as OB, "
                 "not as text; the file is linked by it, and no text is "
                 "chosen for it.", id="1022-first"),
    pytest.param((_is("inf"), PI_TWO), INFINITE, id="870-first"),
    pytest.param((_is("1A"), PI_TWO), NOT_A_WHOLE_NUMBER, id="rule-b-first"),
    pytest.param((_is("-1"),),
                 "Decompression Failed: ValueError: A (0028,0008) 'Number of "
                 "Frames' value of '-1' is invalid, it must be greater than "
                 "or equal to 1", id="negative-is-pydicoms"),
    pytest.param((PI_TWO, _value(BS, "US", 17)),
                 _two_values("PhotometricInterpretation (0028,0004)"),
                 id="pi-two-bits-stored-17"),
    pytest.param((_value(ROWS, "US", [128, 128]), _value(BS, "US", 17)),
                 BS_17, id="rows-two-bits-stored-17"),
    pytest.param((_value(BS, "US", [16, 16]), _value(SPP, "US", [1, 1])),
                 _two_values("BitsStored (0028,0101)"),
                 id="bits-stored-two-samples-two"),
    pytest.param((_value(ROWS, "US", [128, 128]), _value(PR, "US", [1, 1])),
                 PR_TWO, id="rows-two-representation-two"),
])
def test_one_sentence_per_file_in_the_order_the_worker_asks(
        tmp_path, edits, expected):
    """T1e. Each neighbour keeps its place: the linkage keys (#747,
    #1022), #870, Rule B before Rule A, and pydicom's own sentence
    wherever its reader answers in one."""
    assert _reason(tmp_path, *edits) == expected


# -- T1f: through the session -----------------------------------------------

def test_a_session_refuses_it_with_one_row_and_no_frame(tmp_path):
    """T1f. One `ERROR` row keyed by the path, the summary's reason, and
    nothing appended to the sidecar: the refusal is the worker's."""
    path = _write(tmp_path / "src", "a.dcm", PI_TWO)
    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        summary = session.ingest(str(tmp_path / "src"))
        session.save(sync=True)
        sidecar = session.store_backend.sidecar_path
    reason = _two_values("PhotometricInterpretation (0028,0004)")
    assert summary.failures == [(path, reason)]
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT entity_uid, details FROM audit_log "
                            "WHERE action_type='ERROR'").fetchall()
    assert rows == [(path, f"Ingest failed for {path}: {reason}")]
    assert not os.path.exists(sidecar) or os.path.getsize(sidecar) == 0


# -- T1g: an encapsulated source -------------------------------------------

def test_a_jpeg_2000_source_with_two_rows_gets_the_same_sentence(tmp_path):
    """T1g. The bundled `JPEG2000.dcm`, no skip."""
    assert _reason(tmp_path, _value(ROWS, "US", [1024, 1024]),
                   source="JPEG2000.dcm") == _two_values("Rows (0028,0010)")
