"""A lossless JPEG stream whose samples exceed the precision it declares.

`imagecodecs.ljpeg_encode(samples, bitspersample=12)` wrote one for samples
above 4095 until imagecodecs 2026.11.11 (liblj92 2026.11.11), which refuses
it with `LJ92_ERROR_TOO_WIDE`. Files of that shape are read all the same, by
the old decoder and the new one alike, so the tests that need one build it
here, the same way on every version.
"""
import imagecodecs
import numpy as np


def under_declared_ljpeg(samples, precision):
    """`samples` as a one-component SOF3 stream declaring `precision` bits.

    Predictor 1 codes every sample as a difference from the one before it,
    modulo 2^16, and only the first from a constant, 2^(precision-1) (T.81
    H.1.2.1). So the stream that declares `precision` is the 16-bit stream
    of the same samples moved up by the gap between the two constants, with
    the precision byte of its frame header rewritten. Byte for byte what
    `ljpeg_encode(samples, bitspersample=precision)` writes, wherever the
    installed version agrees to write it (measured on 2026.8.16 and
    2026.11.11, precisions 8 to 16).

    Args:
        samples (np.ndarray): 2-D samples, taken modulo 2^16.
        precision (int): What the frame header is to declare, 2 to 16.

    Returns:
        bytes: The codestream.
    """
    gap = (1 << 15) - (1 << (precision - 1))
    moved = ((samples.astype(np.int64) + gap) & 0xFFFF).astype(np.uint16)
    stream = bytearray(imagecodecs.ljpeg_encode(moved, bitspersample=16))
    frame_header = stream.index(b"\xff\xc3")
    # Marker, two bytes of length, then the sample precision.
    assert stream[frame_header + 4] == 16
    stream[frame_header + 4] = precision
    return bytes(stream)
