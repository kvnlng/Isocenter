"""A JPEG-LS frame with no end marker is never a pydicom plugin's (#1273).

A default install refuses a JPEG-LS stream cut short: CharLS, behind
`imagecodecs`, raises. The `pylibjpeg-libjpeg` plugin fills in the missing
part and returns an image with no error, so there was nothing to fall back
from, and the file was ingested with no row. Such a file goes to
`imagecodecs` alone, whatever is installed (owner ruling 2026-12-19).

Names `isocenter.imagecodecs_handler` and `isocenter.io_handlers`.
"""
import imagecodecs
import numpy as np
import pytest
from pydicom.encaps import encapsulate
from pydicom.pixels.decoders.base import Decoder

import isocenter.imagecodecs_handler as h
from isocenter.io_handlers import _decode_pixels
from support.decode_doors import at_ingest, dataset, same, write

JPEGLS, NEAR = "1.2.840.10008.1.2.4.80", "1.2.840.10008.1.2.4.81"
EOI = b"\xff\xd9"
_RNG = np.random.default_rng(1273)
GREY = _RNG.integers(0, 256, (16, 12)).astype(np.uint8)


def _even(stream):
    return stream + b"\x00" * (len(stream) % 2)


WHOLE = _even(imagecodecs.jpegls_encode(GREY))


def _cut(stream, part):
    at = int(len(stream) * part)
    return stream[:at - at % 2]


def file_of(streams, ts=JPEGLS, frames=None):
    frames = frames or len(streams)
    ds = dataset(ts, streams, rows=16, cols=12, bits_allocated=8,
                 frames=frames if frames > 1 else None)
    ds.PixelData = encapsulate(streams, has_bot=False)
    ds["PixelData"].is_undefined_length = True
    return ds


@pytest.fixture
def filled_in(monkeypatch):
    """pydicom answers with an image for any stream, as the plugin does."""
    calls = []

    def as_array(self, src, **_options):
        calls.append(str(self.UID))
        return (np.zeros((src.Rows, src.Columns), np.uint8),
                {"photometric_interpretation": src.PhotometricInterpretation})

    monkeypatch.setattr(Decoder, "as_array", as_array)
    return calls


@pytest.mark.parametrize("ts", [JPEGLS, NEAR], ids=[".80", ".81"])
@pytest.mark.parametrize("streams, frames", [
    ([_even(WHOLE[:WHOLE.index(b"\xff\xda")])], 1),
    ([_cut(WHOLE, 0.3)], 1),
    ([_cut(WHOLE, 0.97)], 1),
    ([WHOLE, _cut(WHOLE, 0.5)], 2),
    ([_cut(WHOLE, 0.5), WHOLE], 1),
], ids=["before-the-scan", "early", "late", "second-frame", "joined-to-a-whole-one"])
def test_a_stream_cut_short_is_refused(filled_in, streams, frames, ts):
    with pytest.raises(RuntimeError, match="no end marker"):
        _decode_pixels(file_of(streams, ts, frames), allow_excess_frames=False)
    assert not filled_in


def test_ingest_refuses_it(tmp_path, monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    got = at_ingest(tmp_path, write(tmp_path, file_of([_cut(WHOLE, 0.5)])))
    assert got["array"] is None
    assert "no end marker" in got["failure"]


def test_an_end_marker_inside_a_segment_is_not_the_streams(filled_in):
    stream = WHOLE[:2] + b"\xff\xfe\x00\x06ab" + EOI + WHOLE[2:]
    with pytest.raises(RuntimeError, match="no end marker"):
        _decode_pixels(file_of([_cut(stream, 0.7)]))
    assert not filled_in


@pytest.mark.parametrize("streams", [
    [WHOLE], [WHOLE, WHOLE], [WHOLE + b"ab\x00\x00"],
], ids=["one", "two", "bytes-after-the-marker"])
def test_a_whole_stream_is_still_pydicoms_first(filled_in, streams):
    _decode_pixels(file_of(streams))
    assert filled_in == [JPEGLS]


def test_escaped_bytes_in_the_scan_are_not_markers():
    """JPEG-LS escapes `FF` with a 0 bit: `FF 01` to `FF 7F` are scan data.

    Read as T.81 markers they would be segments, whose lengths step over
    the end marker of a whole stream.
    """
    noise = _RNG.integers(0, 256, (64, 64)).astype(np.uint8)
    stream = imagecodecs.jpegls_encode(noise)
    scan = stream[stream.index(b"\xff\xda"):-2]
    assert any(scan[at] == 0xFF and 0 < scan[at + 1] < 0x80
               for at in range(2, len(scan) - 1))
    ds = dataset(JPEGLS, [_even(stream)], rows=64, cols=64, bits_allocated=8)
    assert h.has_a_jpeg_ls_frame_without_eoi(ds) is False
    assert same(_decode_pixels(ds)[0], noise)


def test_a_restart_marker_in_the_scan_has_no_length():
    """Read as a segment, its "length" would step over the end marker."""
    at = WHOLE.index(b"\xff\xda") + 12
    stream = WHOLE[:at] + b"\xff\xd0\x7f\x7f" + WHOLE[at:]
    assert h.has_a_jpeg_ls_frame_without_eoi(file_of([stream])) is False


def test_it_answers_for_jpeg_ls_alone_and_never_raises():
    ds = file_of([_cut(WHOLE, 0.5)])
    assert h.has_a_jpeg_ls_frame_without_eoi(ds) is True
    ds.PixelData = b"not a sequence of items"
    assert h.has_a_jpeg_ls_frame_without_eoi(ds) is False
    other = file_of([_cut(WHOLE, 0.5)], "1.2.840.10008.1.2.4.50")
    assert h.has_a_jpeg_ls_frame_without_eoi(other) is False
