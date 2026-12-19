"""Two lossless JPEG shapes are kept from the decoders that misread them (#1267).

Both came out as other samples than the stream encodes, with no error, no
row and a `PASS` grade, measured on 3.12.14 with pydicom 3.0.2:

* **A point transform** (the scan header's `Al`) under pydicom's
  `pylibjpeg-libjpeg` plugin, 2.5.0: every stream tried, 1764 of them over
  precisions 2 to 16, predictors 1 to 7, with and without restart intervals,
  one and three components. With no point transform the plugin was exact on
  every one. No plugin but Pillow's, which applies the point transform, is
  asked for such a file; imagecodecs reads what Pillow cannot.
* **One scan per component** under `imagecodecs.ljpeg_decode`, 2026.11.11,
  which is a default install's decoder: the first scan is read as all three.
  `imagecodecs.jpeg_decode`, libjpeg-turbo, reads them exactly.

**No environment here has the plugin**, so `misread` stands in for it: while
it is in effect a pydicom decode answers with wrong samples, as the plugin
does, so a file that is still given to pydicom comes out wrong.

Names `isocenter.imagecodecs_handler`, `isocenter.io_handlers` and
`isocenter.session`.
"""
import concurrent.futures
import io
import sqlite3
import time
from contextlib import contextmanager

import imagecodecs
import numpy as np
import pydicom
import pytest
from PIL import Image
from pydicom.pixels.decoders.base import Decoder

import isocenter.imagecodecs_handler as h
from isocenter.io_handlers import _decode_pixels
from isocenter.session import DicomSession
from support.decode_doors import (LJPEG, LJPEG_SV1, at_decode_pixels,
                                  at_ingest, at_instance, dataset,
                                  pydicom_answer, same, write)
from support.lossless_jpeg import lossless_jpeg

BASELINE, EXTENDED = "1.2.840.10008.1.2.4.50", "1.2.840.10008.1.2.4.51"

_RNG = np.random.default_rng(1267)
#: Multiples of 4, so a point transform of 1 or 2 loses nothing.
GREY = (_RNG.integers(0, 64, (9, 7)) * 4).astype(np.uint8)
GREY12 = (_RNG.integers(0, 1024, (9, 7)) * 4).astype(np.uint16)
#: Every channel its own samples, so a plane read for another shows.
COLOUR = (_RNG.integers(0, 64, (9, 7, 3)) * 4).astype(np.uint8)
COLOUR16 = (_RNG.integers(0, 16384, (9, 7, 3)) * 4).astype(np.uint16)

JFIF = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
#: Adobe's marker saying the components are YCbCr.
ADOBE_YCC = b"\xff\xee\x00\x0eAdobe\x00\x64\x00\x00\x00\x00\x01"
#: The same marker saying they are not, which Pillow needs to read them.
ADOBE_RGB = ADOBE_YCC[:-1] + b"\x00"


def file_of(ts, samples, streams, bits_stored=None, **header):
    """A dataset under `ts` holding `streams`, described as `samples` is."""
    return dataset(ts, streams, rows=samples.shape[0], cols=samples.shape[1],
                   samples=1 if samples.ndim == 2 else samples.shape[2],
                   bits_allocated=samples.dtype.itemsize * 8,
                   bits_stored=bits_stored,
                   frames=len(streams) if len(streams) > 1 else None, **header)


@pytest.fixture
def misread(monkeypatch):
    """pydicom answers every T.81 decode with wrong samples, and counts them.

    Not one asked of Pillow's plugin by name, which is installed here and
    answers for itself.

    An `ingest()` runs on a one-thread pool in this process, where the
    patch is, as `support.decode_doors.pydicom_cannot` arranges it.
    """
    real, calls = Decoder.as_array, {"n": 0}

    def wrong(self, src, **options):
        if (str(self.UID) not in h.T81_SYNTAXES
                or options.get("decoding_plugin") == "pillow"):
            return real(self, src, **options)
        calls["n"] += 1
        frames = int(src.get("NumberOfFrames", 1) or 1)
        shape = ((frames,) if frames > 1 else ()) + (src.Rows, src.Columns) + (
            (src.SamplesPerPixel,) if src.SamplesPerPixel > 1 else ())
        return (np.full(shape, 77, dtype=f"u{src.BitsAllocated // 8}"),
                {"photometric_interpretation": src.PhotometricInterpretation})

    @contextmanager
    def in_process(_session):
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            yield pool

    monkeypatch.setattr(Decoder, "as_array", wrong)
    monkeypatch.setattr(DicomSession, "_ingest_executor", in_process)
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    return calls


# -- a point transform ------------------------------------------------------

@pytest.mark.parametrize("ts", [BASELINE, EXTENDED, LJPEG, LJPEG_SV1],
                         ids=[".50", ".51", ".57", ".70"])
@pytest.mark.parametrize("samples, precision", [(GREY, 8), (GREY12, 12)],
                         ids=["8-bit", "12-bit"])
def test_pydicom_is_not_asked_for_a_point_transform(misread, ts, samples,
                                                    precision):
    """`.50` and `.51` too: the plugin takes a lossless frame under either."""
    stream = lossless_jpeg(samples, precision, point_transform=2)
    arr, label = _decode_pixels(
        file_of(ts, samples, [stream], bits_stored=precision))
    assert same(arr, samples)
    assert (label, misread["n"]) == ("MONOCHROME2", 0)


@pytest.mark.parametrize("ts", [BASELINE, EXTENDED], ids=[".50", ".51"])
@pytest.mark.parametrize("samples, shape, header", [
    (GREY, {}, {"pixel_representation": 1}),
    (GREY, {}, {"photometric": "PALETTE COLOR"}),
    (COLOUR, {"segments": ADOBE_RGB}, {}),
    (COLOUR, {"segments": ADOBE_RGB, "scan_per_component": True}, {}),
], ids=["signed", "palette", "colour", "colour-scan-per-component"])
def test_pillow_still_reads_what_the_fallback_refuses(misread, ts, samples,
                                                      shape, header):
    """Under `.50`/`.51` the fallback labels unsigned monochrome alone, and
    Pillow applies a point transform, so it is asked (review of #1272)."""
    stream = lossless_jpeg(samples, 8, point_transform=1, **shape)
    arr, label = _decode_pixels(file_of(ts, samples, [stream], **header))
    if header.get("pixel_representation"):
        arr = arr.view(np.uint8)
    assert same(arr, samples)
    assert label == header.get("photometric",
                               "RGB" if samples.ndim == 3 else "MONOCHROME2")
    assert misread["n"] == 0


@pytest.mark.parametrize("ts", [LJPEG, EXTENDED], ids=[".57", ".51"])
@pytest.mark.parametrize("where", ["after-soi", "before-sof", "before-soi"])
def test_a_stray_byte_between_segments_hides_no_point_transform(misread, ts,
                                                                where):
    """The decoders skip it and read on, so the header walk does too."""
    stream = lossless_jpeg(GREY12, 12, point_transform=1)
    at = {"after-soi": 2, "before-sof": stream.index(b"\xff\xc3"),
          "before-soi": 0}[where]
    stray = stream[:at] + b"\x00\x00" + stream[at:]
    assert h.has_a_point_transform(file_of(ts, GREY12, [stray], bits_stored=12))
    if where != "before-soi":
        arr, _label = _decode_pixels(
            file_of(ts, GREY12, [stray], bits_stored=12))
        assert same(arr, GREY12)
    assert misread["n"] == 0


@pytest.mark.parametrize("data, markers", [
    (b"\xff\xd8\xff\xfe\x00\x00\xff\xda", [0xD8, 0xFE, 0xDA]),
    (b"\xff\xd8\xff\xfe\x00\x01\xff\xda", [0xD8, 0xFE, 0xDA]),
    (b"\xff\xd8\xff\x01\xff\xfe\x00\x02\xff\xda", [0xD8, 0x01, 0xFE, 0xDA]),
    (b"\xff\xd8\xff\xd9\xff\xda", [0xD8, 0xD9]),
    (b"\xff\xd8\xff\xfe\x00\x04\xff\xda\xff\xda", [0xD8, 0xFE, 0xDA]),
    (b"\xff\xd8\xff\xfe\x00", [0xD8, 0xFE]),
], ids=["length-0", "length-1", "tem-has-no-length", "ends-at-eoi",
        "payload", "cut"])
def test_the_walk_finds_the_markers_a_decoder_does(data, markers):
    # pylint: disable-next=protected-access
    assert [marker for marker, _at in h._t81_markers(data)] == markers


def test_fragments_that_cannot_be_walked_hold_no_point_transform():
    """The decode that follows refuses them, so this must not raise."""
    ds = file_of(LJPEG, GREY, [lossless_jpeg(GREY, 8, point_transform=1)])
    ds.PixelData = b"not a sequence of items"
    assert h.has_a_point_transform(ds) is False


def test_a_run_of_ff_bytes_costs_one_pass():
    """Fill bytes to the end of a frame: 40 s for 100 kB when each `FF`
    started a search of its own (review of #1272)."""
    stream = lossless_jpeg(COLOUR, 8, scan_per_component=True)
    cut = stream[:stream.index(b"\xff\xda") + 20] + b"\xff" * 100_000
    began = time.monotonic()
    h.has_a_point_transform(file_of(LJPEG, COLOUR, [cut]))
    assert time.monotonic() - began < 5


@pytest.mark.parametrize("door", ["ingest", "decode", "instance"])
def test_every_door_reads_a_point_transform_exactly(tmp_path, misread, door):
    stream = lossless_jpeg(COLOUR, 8, point_transform=1)
    path = write(tmp_path, file_of(LJPEG_SV1, COLOUR, [stream]))
    if door == "ingest":
        got = at_ingest(tmp_path, path)
        assert (got["failure"], got["rows"]) == (None, [])
        arr = got["array"]
    else:
        arr, _label = (at_decode_pixels if door == "decode"
                       else at_instance)(path)
    assert same(arr, COLOUR)
    assert misread["n"] == 0


def test_a_point_transform_in_a_later_frame_is_seen(misread):
    plain, shifted = GREY, GREY[::-1].copy()
    ds = file_of(LJPEG, GREY, [lossless_jpeg(plain, 8),
                               lossless_jpeg(shifted, 8, point_transform=2)])
    arr, _label = _decode_pixels(ds)
    assert same(arr, np.stack([plain, shifted]))
    assert misread["n"] == 0


@pytest.mark.parametrize("restart_rows", [0, 2], ids=["", "restarts"])
def test_a_point_transform_in_a_later_scan_is_seen(misread, restart_rows):
    """Each scan states its own; the first one's 0 does not speak for the rest."""
    stream = lossless_jpeg(COLOUR, 8, point_transform=(0, 0, 2),
                           scan_per_component=True, restart_rows=restart_rows)
    arr, _label = _decode_pixels(file_of(LJPEG, COLOUR, [stream]))
    assert same(arr, COLOUR)
    assert misread["n"] == 0


def _a_comment_holding_a_scan_header():
    """COM whose text is an SOF3 and an SOS with a point transform of 5."""
    text = (b"\xff\xc3\x00\x0b\x08\x00\x09\x00\x07\x01\x01\x11\x00"
            b"\xff\xda\x00\x08\x01\x01\x00\x01\x00\x05")
    return b"\xff\xfe" + (len(text) + 2).to_bytes(2, "big") + text


def _progressive():
    """A DCT stream, whose scans' `Al` is successive approximation instead."""
    out = io.BytesIO()
    Image.fromarray(np.tile(np.arange(64, dtype=np.uint8), (64, 1))).save(
        out, "JPEG", progressive=True, quality=90)
    return out.getvalue()


@pytest.mark.parametrize("ts, samples, stream", [
    (LJPEG_SV1, GREY, lossless_jpeg(GREY, 8)),
    (LJPEG_SV1, GREY, lossless_jpeg(GREY, 8, restart_rows=2)),
    (LJPEG, COLOUR, lossless_jpeg(COLOUR, 8, scan_per_component=True)),
    (LJPEG, GREY, lossless_jpeg(
        GREY, 8, segments=_a_comment_holding_a_scan_header())),
    (BASELINE, np.zeros((64, 64), np.uint8), _progressive()),
], ids=["plain", "restarts", "scan-per-component", "comment", "progressive"])
def test_pydicom_is_still_asked_for_every_other_file(misread, ts, samples,
                                                     stream):
    """The ruling: only a point transform leaves pydicom's route."""
    arr, _label = _decode_pixels(file_of(ts, samples, [stream]))
    assert misread["n"] == 1
    assert (arr == 77).all()


def test_the_progressive_stream_has_a_scan_with_a_non_zero_al():
    """Or the case above would not tell the frame type from the `Al`."""
    data, at, lows = _progressive(), 0, []
    while (at := data.find(b"\xff\xda", at)) != -1:
        lows.append(data[at + 4 + 1 + 2 * data[at + 4] + 2] & 0x0F)
        at += 2
    assert b"\xff\xc2" in data and any(lows)


def test_a_refusal_says_pydicom_was_not_asked(misread):
    """YBR has no row in the fallback's table, so this file is refused."""
    ds = file_of(LJPEG, COLOUR, [lossless_jpeg(COLOUR, 8, point_transform=1)],
                 photometric="YBR_FULL")
    with pytest.raises(RuntimeError) as refused:
        _decode_pixels(ds)
    words = str(refused.value)
    assert words.startswith(
        "pydicom was not asked to decode this file: a lossless JPEG scan in "
        "it has a point transform, which a plugin pydicom can use "
        "(pylibjpeg-libjpeg) reads as other samples; imagecodecs could not "
        "decode it: its declared colour space 'YBR_FULL' is not one")
    assert type(refused.value) is RuntimeError  # pylint: disable=unidiomatic-typecheck
    assert misread["n"] == 0


def test_a_header_pydicom_refuses_keeps_pydicoms_words(misread):
    ds = file_of(LJPEG, GREY, [lossless_jpeg(GREY, 8, point_transform=1)],
                 drop=("BitsStored",))
    with pytest.raises(AttributeError, match=r"\(0028,0101\) 'Bits Stored'"):
        _decode_pixels(ds)


# -- one scan per component -------------------------------------------------

@pytest.mark.parametrize("shape", [
    {}, {"restart_rows": 2}, {"point_transform": 2},
    {"restart_rows": 1, "point_transform": 1},
], ids=["plain", "restarts", "point-transform", "both"])
@pytest.mark.parametrize("samples, precision", [(COLOUR, 8), (COLOUR16, 16)],
                         ids=["8-bit", "16-bit"])
def test_one_scan_per_component_is_exported_exactly(tmp_path, samples,
                                                    precision, shape):
    """Through a real `ingest()`, export and report, as a default install runs."""
    stream = lossless_jpeg(samples, precision, scan_per_component=True, **shape)
    path = write(tmp_path, file_of(LJPEG_SV1, samples, [stream]))
    db, out, report = tmp_path / "s.db", tmp_path / "out", tmp_path / "r.md"
    with DicomSession(persistence_file=str(db)) as session:
        summary = session.ingest(str(tmp_path / "one"))
        assert not summary.failures, summary.failures
        # Uncompressed, so pydicom alone reads the 16-bit colour export.
        session.export(str(out), format="dicom", use_compression=False)
        session.generate_report(str(report))
    (written,) = out.rglob("*.dcm")
    exported, label = pydicom_answer(written)
    assert same(exported, samples)
    assert label == "RGB"
    with sqlite3.connect(db) as conn:
        assert not conn.execute(
            "SELECT details FROM audit_log WHERE action_type IN "
            "('WARNING', 'DATA_LOSS', 'ERROR')").fetchall()
    (grade,) = [line for line in report.read_text(encoding="utf-8").splitlines()
                if "Validation Status" in line]
    assert "PASS" in grade
    assert at_instance(path)[0].tolist() == samples.tolist()


@pytest.mark.parametrize("segments", [JFIF, ADOBE_YCC],
                         ids=["jfif", "adobe-ycc"])
@pytest.mark.parametrize("samples, precision", [
    (COLOUR, 8), (COLOUR16 // 16, 12), (COLOUR16, 16)],
                         ids=["8-bit", "12-bit", "16-bit"])
def test_a_marker_that_says_ycbcr_converts_nothing(samples, precision,
                                                   segments):
    """The header's RGB is kept, as `ljpeg_decode` keeps it for one scan.

    libjpeg-turbo given no colour spaces refuses such a frame. Asked of
    the fallback itself: pydicom with a plugin reads a JFIF marker as
    YCbCr and converts (#1271).
    """
    ds = file_of(LJPEG, samples, [lossless_jpeg(
        samples, precision, scan_per_component=True, segments=segments)])
    assert same(h.decode_declared_frames(ds, 1), samples)


@pytest.mark.parametrize("scans", [((0, 1), (2,)), ((0,), (1, 2)),
                                   ((2,), (1,), (0,))],
                         ids=["2+1", "1+2", "reversed"])
def test_any_split_into_scans_is_read_exactly(scans):
    ds = file_of(LJPEG, COLOUR, [lossless_jpeg(COLOUR, 8, scans=scans)])
    assert same(h.decode_declared_frames(ds, 1), COLOUR)


def test_a_stray_byte_does_not_hide_a_scan_per_component():
    stream = lossless_jpeg(COLOUR, 8, scan_per_component=True)
    ds = file_of(LJPEG, COLOUR, [stream[:2] + b"\x00\x00" + stream[2:]])
    assert same(h.decode_declared_frames(ds, 1), COLOUR)


def test_the_decoder_for_one_scan_holding_all_components_is_unchanged(
        monkeypatch):
    """Monochrome and interleaved colour stay with `ljpeg_decode`."""
    monkeypatch.setattr(imagecodecs, "jpeg_decode", None)
    for samples in (GREY, COLOUR):
        ds = file_of(LJPEG, samples, [lossless_jpeg(samples, 8)])
        assert same(h.decode_declared_frames(ds, 1), samples)


def test_a_stream_cut_short_is_refused_not_filled():
    """libjpeg-turbo returns an image for this one, with samples it never held.

    Asked of the fallback itself: an installed plugin decodes it (#1271).
    """
    whole = lossless_jpeg(COLOUR, 8, scan_per_component=True)
    cut = whole[:len(whole) - 12]
    assert imagecodecs.jpeg_decode(cut).shape == COLOUR.shape
    with pytest.raises(ValueError, match="ends without an EOI marker"):
        h.decode_declared_frames(file_of(LJPEG, COLOUR, [cut]), 1)


def test_a_codec_module_that_does_not_load_is_the_one_named(monkeypatch):
    """`_jpeg`, which reads this stream, not `_ljpeg`, which the syntax names."""
    def unloadable(*_args, **_kwargs):
        raise imagecodecs.DelayedImportError("jpeg_decode")
    monkeypatch.setattr(imagecodecs, "jpeg_decode", unloadable)
    ds = file_of(LJPEG, COLOUR,
                 [lossless_jpeg(COLOUR, 8, scan_per_component=True)])
    with pytest.raises(h.ImagecodecsUnavailable, match=r"imagecodecs\._jpeg ") \
            as refused:
        h.decode_declared_frames(ds, 1)
    assert refused.value.codec_module == "_jpeg"


def test_a_sample_above_the_declared_precision_is_kept():
    """As `ljpeg_decode` keeps it, so ingest's #622 row can name it."""
    samples = COLOUR16 // 16 + 4096
    moved = samples.astype(np.int64) + (1 << 15) - (1 << 11)
    stream = bytearray(lossless_jpeg(moved, 16, scan_per_component=True))
    stream[stream.index(b"\xff\xc3") + 4] = 12
    ds = file_of(LJPEG, samples.astype(np.uint16), [bytes(stream)],
                 bits_stored=16)
    assert same(h.decode_declared_frames(ds, 1), samples.astype(np.uint16))
