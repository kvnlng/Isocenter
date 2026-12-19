"""Lossless JPEG (SOF3) streams `imagecodecs.ljpeg_encode` does not write.

Two shapes. `under_declared_ljpeg` writes samples that exceed the precision
the stream declares: `imagecodecs.ljpeg_encode(samples, bitspersample=12)`
wrote them until imagecodecs 2026.11.11 (liblj92 2026.11.11), which refuses
samples above 4095 with `LJ92_ERROR_TOO_WIDE`. Files of that shape are read
all the same. `lossless_jpeg` writes restart intervals, a point transform and
colour in one scan or in one per component, for which `ljpeg_encode` has no
argument.
"""
import struct

import imagecodecs
import numpy as np


def under_declared_ljpeg(samples, precision):
    """`samples` as a one-component SOF3 stream declaring `precision` bits.

    A lossless JPEG codes each sample as its difference from a prediction,
    and only the first prediction, 2^(precision-1), names the precision
    (T.81 H.1.2.1). `ljpeg_encode` uses predictor 6, `Rb + ((Ra - Rc) >> 1)`,
    and adding one constant to every sample adds it to that prediction too,
    so no other difference moves. The stream that declares `precision` is
    therefore the 16-bit stream of the samples moved up by the gap between
    the two first predictions, with the precision byte of its frame header
    rewritten.

    **Only while no moved sample passes 65535**, which is asserted: one that
    wrapped would change the differences around it, because the shift in the
    predictor does not commute with the wrap. Inside that bound the stream
    is byte for byte what `ljpeg_encode(samples, bitspersample=precision)`
    wrote on 2026.8.16 for the arrays the tests use.

    Args:
        samples (np.ndarray): 2-D samples, 0 and up, whose maximum plus
            `2^15 - 2^(precision-1)` is at most 65535.
        precision (int): What the frame header is to declare, 2 to 16.

    Returns:
        bytes: The codestream.
    """
    gap = (1 << 15) - (1 << (precision - 1))
    moved = samples.astype(np.int64) + gap
    assert samples.min() >= 0 and moved.max() <= 0xFFFF, (
        "a moved sample would wrap, and the stream would not be the one "
        "that declares this precision")
    stream = bytearray(imagecodecs.ljpeg_encode(moved.astype(np.uint16),
                                                bitspersample=16))
    frame_header = stream.index(b"\xff\xc3")
    # Marker, two bytes of length, then the sample precision.
    assert stream[frame_header + 4] == 16
    stream[frame_header + 4] = precision
    return bytes(stream)


def lossless_jpeg(samples, precision, *, restart_rows=0, point_transform=0,
                  scan_per_component=False, scans=None, segments=b""):
    """`samples` as an SOF3 stream, predictor 1, from T.81 Annex H.

    Args:
        samples (np.ndarray): 2-D samples, or 3-D with the components last,
            of at most `precision` bits. Under a point transform of n,
            multiples of 2^n, or the stream cannot give them back.
        precision (int): What the frame header declares.
        restart_rows (int): Rows in one restart interval; 0 writes none. (A
            lossless restart interval is a whole number of rows, H.1.1.)
        point_transform (int or sequence): The scan header's `Al`: the
            decoder shifts each reconstructed sample left by it. A sequence
            gives each component its own, which needs a scan for each.
        scan_per_component (bool): One scan for each component (T.81 calls
            it non-interleaved), where False writes one scan holding all.
        scans (sequence): The components of each scan, such as
            `((0, 1), (2,))`, in place of `scan_per_component`.
        segments (bytes): Marker segments to put straight after SOI.

    Returns:
        bytes: The codestream, padded to an even length.
    """
    rows, cols = samples.shape[:2]
    planes = samples.reshape(rows, cols, -1).astype(np.int64)
    count = planes.shape[2]
    transforms = ([point_transform] * count if isinstance(point_transform, int)
                  else list(point_transform))
    assert len(transforms) == count
    if scans is None:
        scans = ([[k] for k in range(count)] if scan_per_component
                 else [list(range(count))])
    assert all(len({transforms[k] for k in scan}) == 1 for scan in scans)
    coded = [planes[..., k] >> transforms[k] for k in range(count)]
    # One Huffman table: each of the 17 difference categories is its own
    # number in 5 bits. None is all ones, which T.81 C.2 reserves.
    table = bytes([0, 0, 0, 0, 17] + [0] * 11) + bytes(range(17))
    stream = b"\xff\xd8" + segments
    stream += b"\xff\xc4" + struct.pack(">HB", 3 + len(table), 0) + table
    stream += b"\xff\xc3" + struct.pack(">HBHHB", 8 + 3 * count, precision,
                                        rows, cols, count)
    stream += b"".join(bytes([k + 1, 0x11, 0]) for k in range(count))
    if restart_rows:
        stream += b"\xff\xdd" + struct.pack(">HH", 4, restart_rows * cols)

    def interval(components, first, last):
        bits = ""
        for row in range(first, last):
            for col in range(cols):
                for k in components:
                    if col:
                        predicted = coded[k][row, col - 1]
                    elif row > first:
                        predicted = coded[k][row - 1, col]
                    else:
                        predicted = 1 << (precision - transforms[k] - 1)
                    # Taken modulo 2^16, into -32767..32768 (H.1.2.1).
                    difference = int(coded[k][row, col] - predicted)
                    difference = (difference + 32767) % 65536 - 32767
                    category = abs(difference).bit_length()
                    bits += format(category, "05b")
                    # Category 16 is 32768 alone, and has no further bits.
                    if 0 < category < 16:
                        low = difference if difference > 0 else (
                            difference + (1 << category) - 1)
                        bits += format(low, f"0{category}b")
        bits += "1" * (-len(bits) % 8)
        packed = int(bits, 2).to_bytes(len(bits) // 8, "big")
        return packed.replace(b"\xff", b"\xff\x00")

    step = restart_rows or rows
    for components in scans:
        stream += b"\xff\xda" + struct.pack(">HB", 6 + 2 * len(components),
                                            len(components))
        stream += b"".join(bytes([k + 1, 0]) for k in components)
        stream += bytes([1, 0, transforms[components[0]]])
        for number, first in enumerate(range(0, rows, step)):
            if number:
                stream += bytes([0xFF, 0xD0 + (number - 1) % 8])
            stream += interval(components, first, min(first + step, rows))
    stream += b"\xff\xd9"
    return stream + b"\x00" * (len(stream) % 2)
