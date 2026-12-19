"""A lossless JPEG frame with no end marker is refused at every door (#1271).

A stream cut short was ingested with the missing part made up, no row and a
`PASS` grade, where `docs/codecs.md` said it was refused. lj92, behind
`imagecodecs.ljpeg_decode`, reads past the end of the data as zero bits.
Whether that is an error depends on the stream's Huffman table, and for
the `.70` files DCMTK's `dcmcjpeg` wrote, it was not once the scan began. The
`pylibjpeg-libjpeg` plugin fills the missing part too, so the refusal is
made before pydicom is asked (owner ruling 2026-12-19).

A Baseline or Extended frame with no end marker is not refused for that: a
default install reads one that lost the marker alone, exactly, where zero
padding follows. Pillow refuses the ones that lost data, so it is the one
plugin asked, and `imagecodecs` after it; the `pylibjpeg-libjpeg` plugin
returned an image for most of them (owner ruling 2026-12-19).

Names `isocenter.imagecodecs_handler`, `isocenter.io_handlers` and
`isocenter.session`.
"""
import imagecodecs
import numpy as np
import pytest
from pydicom.encaps import encapsulate
from pydicom.pixels.decoders.base import Decoder

import isocenter.imagecodecs_handler as h
from isocenter.io_handlers import _decode_pixels
from support.decode_doors import (LJPEG, LJPEG_SV1, at_decode_pixels,
                                  at_ingest, at_instance, dataset, same, write)
from support.lossless_jpeg import lossless_jpeg

BASELINE, EXTENDED = "1.2.840.10008.1.2.4.50", "1.2.840.10008.1.2.4.51"
EOI = b"\xff\xd9"
_RNG = np.random.default_rng(1271)
GREY = _RNG.integers(0, 256, (16, 12)).astype(np.uint8)
COLOUR = _RNG.integers(0, 256, (16, 12, 3)).astype(np.uint8)
WORDS = "has no end marker (EOI), so it was cut short"


def _cut(stream, part):
    at = int(len(stream) * part)
    return stream[:at - at % 2]


def file_of(ts, samples, streams, **header):
    return dataset(ts, streams, rows=samples.shape[0], cols=samples.shape[1],
                   samples=1 if samples.ndim == 2 else 3, bits_allocated=8,
                   frames=len(streams) if len(streams) > 1 else None, **header)


@pytest.mark.parametrize("part", [0.3, 0.6, 0.97])
@pytest.mark.parametrize("ts", [BASELINE, EXTENDED, LJPEG, LJPEG_SV1],
                         ids=[".50", ".51", ".57", ".70"])
@pytest.mark.parametrize("samples, shape", [
    (GREY, {}), (GREY, {"restart_rows": 2}), (COLOUR, {}),
    (COLOUR, {"scan_per_component": True}),
], ids=["grey", "restarts", "colour", "scan-per-component"])
def test_a_stream_cut_short_is_refused(samples, shape, ts, part):
    cut = _cut(lossless_jpeg(samples, 8, **shape), part)
    with pytest.raises(RuntimeError) as refused:
        _decode_pixels(file_of(ts, samples, [cut]))
    assert WORDS in str(refused.value)


def test_the_decoder_alone_returns_an_image_for_it():
    """Or the refusal would be the decoder's, and the tests say nothing."""
    cut = _cut(lossless_jpeg(GREY, 8), 0.5)
    decoded = imagecodecs.ljpeg_decode(cut)
    assert decoded.shape == GREY.shape and not np.array_equal(decoded, GREY)


def test_every_door_refuses_it(tmp_path, monkeypatch):
    monkeypatch.setenv("ISOCENTER_FORCE_THREADS", "1")
    path = write(tmp_path, file_of(
        LJPEG_SV1, GREY, [_cut(lossless_jpeg(GREY, 8), 0.5)]))
    for door in (at_decode_pixels, at_instance):
        answer = door(path)
        assert isinstance(answer, RuntimeError) and WORDS in str(answer), answer
    got = at_ingest(tmp_path, path)
    assert got["array"] is None
    assert WORDS in got["failure"]


def test_pydicom_is_not_asked_for_it(monkeypatch):
    """A plugin returns an image for it, so there would be no error to catch."""
    asked = []
    monkeypatch.setattr(Decoder, "as_array",
                        lambda self, src, **kw: asked.append(self.UID))
    with pytest.raises(RuntimeError, match="end marker"):
        _decode_pixels(file_of(LJPEG, GREY, [_cut(lossless_jpeg(GREY, 8), 0.5)]))
    assert not asked


def test_the_frame_cut_short_is_named():
    whole = lossless_jpeg(GREY, 8)
    with pytest.raises(RuntimeError, match=r"frame 2 of 3 has no end marker"):
        _decode_pixels(file_of(LJPEG, GREY, [whole, _cut(whole, 0.5), whole]))


def test_a_stream_that_lost_only_its_end_marker_is_refused():
    """The ruling's cost: every sample of this one could still be read."""
    stream = lossless_jpeg(GREY, 8).rstrip(b"\x00")
    assert stream.endswith(EOI)
    stream = stream[:-2] + b"\x00" * (len(stream) % 2)
    assert np.array_equal(imagecodecs.ljpeg_decode(stream), GREY)
    with pytest.raises(RuntimeError, match="end marker"):
        _decode_pixels(file_of(LJPEG, GREY, [stream]))


def test_an_end_marker_inside_an_earlier_segment_is_not_the_streams():
    """A thumbnail in an APPn segment ends in an EOI of its own."""
    thumbnail = b"\xff\xe1\x00\x08" + b"\xff\xd8\x00\x00" + EOI
    whole = lossless_jpeg(GREY, 8, segments=thumbnail)
    assert same(_decode_pixels(file_of(LJPEG, GREY, [whole]))[0], GREY)
    with pytest.raises(RuntimeError, match="end marker"):
        _decode_pixels(file_of(LJPEG, GREY, [_cut(whole, 0.6)]))


def _comment_between_scans(stream):
    """The stream with a comment that holds `FF D9` before its second scan."""
    at = stream.index(b"\xff\xda", stream.index(b"\xff\xda") + 2)
    return stream[:at] + b"\xff\xfe\x00\x06ab" + EOI + stream[at:]


def test_an_end_marker_inside_a_segment_between_scans_is_not_the_streams():
    whole = _comment_between_scans(
        lossless_jpeg(COLOUR, 8, scan_per_component=True))
    with pytest.raises(RuntimeError, match="end marker"):
        _decode_pixels(file_of(LJPEG, COLOUR, [_cut(whole, 0.8)]))
    arr, _label = _decode_pixels(file_of(
        LJPEG, COLOUR, [whole + b"\x00" * (len(whole) % 2)]))
    assert same(arr, COLOUR)


def _joined(ts, streams, frames):
    """A file with no offset table and more fragments than frames."""
    ds = file_of(ts, GREY, streams)
    ds.PixelData = encapsulate(streams, has_bot=False)
    ds["PixelData"].is_undefined_length = True
    ds.NumberOfFrames = frames
    return ds


@pytest.mark.parametrize("frames", [1, 2])
@pytest.mark.parametrize("cut_at", ["in-the-scan", "before-the-scan"])
def test_a_stream_joined_on_after_a_cut_one_does_not_close_it(frames, cut_at):
    """pydicom joins fragments where they outnumber the frames."""
    whole = lossless_jpeg(GREY, 8)
    whole += b"\x00" * (len(whole) % 2)
    cut = _cut(whole, 0.5)
    if cut_at == "before-the-scan":
        cut = _until_the_scan(whole)
        cut += b"\x00" * (len(cut) % 2)
    ds = _joined(LJPEG, [cut] + [whole] * frames, frames)
    with pytest.raises(RuntimeError, match="end marker"):
        _decode_pixels(ds, allow_excess_frames=False)


def test_only_the_first_frame_cut_short_is_named():
    whole = lossless_jpeg(GREY, 8)
    whole += b"\x00" * (len(whole) % 2)
    cut = _cut(whole, 0.5)
    with pytest.raises(RuntimeError, match=r"frame 2 of 3 has no end marker"):
        _decode_pixels(file_of(LJPEG, GREY, [whole, cut, cut]))


def test_a_stray_byte_before_the_frame_header_does_not_hide_a_cut():
    """The decoders skip it and read on, so the header walk does too."""
    cut = _cut(lossless_jpeg(GREY, 8), 0.6)
    with pytest.raises(RuntimeError, match="end marker"):
        _decode_pixels(file_of(LJPEG, GREY, [cut[:2] + b"\x00\x00" + cut[2:]]))


@pytest.mark.parametrize("tail", [b"", b"\x00\x00", b"\xff\xff", b"junk"],
                         ids=["none", "zeros", "ff", "other"])
def test_bytes_after_the_end_marker_are_not_a_cut(tail):
    stream = lossless_jpeg(GREY, 8).rstrip(b"\x00")
    stream += b"\x00" * (len(stream) % 2) + tail
    assert same(_decode_pixels(file_of(LJPEG, GREY, [stream]))[0], GREY)


def _dct(samples):
    return imagecodecs.jpeg8_encode(samples, level=90)


@pytest.fixture
def filled_in(monkeypatch):
    """Every plugin but Pillow's answers with an image, as the plugin does."""
    real, calls = Decoder.as_array, []

    def as_array(self, src, **options):
        if options.get("decoding_plugin") == "pillow":
            return real(self, src, **options)
        calls.append(str(self.UID))
        return (np.zeros((src.Rows, src.Columns), np.uint8),
                {"photometric_interpretation": src.PhotometricInterpretation})

    monkeypatch.setattr(Decoder, "as_array", as_array)
    return calls


@pytest.mark.parametrize("ts", [BASELINE, EXTENDED], ids=[".50", ".51"])
def test_only_pillow_is_asked_for_a_dct_frame_with_no_end_marker(filled_in, ts):
    with pytest.raises(RuntimeError):
        _decode_pixels(file_of(ts, GREY, [_cut(_dct(GREY), 0.8)]))
    whole, cut = _dct(GREY), _cut(_dct(GREY), 0.8)
    whole += b"\x00" * (len(whole) % 2)
    with pytest.raises(RuntimeError):
        _decode_pixels(file_of(ts, GREY, [whole, cut]))
    assert not filled_in
    _decode_pixels(file_of(ts, GREY, [whole]))
    assert filled_in == [ts]


def test_only_pillow_is_asked_for_a_dct_stream_joined_on_after_a_cut_one(
        filled_in):
    whole = _dct(GREY)
    whole += b"\x00" * (len(whole) % 2)
    with pytest.raises(RuntimeError):
        _decode_pixels(_joined(BASELINE, [_cut(whole, 0.8), whole], 1),
                       allow_excess_frames=False)
    assert not filled_in


def test_a_dct_frame_that_lost_only_its_end_marker_is_still_read(filled_in):
    whole = _dct(GREY)
    want, _label = _decode_pixels(file_of(BASELINE, GREY, [
        whole + b"\x00" * (len(whole) % 2)]))
    assert filled_in.pop() == BASELINE and not want.any()
    lost = whole[:-2] + b"\x00" * (64 + len(whole) % 2)
    arr, _label = _decode_pixels(file_of(BASELINE, GREY, [lost]))
    assert same(arr, imagecodecs.jpeg8_decode(whole))
    assert not filled_in


def _until_the_scan(stream):
    return stream[:stream.index(b"\xff\xda")]


@pytest.mark.parametrize("ts, stream, refused", [
    (LJPEG, _until_the_scan(lossless_jpeg(GREY, 8)), True),
    (LJPEG, _until_the_scan(lossless_jpeg(GREY, 8)) + EOI, False),
    (BASELINE, _cut(imagecodecs.jpeg8_encode(GREY), 0.8), False),
], ids=["cut-before-the-scan", "no-scan-and-closed", "dct"])
def test_only_a_lossless_stream_that_is_not_closed_is_this_refusals(
        ts, stream, refused):
    """The other two are left to the decoders."""
    stream += b"\x00" * (len(stream) % 2)
    ds = file_of(ts, GREY, [stream])
    assert (h.cut_lossless_jpeg_words(ds) is not None) is refused


def test_fragments_that_cannot_be_walked_are_not_this_refusals():
    ds = file_of(LJPEG, GREY, [_cut(lossless_jpeg(GREY, 8), 0.5)])
    ds.PixelData = b"not a sequence of items"
    assert h.cut_lossless_jpeg_words(ds) is None
    ds.file_meta.TransferSyntaxUID = BASELINE
    assert h.has_a_dct_frame_without_eoi(ds) is False


def test_a_header_pydicom_refuses_keeps_pydicoms_words():
    ds = file_of(LJPEG, GREY, [_cut(lossless_jpeg(GREY, 8), 0.5)],
                 drop=("BitsStored",))
    assert h.refusal_before_decode(ds) is None
    with pytest.raises(AttributeError, match="Bits Stored"):
        _decode_pixels(ds)
