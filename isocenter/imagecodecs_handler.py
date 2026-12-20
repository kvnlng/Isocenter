"""A pixel decoder built on `imagecodecs`, and the frame-count check.

`offset_table_frame_count` compares the frame count an encapsulated
`PixelData`'s offset table names -- or, with no table pydicom walks by,
the frames pydicom's walk of the fragments finds, and for native data the
whole frames the element's length holds -- with the one
`NumberOfFrames` declares.
It is shared by `Instance.get_pixel_data`'s file arm, by `ingest_worker`
for the top level, by `_decode_nested_pixels` for an icon, by
`_decode_pixels`' imagecodecs fallback and by
`signed_codestream_refusal`.

**One decoder, behind one door.** `decode_declared_frames` decodes
exactly the frames its caller asks for; that caller --
`io_handlers._decode_with_imagecodecs`, behind `_decode_pixels` -- has
already counted the table and decided whether to drop an excess. Every
door decodes through `_decode_pixels`.

**Signed samples.** `ljpeg_decode` and `jpegls_decode` return the
masked unsigned pattern of every sample; `_decode_frame` sign-extends it
when PixelRepresentation is 1 -- from BitsStored (or a wider stream
precision) for JPEG Lossless, from the stream's own precision for
JPEG-LS -- so the decode returns the signed values the file stores. See
`_sign_extend`.

**JPEG 2000 carries its own signedness.** `jpeg2k_decode` returns
what the codestream's SIZ declares, signed or unsigned, whatever
PixelRepresentation says, so the two can contradict each other.
`_j2k_sample_layout` reads that header and `_decode_frame` acts on the
disagreement: an *unsigned* codestream under PixelRepresentation 1 is
reinterpreted by the header, through the same `_sign_extend`, at the
codestream's own precision; a *signed* codestream under
PixelRepresentation 0 is refused, ahead of any decoder, by
`signed_codestream_refusal`. See `_against_pixel_representation`.

**Colour.** `CONVERTS_TO` is the one table of conversions
this handler makes (8-bit YBR_FULL JPEG-LS to RGB), applied through
`colour_conversion` and `convert_colour` by `_decode_with_imagecodecs`,
which every door reaches. The conversions the codec has already made
(JPEG 2000 YBR_RCT/ICT to RGB) are a relabel only, and live in
`io_handlers._FALLBACK_PHOTOMETRICS` under `_FALLBACK_DECODER_CONVERTS`.

**No offset table.** An *empty* Basic Offset Table with no Extended
Offset Table is legal (PS3.5 A.4) and names no frames. pydicom's decoder
then walks the fragments by their codestreams' end markers and returns
every frame it finds, including frames beyond NumberOfFrames;
`_walked_excess` counts that walk with pydicom's own generator, so such
an excess is reported. RLE has no end marker, so `_rle_fragment_frames`
counts an RLE buffer's fragments as its frames instead, where there are
more of them than declared frames and every one begins an RLE frame
header, and `io_handlers._decode_pixels` is told that count so pydicom
reads them one per frame. Under NumberOfFrames 1, or absent, pydicom
does not walk at all: it joins every fragment into one frame. Where each
fragment is a whole stream of a marker-delimited syntax (start marker to
end marker), `_whole_stream_fragments` counts the fragments as frames,
and the decode is told that count too (#1088). A native 1-bit frame
that is not a whole number of bytes is counted in bits (#1094,
`_native_excess`).

**Limits.** NumberOfFrames 1, or absent, over several fragments with no
table, where the fragments are not each a whole stream: the frames are
read as one joined frame, and no excess is visible. And whole streams
under a populated Basic Offset Table that names one frame: the table
names the frames, and pydicom reads by it.
"""
# Every caller of the frame count goes through `offset_table_frame_count`,
# so none of them can disagree about what a mismatch is. Do not add a
# decode entry point here that skips `_decode_pixels`: it would read files
# ingest refuses, and a mismatch refusal inside the decoder would turn an
# excess ingest means to drop into a rejected file.
import copy
import re
import struct
import sys
from io import BytesIO
from itertools import islice
from typing import NamedTuple, Optional, Tuple, Union

import numpy as np
from pydicom.uid import UID
from pydicom.encaps import (generate_fragmented_frames, generate_fragments,
                            generate_frames, parse_basic_offsets,
                            parse_fragments)
from pydicom.pixels import convert_color_space
from pydicom.pixels.decoders.base import DecodeRunner

from .logger import describe_exception
IMPORT_ERROR = None
try:
    import imagecodecs
except ImportError as e:
    imagecodecs = None
    IMPORT_ERROR = e


def is_available():
    """Whether `imagecodecs` imported.

    When it did not, prints the import failure to stderr.

    Returns:
        bool: True if available, False otherwise.
    """
    if imagecodecs is None:
        # Log to stderr so it appears in logs even if pydicom swallows the handler check
        #
        # `describe_exception`, not `{IMPORT_ERROR}`: a broken install
        # whose `__init__` ends in a bare `raise ImportError` renders as
        # `str()` of nothing, naming neither the type nor a reason. The
        # `if` is not defensive about a missing global: a test may set
        # `imagecodecs` to None on its own, leaving `IMPORT_ERROR` at its
        # import-time None, and `describe_exception(None)` has no type to
        # name. `_unavailable()` below guards the same case.
        reason = (describe_exception(IMPORT_ERROR)
                  if IMPORT_ERROR is not None else "none recorded")
        print(
            f"[isocenter_imagecodecs_handler] NOT AVAILABLE. Import Error: {reason}",
            file=sys.stderr)
        return False
    return True


class ImagecodecsUnavailable(RuntimeError):
    """The fallback was asked to decode, and imagecodecs or one of its codec modules did not import.

    A class of its own so that `Instance.get_pixel_data` can tell a
    missing decoder from a file no decoder reads by what was raised, not
    by words in a message (#623). Its name is spelled in the row a user
    reads (`... could not decode it either: ImagecodecsUnavailable:
    imagecodecs is not available: its import raised ImportError ...`).
    At module level, so it pickles.

    Where imagecodecs imported and the codec module the syntax needs did
    not (#1092), `codec_module` holds that module's name (`"_ljpeg"`), and
    `entities._missing_decoder_words` names it in its advice. It is set
    as an attribute, so it rides `BaseException.__reduce__`'s `__dict__`
    through a pickle with the message.
    """

    #: The imagecodecs extension module that did not load, from
    #: `CODEC_MODULES`, or None when imagecodecs itself did not import.
    codec_module = None


def _unavailable() -> ImagecodecsUnavailable:
    """The one refusal the fallback raises when imagecodecs did not import.

    Callers raise it `from None`: neither the message nor the chain
    carries the import failure's own words.

    Returns:
        ImagecodecsUnavailable: A `RuntimeError` naming the import
        failure's class, and the module it was importing where the
        failure says so (`ImportError.name`); or only "imagecodecs is not
        available" with no recorded import error.
    """
    # **Never the `ImportError`'s message, and never chained from it.**
    # That message is the loader's: a failed `dlopen` names the shared
    # object by its absolute path, under the user's home and environment
    # directory. This text is stored: it reaches the ingest `ERROR` row,
    # `IngestSummary.failures`, the report, and an export's row through
    # the read door, and `describe_exception` would quote a chained cause
    # into each of them again (`(caused by ImportError: ...)`). The class
    # and the module name say what failed; why is on stderr, where
    # `is_available()` prints it, and in `IMPORT_ERROR` -- and
    # `Instance.get_pixel_data`'s advice names the command that shows it.
    # Read at call time, so the module global is what it describes.
    if IMPORT_ERROR is None:
        return ImagecodecsUnavailable("imagecodecs is not available")
    words = f"its import raised {type(IMPORT_ERROR).__name__}"
    # A dotted module name and nothing else: `name` is whatever the
    # raiser passed, and only this shape is known to hold no path. (An
    # empty name has one empty part, which is no identifier.)
    module = getattr(IMPORT_ERROR, "name", None)
    if isinstance(module, str) and all(
            part.isidentifier() for part in module.split(".")):
        words += f" for module {module}"
    return ImagecodecsUnavailable(f"imagecodecs is not available: {words}")


# UID Constants
JPEGLossless = UID("1.2.840.10008.1.2.4.57")
JPEGLosslessSV1 = UID("1.2.840.10008.1.2.4.70")
JPEG2000Lossless = UID("1.2.840.10008.1.2.4.90")
JPEG2000 = UID("1.2.840.10008.1.2.4.91")
JPEGBaseline = UID("1.2.840.10008.1.2.4.50")
JPEGExtended = UID("1.2.840.10008.1.2.4.51")
JPEGLSLossless = UID("1.2.840.10008.1.2.4.80")
JPEGLSLossy = UID("1.2.840.10008.1.2.4.81")
HTJ2KLossless = UID("1.2.840.10008.1.2.4.201")
HTJ2KLosslessRPCL = UID("1.2.840.10008.1.2.4.202")
HTJ2K = UID("1.2.840.10008.1.2.4.203")
RLELossless = UID("1.2.840.10008.1.2.5")

#: The syntaxes whose frames are JPEG 2000 codestreams, and so carry a
#: SIZ marker `_j2k_sample_layout` reads, and the JPEG-LS ones, whose
#: frame header `_jpegls_precision` reads. One set each, so the decode,
#: the signedness gate and ingest's HighBit row cannot disagree about
#: which files have a stream precision.
#:
#: **HTJ2K is a member.** High-Throughput JPEG 2000 (PS3.5 A.4.11)
#: is a JPEG 2000 codestream with another block coder: the same SOC and
#: SIZ, so the same signedness, precision and colour transform. openjpeg's
#: `jpeg2k_decode` reads it exactly -- mono 8/16, signed 16, RGB 8/16 with
#: and without the reversible colour transform. **Not** `htj2k_decode`:
#: openjph returns an RGB stream written without the transform planar,
#: `(3, rows, cols)`, the same samples in another image. Do not "use the
#: matching codec".
J2K_SYNTAXES = frozenset({JPEG2000Lossless, JPEG2000, HTJ2KLossless,
                          HTJ2KLosslessRPCL, HTJ2K})
JPEGLS_SYNTAXES = frozenset({JPEGLSLossless, JPEGLSLossy})

HANDLER_NAME = "isocenter_imagecodecs_handler"

DEPENDENCIES = {
    "imagecodecs": ("http://www.lfd.uci.edu/~gohlke/pythonlibs/#imagecodecs", "imagecodecs"),
}

#: No RLE Lossless, deliberately. No supported imagecodecs has
#: `rle_decode`, and pydicom's own RLE decoder needs no dependency, so
#: `Instance.get_pixel_data()` never needs this handler for it. Do not
#: add it on the strength of `imagecodecs.dicomrle_decode`: that returns
#: planar big-endian bytes, and a second RLE decoder behind one that
#: cannot fail for want of a plugin would have no caller.
SUPPORTED_TRANSFER_SYNTAXES = [
    JPEGLossless,
    JPEGLosslessSV1,
    JPEG2000Lossless,
    JPEG2000,
    JPEGBaseline,
    JPEGExtended,
    JPEGLSLossless,
    JPEGLSLossy,
    HTJ2KLossless,
    HTJ2KLosslessRPCL,
    HTJ2K,
]


#: The imagecodecs extension module each `SUPPORTED_TRANSFER_SYNTAXES`
#: member is decoded with, by `_decode_frame`'s arm for it (#1092). One
#: frame shape leaves its syntax's row: a JPEG Lossless frame coded one scan
#: per component is read with `_jpeg`, and `_decode_scan_per_component`
#: names that module itself (#1267). This
#: library's own table, read by syntax: never parsed out of an error's
#: message (#623) and never read from imagecodecs' private `_ATTRIBUTES`
#: (a test holds the two together). `_jpeg` was `_jpeg8` before
#: imagecodecs 2026.11.11, which `install_requires` does not admit.
CODEC_MODULES = {
    JPEGLossless: "_ljpeg",
    JPEGLosslessSV1: "_ljpeg",
    JPEGBaseline: "_jpeg",
    JPEGExtended: "_jpeg",
    JPEGLSLossless: "_jpegls",
    JPEGLSLossy: "_jpegls",
    **{syntax: "_jpeg2k" for syntax in J2K_SYNTAXES},
}


def _delayed_import_error():
    """imagecodecs' `DelayedImportError`, or `()` where it has none to catch.

    imagecodecs imports its codec modules lazily, at the first call of a
    codec function, and a module that cannot load (a missing shared
    library) raises this, an `ImportError`, from that call. It is the
    installation at fault, not the file, so it gets the installation's
    refusal (#1092).

    Returns:
        type or tuple: Something an `except` clause accepts.
    """
    # Read with `getattr`, and used only when it is an exception class: a
    # test may set `imagecodecs` to a mock, whose attribute is no class,
    # and an `except` naming one raises `TypeError` in place of the codec's
    # own error.
    delayed = getattr(imagecodecs, "DelayedImportError", None)
    if isinstance(delayed, type) and issubclass(delayed, BaseException):
        return delayed
    return ()


def _codec_module_unavailable(transfer_syntax) -> ImagecodecsUnavailable:
    """The refusal for a codec module that did not load, naming it (#1092).

    Raise it `from None`, as `_unavailable()` is raised: the loader's
    own error, which `DelayedImportError` chains, can name an install
    path.

    Args:
        transfer_syntax (UID): The syntax being decoded.

    Returns:
        ImagecodecsUnavailable: With `codec_module` set.
    """
    module = CODEC_MODULES[transfer_syntax]
    refusal = ImagecodecsUnavailable(
        f"imagecodecs is not available: its codec module "
        f"imagecodecs.{module} did not load")
    refusal.codec_module = module
    return refusal


def supports_transfer_syntax(transfer_syntax):
    """Whether this handler decodes the transfer syntax.

    Args:
        transfer_syntax (UID): The Transfer Syntax UID.

    Returns:
        bool: True if supported.
    """
    return transfer_syntax in SUPPORTED_TRANSFER_SYNTAXES


#: What `offset_table_frame_count` returns: ``(table_frames,
#: declared_frames, declared_raw, table_name)``. ``declared_raw`` is
#: NumberOfFrames as the file states it -- an int, ``""`` when the element
#: is present and empty, None when it is absent. ``table_name`` is a
#: string, or a `NativeBits` or `WholeStreams` marker.
FrameCount = Tuple[int, int, Optional[Union[int, str]], Union[str, tuple]]


def extended_offsets(ds) -> Optional[Tuple[bytes, bytes]]:
    """The Extended Offset Table exactly as pydicom's decoder walks by it.

    Pass the result as `generate_frames(..., extended_offsets=)` on every
    walk, so the walk reads the frames the decoder reads.

    Args:
        ds (pydicom.Dataset): The dataset.

    Returns:
        Optional[Tuple[bytes, bytes]]: ``(ExtendedOffsetTable,
        ExtendedOffsetTableLengths)``, or None when the decoder walks the
        fragments without one: either element absent, not bytes, empty,
        or the two of different lengths.
    """
    # pydicom takes the table when both elements are present
    # (`pixels.utils._as_options`) and then drops it when their lengths
    # differ (`DecodeRunner._validate_options`, with a warning), so both
    # halves are asked here. A walk without the table finds frames by
    # searching for each codestream's end, and on a file whose table and
    # fragments disagree -- a fragment no frame names, which PS3.3
    # C.7.6.3 does not allow under an EOT but pydicom decodes by the table
    # all the same -- that search reads different frames from the ones the
    # decoder reads. Walking by a mismatched pair pydicom ignores would be
    # just as wrong, which is why the length check is here and not left to
    # `generate_frames`.
    #
    # Membership first, as pydicom asks it, so a stand-in dataset that
    # answers every attribute is not read as carrying a table. `ds.get`
    # hands back the raw bytes rather than a DataElement (pydicom 3.0.2);
    # the `getattr` takes either. An empty table names no frame, and is
    # read as none.
    if ("ExtendedOffsetTable" not in ds
            or "ExtendedOffsetTableLengths" not in ds):
        return None
    eot = ds.get("ExtendedOffsetTable")
    lengths = ds.get("ExtendedOffsetTableLengths")
    eot = getattr(eot, "value", eot)
    lengths = getattr(lengths, "value", lengths)
    if (not isinstance(eot, (bytes, bytearray))
            or not isinstance(lengths, (bytes, bytearray))
            or not eot or len(eot) != len(lengths)):
        return None
    return bytes(eot), bytes(lengths)


def _drops_the_table(ds) -> bool:
    """Does pydicom's decoder ignore this Extended Offset Table and read on?

    Asked only of a table `extended_offsets` has already declined, so the
    Lengths element is what is left to ask: where it holds bytes they are
    of another length, which is the one shape pydicom drops with a
    warning and then decodes without (`DecodeRunner._validate_options`,
    3.0.2). Narrower than `extended_offsets(ds) is None`, which is also
    true of a Lengths element read from a file as empty (it holds no
    value, and pydicom raises `TypeError: object of type 'NoneType' has
    no len()`) or absent (`AttributeError`): pydicom does not read those
    files, so nothing defers to it for them.

    Args:
        ds (pydicom.Dataset): A dataset holding a non-empty
            `ExtendedOffsetTable` that `extended_offsets` returns None
            for.

    Returns:
        bool: Whether the decoder walks the fragments without the table.
    """
    lengths = ds.get("ExtendedOffsetTableLengths")
    lengths = getattr(lengths, "value", lengths)
    return isinstance(lengths, (bytes, bytearray))


def ragged_offset_table_words(ds) -> Optional[str]:
    """The refusal for an Extended Offset Table that is no whole number of offsets.

    Only for a table pydicom's decoder walks by (`extended_offsets`) in
    an encapsulated file. Each offset is 8 bytes, so a 12-byte table
    names no whole number of frames; pydicom unpacks it and fails in
    `struct`'s words (`error: unpack requires a buffer of 8 bytes`), and
    `12 // 8` is not a count to compare NumberOfFrames with (#621). A
    table pydicom drops is never refused for its length: its offsets say
    nothing about the frames the decoder reads. Never raises.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        Optional[str]: One sentence naming the table's length, for the
        `RuntimeError` `io_handlers._decode_pixels` raises, or None.
    """
    # Encapsulated only: pydicom takes no table for native data, so the
    # two elements on a native file are read by nothing.
    try:
        if not ds.file_meta.TransferSyntaxUID.is_encapsulated:
            return None
        walked_by = extended_offsets(ds)
    except Exception:  # pylint: disable=broad-except
        return None
    if walked_by is None or len(walked_by[0]) % 8 == 0:
        return None
    # pydicom validates the header before it unpacks the table, and names
    # the element it refuses; this is made before pydicom is asked, so it
    # must not answer first for such a header (`bit_packed_excess_words`
    # asks the same, for the same reason).
    if _pydicom_refuses_the_header(ds):
        return None
    # A length only: no byte of the table, and none of the two substrings
    # `Instance.get_pixel_data` once routed on.
    length = len(walked_by[0])
    return (f"Extended Offset Table is {length} "
            f"{'byte' if length == 1 else 'bytes'} long, "
            f"which is not a whole number of 8-byte offsets, so it names no "
            f"whole number of frames.")


def _lengths_not_stated(ds) -> Optional[Tuple[bytes, str]]:
    """``(table, "empty" | "absent")`` for a table whose Lengths pydicom fails on.

    An encapsulated file whose Extended Offset Table holds bytes beside
    an Extended Offset Table Lengths element that is absent, or holds no
    value (a zero-length element read from a file is None). pydicom's
    decoder takes the table whenever it is present and fails on such a
    Lengths element in CPython's words (`TypeError: object of type
    'NoneType' has no len()`, `AttributeError: ... no attribute
    'ExtendedOffsetTableLengths'`). A Lengths element holding bytes of
    any length is not this shape: pydicom walks by it, or drops the table
    and reads on (`_drops_the_table`), and so does a `b""` set in memory.
    None otherwise. Never raises.
    """
    try:
        if not ds.file_meta.TransferSyntaxUID.is_encapsulated:
            return None
        if "ExtendedOffsetTable" not in ds:
            return None
        table = ds.get("ExtendedOffsetTable")
        table = getattr(table, "value", table)
        if not isinstance(table, (bytes, bytearray)) or not table:
            return None
        if "ExtendedOffsetTableLengths" not in ds:
            return bytes(table), "absent"
        lengths = ds.get("ExtendedOffsetTableLengths")
        lengths = getattr(lengths, "value", lengths)
    except Exception:  # pylint: disable=broad-except
        return None
    return (bytes(table), "empty") if lengths is None else None


def missing_lengths_words(ds) -> Optional[str]:
    """The refusal for an Extended Offset Table with no Lengths to read it by (#1086).

    The file stays refused (owner ruling of 2026-11-22, Q14): pydicom
    fails on it, and reading it without the table would put frames into
    the export from a table the file says to read them by. Only the
    words change, from CPython's to a sentence naming both elements
    (`_lengths_not_stated`). Never raises.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        Optional[str]: One sentence of numbers and element names, for the
        `RuntimeError` `io_handlers._decode_pixels` raises, or None: not
        this shape, or a header pydicom refuses for another element,
        which keeps pydicom's sentence naming that element
        (`validate_without_the_table`). Where pydicom cannot be asked,
        this sentence is said: withheld, the row would be CPython's.
    """
    shape = _lengths_not_stated(ds)
    if shape is None:
        return None
    # Asked without the two table elements: pydicom's own validation fails
    # on this very Lengths element, so asked of `ds` it would always
    # answer "refused" and this sentence would never be said.
    if (_header_verdict(ds, without_extended_offset_table=True)
            == HEADER_REFUSED):
        return None
    table, lengths = shape
    if len(table) % 8:
        named = f"is {len(table)} bytes long"
    else:
        count = len(table) // 8
        named = f"names {count} frame{'' if count == 1 else 's'}"
    held = ("there is no Extended Offset Table Lengths (7FE0,0002)"
            if lengths == "absent"
            else "its Extended Offset Table Lengths (7FE0,0002) is empty")
    return (f"Extended Offset Table (7FE0,0001) {named}, and {held}, so no "
            f"frame's length is stated and the frames cannot be read by the "
            f"table.")


def validate_without_the_table(ds) -> None:
    """Raise pydicom's own refusal of the header, asked without the table.

    For a file of `_lengths_not_stated`'s shape whose header pydicom
    refuses for another element: the decode would fail on the Lengths
    element first, in CPython's words, so `io_handlers._decode_pixels`
    asks pydicom's validation here, on a copy without the two table
    elements, and lets its exception go, in its class and its words,
    which name the element. Returns without raising where pydicom
    accepts the copy, or for any other file.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Raises:
        AttributeError: A required element is missing, in pydicom's words.
        ValueError: An element's value is invalid, in pydicom's words.
    """
    if _lengths_not_stated(ds) is None:
        return
    runner = DecodeRunner(ds.file_meta.TransferSyntaxUID)
    runner.set_source(_without_the_table(ds))
    runner._validate_options()  # pylint: disable=protected-access


def offset_table_frame_count(ds) -> Optional[FrameCount]:
    """The frames the offset table names, beside the frames declared.

    Args:
        ds (pydicom.Dataset): A dataset carrying `PixelData`.

    Returns:
        ``(table_frames, declared_frames, declared_raw, table_name)``,
        or None when there is nothing to compare: the transfer syntax
        cannot be read at all (a `force=True` read of a header-less file
        has an empty `file_meta`) or is not one pydicom can classify,
        NumberOfFrames is not an integer, there is no `PixelData`, the
        table does not parse, an Extended Offset Table pydicom walks by
        is no whole number of 8-byte offsets (`ragged_offset_table_words`
        refuses it), or there is no table to count by -- none, or only
        an Extended Offset Table pydicom drops that names no more frames
        than declared, which is counted as the same file without it --
        and neither
        pydicom's walk of the fragments (`_walked_excess`) nor, for native
        data, the element's length (`_native_excess`) holds more frames
        than declared. Those two report an excess only, never fewer, and
        not the shapes the module docstring's limit names. In every None
        case the caller decodes without a frame-count check; None never
        means "consistent".

        ``table_name`` is the table's name ("Extended Offset Table" or
        "Basic Offset Table"), or `WALKED_FRAMES`, `NATIVE_FRAMES` or
        `RLE_FRAGMENTS` when no table counted, and
        `frame_count_mismatch_words` words each by what it is.

        ``declared_frames`` is ``NumberOfFrames`` as the decoder reads it
        (`declared_frame_count`), which is 1 when the element is absent or
        0: pydicom's `as_array(ds, allow_excess_frames=False)` on a
        two-offset table with no NumberOfFrames returns frame 0 alone. The
        decoder reads nothing else as 1: it *refuses* a negative value ("must be
        greater than or equal to 1") and an empty one ("invalid literal
        for int()"). For those two, ``declared_frames`` is 1 only so the
        table has a number to be compared with; it is not a reading.

        ``declared_raw`` is the value the file states -- an int, ``""``
        when the element is present and empty, None when it is absent --
        so a message says "absent (read as 1)", "is 0 (read as 1)", "is -1
        (invalid)" or "is empty" rather than put a number in the dataset's
        mouth. Presence is asked of the dataset, not read off the value:
        an empty element assigned in memory is ``""`` but written and read
        back is None, and it is present either way.
    """
    # `ValueError` too: pydicom raises `ValueError("UID is not a transfer
    # syntax.")` for a UID it cannot classify -- a private syntax such as
    # GE's 1.2.840.113619.5.2, a SOP Class UID in the TS slot, an empty
    # UID. That is the decoder's refusal to make, in its own words, which
    # name the UID; this check runs outside `ingest_worker`'s decode `try`,
    # so raising here would replace that reason with one that does not.
    try:
        encapsulated = ds.file_meta.TransferSyntaxUID.is_encapsulated
    except (AttributeError, ValueError):
        return None
    if "PixelData" not in ds:
        return None

    if "NumberOfFrames" not in ds:
        declared_raw = None
    elif ds.NumberOfFrames in (None, ""):
        declared_raw = ""
    else:
        try:
            declared_raw = int(ds.NumberOfFrames)
        except (TypeError, ValueError):
            return None
    declared = declared_frame_count(ds)

    # Native: no table, and no fragments -- the element's length is what
    # pydicom reads frames from.
    if not encapsulated:
        return _native_excess(ds, declared, declared_raw)

    # The EOT first: when it is present the BOT is required to be empty
    # (PS3.5 A.4), so a BOT-only count would see nothing. Eight bytes per
    # frame, one 64-bit offset each. `ds.get` hands back the raw bytes
    # here rather than a DataElement (pydicom 3.0.2); the `getattr` takes
    # either, so neither shape reads as "no table".
    #
    # **Counted even when its Lengths disagree, where it names more
    # frames than declared**, deliberately unlike the walks
    # (`extended_offsets`). pydicom drops such a table and walks the
    # fragments, and under NumberOfFrames 1 that walk returns frame 0 and
    # never mentions frame 1; counted from the table, ingest keeps frame 0
    # and says it discarded one. Read through the walks' rule instead, the
    # row would go and frame 1 would be lost in silence. The count decides
    # whether to report; it walks nothing.
    #
    # **A table pydicom drops that names no more frames than declared is
    # not counted: the file is counted exactly as its twin without the
    # two elements** (#621). The split above exists for the excess
    # direction only. Where the dropped table names fewer, or the same,
    # its offsets say nothing about the frames the decoder reads, and
    # what does is what a file with no Extended Offset Table is counted
    # by, in the same order: the Basic Offset Table, an RLE buffer's
    # fragments, pydicom's walk. So this arm falls through to those and
    # returns nothing of its own. It once returned `_walked_excess(...)`
    # here, which skips the first two, on the premise that a shortfall
    # needs two declared frames. It does not: a 4-byte table names 0
    # frames under NumberOfFrames 1, and an RLE file of two fragments
    # then lost its second frame with no row, while a JPEG 2000 file
    # whose Basic Offset Table names two was stored as two frames under
    # a one-frame header. The agreeing table (8 bytes beside 4 under
    # NumberOfFrames 1) had the same two outcomes for the same reason.
    # A table that names *more* is reported from the table, as above; one
    # pydicom walks by names every frame it reads.
    #
    # "Drops" is `_drops_the_table`, not `extended_offsets(ds) is None`:
    # pydicom *fails* on a Lengths element that is empty or absent, so a
    # table beside one is still counted here, and a shortfall is refused
    # in this sentence rather than in pydicom's `TypeError`.
    #
    # **A table pydicom walks by whose length is not a multiple of 8
    # names no whole number of frames**, so no count is offered:
    # `12 // 8` is not one. `ragged_offset_table_words` is the refusal,
    # raised by `_decode_pixels`, which every caller of this goes on to.
    eot = ds.get("ExtendedOffsetTable")
    if eot:
        eot_bytes = getattr(eot, "value", eot)
        walked_by = extended_offsets(ds) is not None
        if walked_by and len(eot_bytes) % 8:
            return None
        counted = (len(eot_bytes) // 8, declared, declared_raw,
                   "Extended Offset Table")
        if walked_by:
            return counted
        if counted[0] > declared:
            # **Except over a Basic Offset Table naming fewer** (#1067).
            # pydicom drops the table and, where the Basic Offset Table
            # is populated, reads by that, not by a walk: it is what
            # describes the frames the decoder reads, and naming fewer
            # than declared it runs out. Counted by it, the file is
            # refused in the count's words; counted by the dropped table,
            # it was decoded, and refused in a sentence saying it had no
            # offset table. Only that direction: over a Basic Offset Table
            # naming as many as declared or more, the dropped table's row
            # stands (a graded row would vanish or change its subject),
            # and over an empty one the table's count is the #621 guard
            # (under NumberOfFrames 1 the walk loses frame 1 in silence).
            if _drops_the_table(ds):
                try:
                    basic = parse_basic_offsets(ds.PixelData)
                except Exception:  # pylint: disable=broad-except
                    basic = None
                if basic and len(basic) < declared:
                    return (len(basic), declared, declared_raw,
                            "Basic Offset Table")
            return counted
        if not _drops_the_table(ds):
            if counted[0] < declared:
                return counted
            return _walked_excess(ds, declared, declared_raw) or counted

    try:
        offsets = parse_basic_offsets(ds.PixelData)
    except (ValueError, struct.error, TypeError, AttributeError):
        # Unparsable -- including a `PixelData` of None, which
        # `parse_basic_offsets` meets as `AttributeError: 'NoneType' object
        # has no attribute 'read'`. Not this check's question: the decoder
        # that runs next refuses such a buffer on its own terms.
        return None
    if not offsets:
        # RLE before the walk. An RLE stream carries no end marker
        # for the walk to find, so `_walked_excess` sees one joined frame
        # and reports nothing, and the decoder then asks for frame 1 and
        # raises a bare `StopIteration`. Counted by fragments instead, and
        # only in the excess direction -- see `_rle_fragment_frames`.
        fragments = _rle_fragment_frames(ds, declared)
        if fragments is not None:
            return (fragments, declared, declared_raw, RLE_FRAGMENTS)
        # Whole codestreams under one declared frame (#1088), before the
        # walk, which does not run under one: pydicom joins the fragments
        # and decodes the first stream, so the others were lost with no
        # row.
        whole = _whole_stream_fragments(ds, declared)
        if whole is not None:
            return (whole[0], declared, declared_raw, whole[1])
        return _walked_excess(ds, declared, declared_raw)
    return (len(offsets), declared, declared_raw, "Basic Offset Table")


def declared_frame_count(ds) -> int:
    """`NumberOfFrames` as pydicom's decoder reads it, or 1.

    The reading `offset_table_frame_count` compares a count against, and
    the number of frames `io_handlers._decode_pixels` keeps after telling
    pydicom to read an RLE buffer's fragments one per frame. Not a
    judgement about the file: a negative or empty value is one the decoder
    *refuses*, and 1 here is only so a count has something to be compared
    with.

    Args:
        ds (pydicom.Dataset): The dataset.

    Returns:
        int: NumberOfFrames when it is a positive integer; 1 where the
        element is absent, empty, 0, negative or not an integer at all.
    """
    try:
        declared = int(ds.NumberOfFrames)
    except (AttributeError, TypeError, ValueError):
        return 1
    return declared if declared > 0 else 1


#: The 64-byte RLE frame header PS3.5 G.3 puts at the head of every RLE
#: frame: a segment count and fifteen offsets, all little-endian `uint32`.
_RLE_HEADER_BYTES = 64
_RLE_MAX_SEGMENTS = 15


def _is_rle_frame_header(fragment) -> bool:
    """Do this fragment's first 64 bytes begin an RLE frame?

    PS3.5 G.3: an RLE frame opens with a 64-byte header -- a `uint32`
    number of segments (1 to 15), then fifteen `uint32` segment offsets.
    The first offset is 64, the used ones rise and lie inside the
    fragment, and the unused ones are zero. Read as bytes only; nothing is
    decoded.

    Args:
        fragment (bytes): One fragment.

    Returns:
        bool: Whether it passes every test.
    """
    # A fragment that is the *second half* of a split frame normally
    # carries compressed bytes there and fails these tests; that is why the
    # test exists (`_rle_fragment_frames`). "Inside the fragment" is as much
    # as one fragment can be asked, and a spanning frame's continuation is
    # what normally fails it.
    #
    # A heuristic, not a proof, with a counter-example: a 256-byte frame
    # laid out header(64) + data(64) + header(64) + data(64), split into two
    # 128-byte fragments, has both halves pass, so the arm would read one
    # frame as two and pydicom's segment-table refusal would turn a
    # readable file into an `ERROR` row. No encoder is known to emit that
    # layout, which needs a 64-byte first segment whose data begins with a
    # legal offset table.
    if len(fragment) < _RLE_HEADER_BYTES:
        return False
    head = struct.unpack("<16I", bytes(fragment[:_RLE_HEADER_BYTES]))
    count, offsets = head[0], head[1:]
    if not 1 <= count <= _RLE_MAX_SEGMENTS:
        return False
    if offsets[0] != _RLE_HEADER_BYTES:
        return False
    used = offsets[:count]
    if any(later <= earlier for earlier, later in zip(used, used[1:])):
        return False
    if any(offset >= len(fragment) for offset in used):
        return False
    return all(offset == 0 for offset in offsets[count:])


def _rle_fragment_frames(ds, declared) -> Optional[int]:
    """An RLE buffer's fragments, read as its frames, or None.

    Asked only where no offset table names the frames. Counts only when
    there are **more** fragments than declared frames and every fragment
    begins an RLE frame (`_is_rle_frame_header`).

    Args:
        ds (pydicom.Dataset): The dataset.
        declared (int): The declared frames (`declared_frame_count`).

    Returns:
        Optional[int]: The fragment count, or None -- also for any other
        syntax, and for a buffer that cannot be parsed (the decoder that
        runs next refuses it).
    """
    # RLE is the one encapsulated syntax with nothing for pydicom's walk to
    # find: the walk searches each fragment's last ten bytes for `FF D9`,
    # which an RLE stream never contains, so it joins every fragment into
    # one frame and `DecodeRunner._as_array_encapsulated` then asks for
    # frame 1 and raises `StopIteration` with no message at all. Under
    # NumberOfFrames 1 it raises nothing and the other frames are lost in
    # silence.
    #
    # Never fewer: pydicom already names a shortfall in its own words for
    # every shape but a single fragment under NumberOfFrames >= 2, which
    # `io_handlers._decode_pixels` names instead. Do not add a second
    # shortfall message beside pydicom's.
    #
    # The header gate is the one that matters: without it the arm would
    # fire on a file whose one frame is genuinely split across two
    # fragments -- which pydicom joins and decodes correctly -- and ask for
    # a decode pydicom's RLE decoder refuses, turning a readable file into
    # an `ERROR` row. The count is read first and the headers only if it
    # exceeds the declared frames, because `generate_fragments` copies each
    # fragment's bytes.
    try:
        if ds.file_meta.TransferSyntaxUID != RLELossless:
            return None
    except (AttributeError, ValueError):
        return None
    try:
        buf = BytesIO(ds.PixelData)
        parse_basic_offsets(buf)
        fragments, _offsets = parse_fragments(buf)
        if fragments <= declared:
            return None
        buf = BytesIO(ds.PixelData)
        parse_basic_offsets(buf)
        if not all(_is_rle_frame_header(fragment)
                   for fragment in generate_fragments(buf)):
            return None
    except Exception:  # pylint: disable=broad-except
        # Not this check's refusal to make: the decoder that runs next
        # meets the same buffer and refuses it in its own words.
        return None
    return fragments


#: The source `offset_table_frame_count` names when no table counted the
#: frames: pydicom's walk of the fragments by their end markers, and a
#: native element's length. `frame_count_mismatch_words` gives these
#: their own verb.
WALKED_FRAMES = "Pixel Data's fragments"
NATIVE_FRAMES = "Pixel Data's length"

#: And for an RLE buffer counted fragment by fragment. A **marker,
#: not the phrase**: the row's subject is "Pixel Data's fragments" too,
#: and `frame_count_mismatch_words` dispatches on this value, so a
#: constant equal to `WALKED_FRAMES` would word every RLE row "by their
#: end markers" -- which is false of a stream that has no end marker. The
#: two share a subject and not a verb, so they cannot share a value.
RLE_FRAGMENTS = "RLE fragments"


class WholeStreams(NamedTuple):
    """The marker for fragments counted as whole codestreams (#1088).

    Carries the stream's name for the row ("JPEG 2000 codestream", "JPEG
    stream", "JPEG-LS stream"). A module-level class, so a count pickles
    across `ingest_worker`'s process boundary in `meta`.
    """

    stream: str


def read_one_per_fragment(table_name) -> bool:
    """Is this count's every fragment one frame, which the decode must be told?

    True for `RLE_FRAGMENTS` and a `WholeStreams` marker. pydicom joins
    such fragments into one frame unless it is handed their count as
    `number_of_frames`, so `ingest_worker` and `_decode_nested_pixels`
    pass it, and `io_handlers._decode_pixels` keeps the declared frames.

    Args:
        table_name: The fourth member of a `FrameCount`.

    Returns:
        bool: Whether the decode reads one frame per fragment.
    """
    return table_name == RLE_FRAGMENTS or isinstance(table_name, WholeStreams)


#: The start of a whole stream, by syntax: SOC then SIZ for a JPEG 2000
#: (and HTJ2K) codestream, SOI for a T.81 or JPEG-LS stream. Each ends
#: with `_STREAM_END` (EOC, or EOI, both FFD9).
_STREAM_END = b"\xff\xd9"


def _stream_start(transfer_syntax) -> Optional[Tuple[bytes, str]]:
    """The start marker and name of a whole stream under this syntax, or None."""
    if transfer_syntax in J2K_SYNTAXES:
        return b"\xff\x4f\xff\x51", "JPEG 2000 codestream"
    if transfer_syntax in T81_SYNTAXES:
        return b"\xff\xd8", "JPEG stream"
    if transfer_syntax in JPEGLS_SYNTAXES:
        return b"\xff\xd8", "JPEG-LS stream"
    return None


def _frame_count_pydicom_refuses(ds) -> bool:
    """Does this dataset hold a NumberOfFrames pydicom's decoder refuses?

    A negative or non-integer value, or `''` set in memory. Absent, 0 and
    one holding no value in a file (None) are not refused: pydicom reads
    each as one frame (`declared_frame_count`). Never raises.
    """
    if "NumberOfFrames" not in ds:
        return False
    value = ds.NumberOfFrames
    if value is None:
        return False
    if value == "":
        return True
    try:
        return int(value) < 0
    except (TypeError, ValueError):
        return True


def _whole_stream_fragments(ds, declared) -> Optional[Tuple[int, WholeStreams]]:
    """Fragments that are each a whole stream, under one declared frame, or None.

    Asked only where no offset table names the frames and the buffer is
    not RLE. Counts only under one declared frame (NumberOfFrames 1,
    absent or 0: pydicom walks the fragments under two or more, and
    `_walked_excess` counts that walk; never a NumberOfFrames pydicom
    refuses, `_frame_count_pydicom_refuses`), for a marker-delimited syntax
    (`_stream_start`), when there are more fragments than declared and
    **every** fragment begins with the stream's start marker and ends
    with its end marker once trailing `0x00` padding is stripped.

    Args:
        ds (pydicom.Dataset): The dataset.
        declared (int): The declared frames (`declared_frame_count`).

    Returns:
        Optional[Tuple[int, WholeStreams]]: The fragment count and the
        marker naming the stream, or None -- also for a buffer that cannot
        be parsed (the decoder that runs next refuses it).
    """
    # Both ends of every fragment, never one: a frame split across
    # fragments has a first fragment with no end marker and later ones
    # with no start marker, and pydicom joins and decodes such a frame
    # correctly, so a count here would turn a readable file into a row
    # and a lost image. FFD9 at a fragment's end is a marker: JPEG
    # entropy data stuffs every FF with 00, and in a JPEG 2000 codestream
    # FF is never followed by a byte above 0x8F inside packet data. The
    # nine multi-fragment single-frame files of the fingerprint's cohort
    # are split frames, and the test is false for every one.
    #
    # A populated Basic Offset Table naming one frame over such fragments
    # is not asked: the table names the frames, and pydicom reads by it.
    #
    # **Never over a NumberOfFrames pydicom refuses** (review of X7,
    # finding 1). The count is handed to the decode as `number_of_frames`,
    # which overrides the element in pydicom's own validation, so a count
    # here would admit a file pydicom refuses. Worse, the signed JPEG 2000
    # refusal withholds its sentence for that refusal (#1085), so two whole
    # signed codestreams under NumberOfFrames -1 reached Pillow and were
    # stored shifted by 2**15. Declined, the decode raises pydicom's
    # sentence naming the element, as it did before this count existed.
    if declared != 1 or _frame_count_pydicom_refuses(ds):
        return None
    try:
        start = _stream_start(ds.file_meta.TransferSyntaxUID)
    except (AttributeError, ValueError):
        return None
    if start is None:
        return None
    marker, name = start
    try:
        buf = BytesIO(ds.PixelData)
        parse_basic_offsets(buf)
        fragments, _offsets = parse_fragments(buf)
        if fragments <= declared:
            return None
        buf = BytesIO(ds.PixelData)
        parse_basic_offsets(buf)
        for fragment in generate_fragments(buf):
            fragment = bytes(fragment)
            if not (fragment.startswith(marker)
                    and fragment.rstrip(b"\0").endswith(_STREAM_END)):
                return None
    except Exception:  # pylint: disable=broad-except
        # Not this check's refusal to make: the decoder that runs next
        # meets the same buffer and refuses it in its own words.
        return None
    return fragments, WholeStreams(name)


class NativeBits(NamedTuple):
    """The marker for a native 1-bit element counted in bits (#1094).

    Where every other marker is a string, this one carries the two
    numbers its row names and the count tuple has no slot for: the bytes
    held and the bits in one frame. A module-level class, so a count
    pickles across `ingest_worker`'s process boundary in `meta`.
    """

    held: int
    frame_bits: int


def _walked_excess(ds, declared, declared_raw) -> Optional[FrameCount]:
    """The frames pydicom's walk finds beyond NumberOfFrames, or None.

    Asked only where no table pydicom walks by names the frames: an empty
    Basic Offset Table, or an Extended Offset Table it drops. Counted with
    pydicom's own generator (`generate_fragmented_frames`), so the count
    and the decoder cannot disagree. Excess only. pydicom's warning for a
    trailing fragment with no end marker is emitted, not suppressed.

    Cost: one pass over the item headers (`parse_fragments`); the walk,
    which copies each fragment's bytes transiently, only when there are
    more fragments than declared frames and at least two are declared.

    Args:
        ds (pydicom.Dataset): The dataset.
        declared (int): The declared frames (`declared_frame_count`).
        declared_raw: NumberOfFrames as the file states it.

    Returns:
        Optional[FrameCount]: The count, named `WALKED_FRAMES`, when the
        walk finds more frames than declared; None otherwise -- also under
        NumberOfFrames 1 (or absent), which pydicom does not walk, with no
        more fragments than declared frames, and for a buffer that cannot
        be parsed or walked.
    """
    # Fewer is not reported because the walk cannot tell a short file from
    # frames that span fragments without end markers the search recognises;
    # the decoder refuses a real shortfall in its own words -- except for
    # two shapes it would answer with a bare `StopIteration`: an RLE buffer
    # (`_rle_fragment_frames` counts it before this runs) and a *single*
    # fragment under NumberOfFrames >= 2 (`io_handlers._decode_pixels`
    # names both counts for it).
    #
    # Do not wrap the walk in `warnings.catch_warnings`: on 3.12 it mutates
    # the process-global filters, and this runs on threads.
    if declared < 2:
        return None
    try:
        buf = BytesIO(ds.PixelData)
        # Past the Basic Offset Table item, as pydicom's generator reads
        # it: counted on the raw bytes, the table item is a fragment too.
        parse_basic_offsets(buf)
        fragments, _offsets = parse_fragments(buf)
        if fragments <= declared:
            return None
        walked = sum(1 for _frame in generate_fragmented_frames(
            ds.PixelData, number_of_frames=declared))
    except Exception:  # pylint: disable=broad-except
        # Not this check's refusal to make: the decoder that runs next
        # meets the same buffer and refuses it in its own words.
        return None
    if walked > declared:
        return (walked, declared, declared_raw, WALKED_FRAMES)
    return None


def _native_excess(ds, declared, declared_raw) -> Optional[FrameCount]:
    """The whole frames a native element holds beyond NumberOfFrames.

    pydicom's rule, read from `DecodeRunner._validate_buffer`: a native
    `PixelData` longer than its declared frames plus the one trailing pad
    byte (PS3.5 7.1.1) holds `len // frame_length` whole frames, and when
    that is more than NumberOfFrames the decoder returns every one. The
    frame length is the runner's own. Never raises.

    Args:
        ds (pydicom.Dataset): The dataset.
        declared (int): The declared frames (`declared_frame_count`).
        declared_raw: NumberOfFrames as the file states it.

    Returns:
        Optional[FrameCount]: The count, named `NATIVE_FRAMES`, or, for
        a 1-bit frame that is not a whole number of bytes (3x3 is nine
        bits), named by a `NativeBits` marker and counted in bits (#1094).
        None when pydicom would not return an excess: no more whole
        frames than declared; `YBR_FULL_422`, whose longer buffer pydicom
        reads as a wrong label rather than as frames; a NumberOfFrames
        pydicom refuses (negative, or `''` set in memory; one holding no
        value in a file is read as 1, as pydicom reads it, for the bits
        arm only); or a dataset pydicom cannot set up a runner for, which
        the decode that follows refuses.
    """
    # The bits arm reads a NumberOfFrames holding no value as 1: from a
    # file that is None, and pydicom reads it as one frame
    # (`declared_frame_count`). `''` set in memory pydicom refuses, in
    # its words. The byte arm still declines both; changing that would
    # move rows this change is not about.
    from_file_empty = (declared_raw == ""
                       and ds.get("NumberOfFrames", "") is None)
    if not (declared_raw is None or from_file_empty
            or isinstance(declared_raw, int) and declared_raw >= 0):
        return None
    try:
        runner = DecodeRunner(ds.file_meta.TransferSyntaxUID)
        runner.set_source(ds)
        frame_length = runner.frame_length(unit="bytes")
        if runner.photometric_interpretation == "YBR_FULL_422":
            return None
        actual = len(ds.PixelData)
        # At one bit per sample a frame's bits are its samples: pydicom's
        # "pixels" unit is rows x columns x samples per pixel.
        frame_bits = runner.frame_length(unit="pixels")
        one_bit = runner.bits_allocated == 1
    except Exception:  # pylint: disable=broad-except
        return None
    if (one_bit and isinstance(frame_bits, int) and frame_bits > 0
            and frame_bits % 8):
        # pydicom's own rule in bits, as `bit_packed_excess_words`
        # reads it: integer arithmetic where pydicom floor-divides by a
        # float number of bytes, the same quotient with nothing to round.
        need = -(-frame_bits * declared // 8)
        room = actual * 8 // frame_bits
        if actual > need + need % 2 and room > declared:
            return (room, declared, declared_raw,
                    NativeBits(held=actual, frame_bits=frame_bits))
        return None
    if (from_file_empty or not isinstance(frame_length, int)
            or frame_length <= 0):
        return None
    expected = frame_length * declared
    whole = actual // frame_length
    if actual > expected + expected % 2 and whole > declared:
        return (whole, declared, declared_raw, NATIVE_FRAMES)
    return None


def native_trailing_words(ds) -> Optional[str]:
    """The row for native bytes beyond the declared frames that are no frame (#1090).

    pydicom's rule for a native element, as `_native_excess` reads it,
    the other way round: the declared frames need ``need`` bytes (in
    bits for a 1-bit frame, rounded up), and one more byte is the pad an
    odd length takes (PS3.5 7.1.1). Bytes held past that which do not
    make one more whole frame are dropped by the decode, and the export
    has no place for them. A whole further frame is `_native_excess`'
    row, never this one too. Never raises.

    Args:
        ds (pydicom.Dataset): The dataset.

    Returns:
        Optional[str]: One sentence naming the bytes held and the bytes
        the declared frames need, or None: an encapsulated or unreadable
        syntax, no `PixelData`, `YBR_FULL_422` (pydicom reads its longer
        buffer as a wrong label), a NumberOfFrames pydicom refuses, a
        header pydicom cannot set up a runner for, or no such bytes.
    """
    try:
        if ds.file_meta.TransferSyntaxUID.is_encapsulated:
            return None
    except (AttributeError, ValueError):
        return None
    if "PixelData" not in ds:
        return None
    if _frame_count_pydicom_refuses(ds):
        return None
    declared = declared_frame_count(ds)
    try:
        runner = DecodeRunner(ds.file_meta.TransferSyntaxUID)
        runner.set_source(ds)
        if runner.photometric_interpretation == "YBR_FULL_422":
            return None
        rows, cols = int(runner.rows), int(runner.columns)
        samples = int(runner.samples_per_pixel)
        frame_bits = rows * cols * samples * int(runner.bits_allocated)
        held = len(ds.PixelData)
    except Exception:  # pylint: disable=broad-except
        return None
    if frame_bits <= 0:
        return None
    need = -(-frame_bits * declared // 8)
    if held <= need + need % 2 or held * 8 // frame_bits > declared:
        return None
    shape = f"{rows}x{cols}" + (f"x{samples}" if samples > 1 else "")
    one = declared == 1
    # One byte beyond is reached only in memory (a written element is
    # padded to an even length), after an even frame, and said singular.
    beyond = held - need
    single = beyond == 1
    return (f"Pixel Data holds {held} bytes, where the declared {declared} "
            f"{'frame' if one else 'frames'} of {shape} "
            f"{'needs' if one else 'need'} {need} (and one pad byte where "
            f"that is odd): the {beyond} {'byte' if single else 'bytes'} "
            f"beyond {'it' if one else 'them'} "
            f"{'is' if single else 'are'} not a frame and "
            f"{'is' if single else 'are'} not in the exported file.")


#: `_header_verdict`'s three answers. `UNASKED` means only that the
#: question could not be put to pydicom: its runner, or the runner's
#: `_validate_options`, is not there to ask.
HEADER_ACCEPTED = "accepted"
HEADER_REFUSED = "refused"
HEADER_UNASKED = "unasked"


def _without_the_table(ds):
    """A shallow copy of `ds` without the two Extended Offset Table elements.

    The copy has a dictionary of its own, so removing the two elements
    from it leaves the caller's dataset as it was; every other element
    object is shared, and nothing here writes to one. `copy.copy` alone
    would share pydicom's element dictionary (`Dataset._dict`), and a
    `Dataset(ds)` does too, so the dictionary is copied by hand, under
    `setup.py`'s `pydicom<4.0` cap. The encoding attributes a raw element
    is read by are carried on the copy.
    """
    clone = copy.copy(ds)
    clone._dict = dict(ds._dict)  # pylint: disable=protected-access
    for tag in (0x7FE00001, 0x7FE00002):
        clone._dict.pop(tag, None)  # pylint: disable=protected-access
    return clone


def _header_refusal(ds, *, without_extended_offset_table=False):
    """pydicom's own validation of the header: the verdict, and what it raised.

    `(HEADER_REFUSED, exc)` for any exception `exc` from `set_source` or
    `_validate_options`, because the decode raises the same;
    `(HEADER_UNASKED, None)` only where the question could not be put:
    the runner class did not import, or has no `_validate_options`,
    which is checked before the call, never inferred from an
    `AttributeError` raised inside it; `(HEADER_ACCEPTED, None)`
    otherwise. Never raises.

    The exception is handed back for one reader:
    `io_handlers._refuse_a_pixel_description_that_does_not_read` reads
    its **class** (#942). A `TypeError` from these two calls is CPython's
    words (two values compared or hashed); pydicom's own sentences, which
    name the element, are `ValueError` and `AttributeError`. Never its
    text.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.
        without_extended_offset_table (bool): Ask of a copy without the
            two Extended Offset Table elements (`_without_the_table`).
            pydicom itself fails on a table whose Lengths element is
            empty or absent, so asked of the dataset as it stands the
            answer for such a file is always "refused"; asked without
            the table, it is about every other element.

    Returns:
        tuple: The verdict (`HEADER_ACCEPTED`, `HEADER_REFUSED` or
        `HEADER_UNASKED`) and the exception pydicom raised, or None.
    """
    try:
        from pydicom.pixels.decoders.base import DecodeRunner as runner_class  # pylint: disable=import-outside-toplevel
    except Exception:  # pylint: disable=broad-except
        return HEADER_UNASKED, None
    if not callable(getattr(runner_class, "_validate_options", None)):
        return HEADER_UNASKED, None
    try:
        source = _without_the_table(ds) if without_extended_offset_table else ds
        runner = runner_class(ds.file_meta.TransferSyntaxUID)
        runner.set_source(source)
        runner._validate_options()  # pylint: disable=protected-access
    except Exception as exc:  # pylint: disable=broad-except
        return HEADER_REFUSED, exc
    return HEADER_ACCEPTED, None


def _header_verdict(ds, *, without_extended_offset_table=False) -> str:
    """pydicom's own validation of the header, as one of three answers.

    The verdict of `_header_refusal`, read from it so the two cannot
    drift: `HEADER_REFUSED` for any exception from `set_source` or
    `_validate_options`; `HEADER_UNASKED` only where the question could
    not be put; `HEADER_ACCEPTED` otherwise. Never raises.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.
        without_extended_offset_table (bool): As for `_header_refusal`.

    Returns:
        str: `HEADER_ACCEPTED`, `HEADER_REFUSED` or `HEADER_UNASKED`.
    """
    return _header_refusal(
        ds, without_extended_offset_table=without_extended_offset_table)[0]


def _pydicom_refuses_the_header(ds) -> bool:
    """Would pydicom's decoder refuse this dataset before it reads a byte?

    Its own validation of the header, asked of its own runner the way
    `Decoder.as_array` builds one: `set_source` reads the dataset's
    elements (and raises for a transfer syntax that is not the
    decoder's, for no pixel element, and `TypeError` for two values in
    Photometric Interpretation), and `_validate_options` refuses a
    missing or invalid Bits Stored, Pixel Representation, Planar
    Configuration, Samples per Pixel or Photometric Interpretation, each
    in a sentence naming the element. Never raises.

    **Not quite silent.** For a dataset whose Extended Offset Table and
    Lengths element differ in length, `_validate_options` drops the
    table and says so: one `UserWarning` ("the extended offset table
    will be ignored") and pydicom's log records for it, here as well as
    in the decode. A native 1-bit file carrying two such elements is the
    one shape of this helper's callers that reaches it (a ragged table
    is asked about only when the two are the same length). Nothing else
    measured emits anything, and nothing is suppressed here: a filter
    wide enough to hide that warning would hide whatever else pydicom
    came to say.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        bool: True when pydicom refuses the header, **and when it could
        not be asked**, so a refusal of this library's own is withheld
        rather than said over a header nobody checked.
    """
    # **`_validate_options`, the private name, and not the public
    # `validate()`** (owner ruling 2026-10-11, under `setup.py`'s
    # `pydicom<4.0` cap). `validate()` is a drop-in for the answer, and
    # `io_handlers._validate_like_pydicom` calls it; but it goes on to
    # `_validate_buffer`, which emits pydicom's excess-padding or
    # excess-frames warning and a log line for the very bytes the caller
    # is about to refuse, for every 1-bit file refused here before any
    # decode. If the name goes, this answers True
    # for every dataset, the 1-bit sentence is never said, and its tests
    # go red: that is the signal, and it is why the `except` is broad.
    # Written out rather than mirrored element by element, because a
    # copy of pydicom's rules is a second answer to "what does pydicom
    # refuse" (the first build of #669 judged a label pydicom does not
    # take, and the second every header it does not).
    #
    # Unasked counts as refused here: the 1-bit and ragged sentences then
    # lose only their wording to pydicom's. A refusal whose withholding
    # would lose more than wording reads `_header_verdict` itself.
    return _header_verdict(ds) != HEADER_ACCEPTED


def bit_packed_excess_words(ds) -> Optional[str]:
    """The refusal for a native 1-bit frame pydicom would slice by a fraction.

    A native BitsAllocated 1 frame is bit-packed and not padded to a
    byte, so 3x3 is 1.125 bytes. pydicom reads a `PixelData` longer than
    the declared frames and one pad byte as holding `len // frame_length`
    frames, and where that is more than NumberOfFrames it decodes that
    many -- a `float` count here -- and fails in CPython's words for a
    slice (`TypeError: slice indices must be integers ...`), which name
    nothing in the file (#669). Never raises.

    That is pydicom's default call. With `allow_excess_frames=False`
    pydicom reads the declared frames of such a file, and since #1094
    `_native_excess` counts that excess in bits, so ingest, an icon and
    every door that drops an excess keep the declared frames with a
    `DATA_LOSS` row, and `refusal_before_decode` does not ask this. What
    is left for it is a decode that keeps every frame: a direct
    `_decode_pixels(ds)`.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        Optional[str]: One sentence of numbers for the `RuntimeError`
        `io_handlers._decode_pixels` raises, or None: an encapsulated
        syntax, any other BitsAllocated, a frame that is a whole number
        of bytes (`_native_excess` counts it), bytes that hold no more
        frames than declared (pydicom reads those as padding), a
        NumberOfFrames pydicom refuses (negative, or `''` set in memory;
        one holding no value in a file is read as 1), a header pydicom
        refuses (`_pydicom_refuses_the_header`),
        `YBR_FULL_422` (pydicom refuses or pads it before it counts
        frames), or anything
        this cannot read, which the decode that follows refuses.
    """
    # **pydicom's own rule** (`DecodeRunner._validate_buffer`, 3.0.2), not
    # "more bytes than the frames and a pad": the failure needs the bytes
    # to hold more *frames* than declared. Five bytes under one 27-bit
    # frame (3x3, three samples) hold one frame; pydicom reads that file
    # with its excess-padding warning, and so must this. Integer
    # arithmetic on bits, where pydicom floor-divides by a float number of
    # bytes: the same quotient, with nothing to round.
    try:
        if ds.file_meta.TransferSyntaxUID.is_encapsulated:
            return None
        if int(ds.BitsAllocated) != 1:
            return None
        rows, cols = int(ds.Rows), int(ds.Columns)
        samples = int(ds.SamplesPerPixel)
        # **NumberOfFrames is not read here**, only by
        # `declared_frame_count` below: absent, 0 and present with no
        # value are read as 1, as pydicom reads them. A zero-length
        # (0028,0008) is `None` when it comes from a file; this once took
        # `int()` of it, which raises, so the helper declined and the
        # file kept CPython's words for a slice (review of #1062, round
        # 3). A negative one, and `''` set in memory, pydicom refuses in
        # its own words (`... value of '-1' is invalid`, `invalid literal
        # for int()`), and `_pydicom_refuses_the_header` at the end is
        # what leaves those to it; a second test for them here was dead.
        # pydicom's excess-frames arithmetic is the `elif` of its
        # `YBR_FULL_422` test, so under that label it never slices by a
        # fraction: it refuses a buffer a third larger than expected in a
        # `ValueError` naming (0028,0004), and reads anything shorter as
        # padding. Both are pydicom's to say.
        if str(ds.get("PhotometricInterpretation", "")) == "YBR_FULL_422":
            return None
        held = len(ds.PixelData)
    except Exception:  # pylint: disable=broad-except
        return None
    declared = declared_frame_count(ds)
    frame_bits = rows * cols * samples
    # Zero bits too (a Rows of 0), which is what keeps the division below
    # from being by nothing.
    if frame_bits % 8 == 0:
        return None
    need = -(-frame_bits * declared // 8)
    room = held * 8 // frame_bits
    if held <= need + need % 2 or room <= declared:
        return None
    # Last, and only for a file the sentence would otherwise be said of:
    # pydicom validates the header before it looks at the bytes, and
    # refuses a missing or invalid element in words that name it. This
    # refusal is made before pydicom is asked, so without the question it
    # answers first for every one of those and the row loses the name.
    if _pydicom_refuses_the_header(ds):
        return None
    of = (f"{rows}x{cols}" if samples == 1
          else f"{rows}x{cols} with {samples} samples per pixel")
    # Numbers only: no path, no byte of the file, nothing an interpreter
    # worded.
    return (f"Pixel Data holds {held} bytes, room for {room} frames of {of} "
            f"at one bit per sample, where NumberOfFrames is read as "
            f"{declared} and {'it needs' if declared == 1 else 'they need'} "
            f"{need}: a frame here is {frame_bits} "
            f"{'bit' if frame_bits == 1 else 'bits'}, not a whole number "
            f"of bytes, so the bytes beyond the declared frames cannot be "
            f"read as frames.")


def refusal_before_decode(ds, *, keeps_every_frame=True) -> Optional[str]:
    """The refusal `io_handlers._decode_pixels` makes before any decoder is asked.

    One function, so the door that raises it and the reader that must
    not mistake it for a missing decoder
    (`entities._missing_decoder_words`) ask the same question. Each of
    the five is about what the file holds, and never raises.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.
        keeps_every_frame (bool): False where the decode drops an excess
            (`allow_excess_frames=False`). pydicom then reads a native
            1-bit file's declared frames, so `bit_packed_excess_words`
            is not asked (#1094); the other four are.

    Returns:
        Optional[str]: The first of `signed_codestream_refusal`,
        `cut_lossless_jpeg_words`, `bit_packed_excess_words`,
        `ragged_offset_table_words` and `missing_lengths_words` that
        answers, or None.
    """
    # Signedness first, as it was when `_decode_pixels` asked the three
    # in turn: Pillow decodes a signed codestream under
    # PixelRepresentation 0 with the samples shifted and no error, so
    # that file must never reach pydicom. Isocenter's own exports never
    # carry that shape (the writer derives PixelRepresentation and the
    # codestream's sign from one dtype), so the readback never trips it.
    return (signed_codestream_refusal(ds)
            or cut_lossless_jpeg_words(ds)
            or (bit_packed_excess_words(ds) if keeps_every_frame else None)
            or ragged_offset_table_words(ds)
            or missing_lengths_words(ds))


def frame_count_mismatch(ds) -> Optional[str]:
    """The refusal message when the offset table and NumberOfFrames disagree.

    Args:
        ds (pydicom.Dataset): The dataset.

    Returns:
        Optional[str]: `frame_count_mismatch_words` of the count, or None
        when they agree or cannot be compared (see
        `offset_table_frame_count`).
    """
    # No word here is load-bearing for `Instance.get_pixel_data`, which
    # raises this from its file arm. That arm chose "no pixels" by "no
    # pixel data" in a message until #1093, and the codecs-missing
    # message by "decompress" or "missing dependencies" until #623; it
    # asks the dataset for the first and the installation for the second.
    counted = offset_table_frame_count(ds)
    if counted is None or counted[0] == counted[1]:
        return None
    return frame_count_mismatch_words(counted)


def frame_count_mismatch_words(counted: FrameCount) -> str:
    """One spelling of the mismatch, for every refusal and loss row.

    "(read as 1)" appears only where the decoder does read 1 (absent and
    0); an empty or negative NumberOfFrames is worded as the file wrote
    it. A table "names" its frames; the walk, an RLE buffer's fragments
    and a native element's length are worded by how they were counted.

    Args:
        counted (FrameCount): What `offset_table_frame_count` returned.

    Returns:
        str: ``"<how the frames were counted>; <what NumberOfFrames says>"``,
        e.g. ``"Basic Offset Table names 3 frames; NumberOfFrames declares 2"``.
    """
    table_frames, declared, declared_raw, table_name = counted
    # "(read as 1)" only where the decoder does read 1 -- absent and 0.
    # Saying "declares 1" for either would put a number in the file's mouth
    # that it never wrote; saying "read as 1" for an empty or negative
    # value would describe a reading the decoder refuses to make.
    if declared_raw is None:
        declared_words = f"NumberOfFrames is absent (read as {declared})"
    elif declared_raw == "":
        declared_words = "NumberOfFrames is empty"
    elif declared_raw == 0:
        declared_words = f"NumberOfFrames is 0 (read as {declared})"
    elif declared_raw < 0:
        declared_words = f"NumberOfFrames is {declared_raw} (invalid)"
    else:
        declared_words = f"NumberOfFrames declares {declared}"
    # A table names its frames. The walk and the length do not name
    # anything, and "names" would claim a count the file wrote:
    # the walk finds frames by end markers, and the length holds whole
    # frames' worth of bytes, neither of which is a statement that they
    # are frames.
    # An RLE fragment holds one frame because it *is* one fragment, and
    # the row says only that: there is no end marker it was found by.
    # Spelled out rather than taken from `RLE_FRAGMENTS`, which is the
    # marker and not the phrase.
    #
    # "1 frame", never "1 frames" (#1087), for every subject.
    frames = f"{table_frames} frame{'' if table_frames == 1 else 's'}"
    if isinstance(table_name, NativeBits):
        # In bits, because a frame here is not a whole number of bytes,
        # and with what the declared frames need, which is the number
        # the bytes held are measured against (#1094). A NumberOfFrames
        # holding no value is counted only from a file, where pydicom
        # reads it as 1, so here it is "read as 1".
        held, bits = table_name
        need = -(-bits * declared // 8)
        if declared_raw == "":
            declared_words = f"NumberOfFrames is empty (read as {declared})"
        return (f"Pixel Data holds {held} bytes, room for {frames} of "
                f"{bits} {'bit' if bits == 1 else 'bits'}; {declared_words}, "
                f"which {'needs' if declared == 1 else 'need'} {need} "
                f"{'byte' if need == 1 else 'bytes'}")
    if isinstance(table_name, WholeStreams):
        counted_words = (f"{WALKED_FRAMES} hold {frames}, one whole "
                         f"{table_name.stream} per fragment")
    elif table_name == RLE_FRAGMENTS:
        counted_words = f"{WALKED_FRAMES} hold {frames}, one per fragment"
    elif table_name == WALKED_FRAMES:
        counted_words = f"{table_name} hold {frames} by their end markers"
    elif table_name == NATIVE_FRAMES:
        counted_words = (f"{table_name} holds {table_frames} whole "
                         f"frame{'' if table_frames == 1 else 's'}")
    else:
        counted_words = f"{table_name} names {frames}"
    return f"{counted_words}; {declared_words}"


#: The declared colour spaces whose decoded samples this handler converts
#: itself, per syntax, and the label the result is in. A JPEG-LS stream
#: carries no colour transform, so `jpegls_decode` returns the YBR samples
#: exactly as the file stores them. The conversion is pydicom's
#: `convert_color_space`, the function pydicom's own door applies, and
#: pydicom with pyjpegls returns the same bytes for these files and labels
#: them RGB.
#:
#: **Every door converts through this one table**, by way of
#: `io_handlers._decode_with_imagecodecs`, so one file has one answer.
#: JPEG 2000's YBR rows are not here, because `jpeg2k_decode` has already
#: converted them (`io_handlers._FALLBACK_DECODER_CONVERTS`). A test holds
#: this table and `io_handlers._FALLBACK_PHOTOMETRICS` together.
CONVERTS_TO = {
    str(JPEGLSLossless): {"YBR_FULL": "RGB"},
    str(JPEGLSLossy): {"YBR_FULL": "RGB"},
}

#: No second table of label-only relabels here: the rows `jpeg2k_decode`
#: converts itself (YBR_RCT/ICT to RGB) live in
#: `io_handlers._FALLBACK_PHOTOMETRICS` under `_FALLBACK_DECODER_CONVERTS`.
#: They cannot be put in `CONVERTS_TO` instead: `convert_colour` would
#: hand `YBR_RCT` to `convert_color_space`, which has no such conversion.


def colour_conversion(ds) -> Optional[Tuple[str, str]]:
    """`(declared, converted)` when this handler converts `ds`'s decode.

    Call it before any decode.

    Args:
        ds (pydicom.Dataset): The dataset.

    Returns:
        Optional[Tuple[str, str]]: The declared and converted colour
        spaces, or None when there is nothing to convert, and when the
        frame is not 8-bit (`convert_color_space` refuses `uint16`;
        `io_handlers._decode_with_imagecodecs` refuses a 16-bit YBR_FULL
        frame before this is asked, naming the depth).

    Raises:
        RuntimeError: For a signed (PixelRepresentation 1) 8-bit frame --
            "its declared colour space 'YBR_FULL' is signed 8-bit, ...".
            YBR_FULL's chroma is defined with a +128 offset over unsigned
            samples (PS3.3 C.7.6.3.1.2), so no signed layout has a
            conversion; pydicom refuses the same file too.
    """
    # Read with `getattr`, never `ds.get`, for `_sign_extend`'s reason.
    declared = str(getattr(ds, "PhotometricInterpretation", "") or "")
    converted = CONVERTS_TO.get(
        str(ds.file_meta.TransferSyntaxUID), {}).get(declared)
    if converted is None:
        return None
    if int(getattr(ds, "BitsAllocated", 0) or 0) != 8:
        return None
    if int(getattr(ds, "PixelRepresentation", 0) or 0) == 1:
        raise RuntimeError(
            f"its declared colour space {declared!r} is signed 8-bit, and "
            f"the conversion to {converted} this handler makes, pydicom's "
            f"`convert_color_space`, takes unsigned samples only: "
            f"{declared}'s chroma is defined with a +128 offset over "
            f"unsigned samples, so a signed sample has no conversion")
    return declared, converted


def convert_colour(arr, conversion):
    """`arr`, converted as `colour_conversion` said.

    On the last axis, so `(rows, cols, 3)` and `(frames, rows, cols, 3)`
    alike. Put the array in the header's shape first.

    Args:
        arr (np.ndarray): The decoded samples.
        conversion (Tuple[str, str]): `colour_conversion`'s answer.

    Returns:
        np.ndarray: The converted samples.
    """
    declared, converted = conversion
    return convert_color_space(arr, declared, converted)


def _jpegls_precision(codestream) -> Optional[int]:
    """The sample precision P a JPEG-LS frame header declares, or None.

    Walks the marker segments from SOI to the SOF55 (`FF F7`) header, by
    each segment's own length. **It does not search for** `FF F7`. A COM
    or APPn payload is opaque bytes and can legally hold that pair, and a
    search would then read a precision out of a comment.

    None when no SOF55 precedes the scan. The caller then reads by
    BitsStored, which is pydicom's default in the same place
    (`jls_info.get("precision", bits_stored)`). No stream `jpegls_decode`
    accepted can reach that: CharLS needs the header to decode at all.
    """
    data = bytes(codestream)
    if data[:2] != b"\xff\xd8":
        return None
    for marker, pos in _jpeg_marker_segments(data, 2):
        if marker == 0xF7:
            return data[pos + 4] if pos + 4 < len(data) else None
        if marker in (0xD9, 0xDA):
            # EOI or SOS: the scan began with no frame header before it.
            return None
    return None


def _jpeg_marker_segments(data, start, stops=(0xD9, 0xDA)):
    """`(marker, pos)` for each marker segment from `start`, by walking.

    Each step is the segment's own length, so a COM or APPn payload --
    opaque bytes that may hold any marker pair -- is stepped over, never
    read (`_jpegls_precision`'s reason). Fill bytes ahead of a
    marker are skipped (ITU-T T.81 B.1.1.2). Ends at a byte that is not a
    marker, at the end of `data`, or after yielding a marker in `stops`:
    by default EOI and SOS, after which entropy-coded data follows.

    One walk for the JPEG-LS readers (`_jpegls_precision`, `_jpegls_near`),
    the JPEG frame header (`_jpeg_frame_type`) and the JPEG 2000 main header (`_j2k_irreversible`, whose segments have
    the same marker-then-length shape between SOC and the first SOT).
    """
    pos = start
    while pos + 1 < len(data):
        if data[pos] != 0xFF:
            return
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        yield marker, pos
        if marker in stops:
            return
        pos += 2 + int.from_bytes(data[pos + 2:pos + 4], "big")


def _jpegls_near(codestream) -> Optional[int]:
    """The NEAR parameter of a JPEG-LS frame's first scan, or None.

    Read from the first SOS (`FF DA`) segment, reached by walking
    (`_jpeg_marker_segments`), never by searching: `Ls` (2 bytes), `Ns`
    (1), `Ns` component specifications of 2 bytes each, then NEAR (ITU-T
    T.87 C.2.3). 0 is lossless; above 0, each sample may differ from its
    source by up to NEAR.

    **Limit: the first scan speaks for the frame.** An ILV 0 stream has
    one scan per component, each with its own NEAR; a stream whose later
    scans use another NEAR than its first is not detected. None when
    there is no SOS before the data ends.
    """
    data = bytes(codestream)
    if data[:2] != b"\xff\xd8":
        return None
    for marker, pos in _jpeg_marker_segments(data, 2):
        if marker == 0xDA:
            if pos + 4 >= len(data):
                return None
            at = pos + 5 + 2 * data[pos + 4]
            return data[at] if at < len(data) else None
    return None


#: The markers in `FF C0`-`FF CF` that are not frame headers: DHT, JPG
#: (reserved) and DAC (ITU-T T.81 Table B.1). A walk that took every `Cn`
#: for a SOF would read a Huffman table ahead of the frame as SOF4.
_JPEG_NOT_FRAME_HEADERS = frozenset({0xC4, 0xC8, 0xCC})


def _jpeg_frame_type(codestream) -> Optional[int]:
    """`n` of the first SOFn frame header in a JPEG stream, or None.

    The frame header names the coding process (ITU-T T.81 Table B.1):
    SOF0, 1, 2, 5, 6, 9, 10, 13 and 14 are DCT processes, lossy by
    definition; SOF3, 7, 11 and 15 are lossless. Reached by walking
    (`_jpeg_marker_segments`), never by searching, so a COM or APPn
    payload holding `FF C0` is stepped over. None when a scan (SOS) or
    the end of the image comes before any frame header, or the data
    ends first.

    The transfer syntax does not settle it: a lossless SOF3 frame under
    `.50` or `.51` decodes bit-exact, so the syntax must not be read as
    evidence of lossy compression, which once recorded can never be
    withdrawn.

    **Limit: the first frame header speaks for the stream.** A hierarchical
    stream (DHP) can follow a DCT frame with lossless differential ones;
    it is read by its first frame.
    """
    data = bytes(codestream)
    if data[:2] != b"\xff\xd8":
        return None
    for marker, _pos in _jpeg_marker_segments(data, 2):
        if 0xC0 <= marker <= 0xCF and marker not in _JPEG_NOT_FRAME_HEADERS:
            return marker - 0xC0
    return None


def _jpeg_precision(codestream) -> Optional[int]:
    """The sample precision P of the first SOFn frame header, or None.

    ITU-T T.81 B.2.2: the frame header is the marker, its two-byte length
    Lf, then P, one byte -- the same layout `_jpegls_precision` reads out
    of SOF55. Reached by the walk `_jpeg_frame_type` takes, so a COM or
    APPn payload holding `FF C3` is stepped over. None when no frame
    header comes before the scan, or the data ends first.
    """
    data = bytes(codestream)
    if data[:2] != b"\xff\xd8":
        return None
    for marker, pos in _jpeg_marker_segments(data, 2):
        if 0xC0 <= marker <= 0xCF and marker not in _JPEG_NOT_FRAME_HEADERS:
            return data[pos + 4] if pos + 4 < len(data) else None
    return None


#: The syntaxes whose frames are ITU-T T.81 streams, whose SOFn frame
#: header `_jpeg_precision` reads: JPEG Baseline and Extended, and JPEG
#: Lossless.
T81_SYNTAXES = frozenset({JPEGBaseline, JPEGExtended, JPEGLossless,
                          JPEGLosslessSV1})


#: A marker, wherever the search starts: `FF` and then anything but 00 (a
#: stuffed byte of entropy-coded data), D0-D7 (a restart marker, which a
#: scan continues across) and `FF` (a fill byte). ITU-T T.81 B.1.1.2 and
#: B.1.1.5 leave entropy-coded data no other way to hold an `FF`. No `+`
#: on the `FF`: with one, a frame padded with a long run of them is
#: searched again from each, 37 s for 100 kB (review of #1272).
_T81_MARKER = re.compile(rb"\xff([^\x00\xff\xd0-\xd7])")

#: The same for JPEG-LS, whose scan data follows an `FF` with a 0 *bit*
#: (ITU-T T.87 A.1), so `FF 00` to `FF 7F` are all data there (#1273).
_T87_MARKER = re.compile(rb"\xff([\x80-\xcf\xd8-\xfe])")


def _t81_markers(data, pattern=_T81_MARKER):
    """``(marker, at)`` for each marker of a T.81 stream, as a decoder finds them.

    `at` is the index just after the marker. Where
    `_jpeg_marker_segments` stops at the first byte that is not a marker,
    this reads on to the next one, as lj92, libjpeg and libjpeg-turbo do:
    across entropy-coded data, and across a stray byte between segments.
    A segment is still stepped over by its length, so nothing inside a COM
    or APPn payload is taken for a marker. Ends after EOI. A JPEG-LS
    stream is walked with `_T87_MARKER`.
    """
    at = 0
    while (found := pattern.search(data, at)) is not None:
        marker, at = found.group(1)[0], found.end()
        yield marker, at
        if marker == 0xD9:
            return
        # SOI and TEM have no segment; every other marker that is left has.
        if marker not in (0xD8, 0x01):
            at += max(2, int.from_bytes(data[at:at + 2], "big"))


class LosslessScans(NamedTuple):
    """What an SOF3 stream's scan headers state; see `_lossless_scans`."""

    per_component: bool
    point_transform: bool


def _lossless_scans(codestream) -> Optional[LosslessScans]:
    """How a lossless (SOF3) JPEG stream codes its components, or None.

    Two facts a decoder gets wrong in silence (#1267):

    * ``per_component``: the first scan holds fewer components than the
      frame header declares, so the rest follow in scans of their own
      (T.81 calls it non-interleaved).
    * ``point_transform``: a scan header states a point transform (its
      `Al`) other than 0. **Every scan is read**, because each component's
      scan states its own.

    None for a stream whose first frame header is not SOF3: in a DCT
    stream the same four bits are successive approximation, which every
    progressive JPEG uses. The other lossless types (SOF7, SOF11, SOF15:
    differential or arithmetic) are None too: neither JPEG Lossless syntax
    holds one, and none could be measured. None where the stream holds no
    whole scan header.

    Args:
        codestream (bytes): One frame's codestream.

    Returns:
        Optional[LosslessScans]: The two facts.
    """
    data = bytes(codestream)
    declared, read, per_component, transformed = None, 0, False, False
    for marker, at in _t81_markers(data):
        if (declared is None and 0xC0 <= marker <= 0xCF
                and marker not in _JPEG_NOT_FRAME_HEADERS):
            if marker != 0xC3 or at + 7 >= len(data):
                return None
            declared = data[at + 7]
        if marker != 0xDA or declared is None or at + 2 >= len(data):
            continue
        holds = data[at + 2]
        # Ns component specifications of two bytes, then Ss, Se, and Ah and
        # Al in one byte (T.81 B.2.3).
        last = at + 3 + 2 * holds + 2
        if last >= len(data):
            break
        per_component = per_component or (read == 0 and holds < declared)
        transformed = transformed or bool(data[last] & 0x0F)
        read += max(holds, 1)
        if read >= declared:
            # Nothing is left to code, so the data is not searched: the
            # common stream, one scan, costs only its headers.
            break
    return LosslessScans(per_component, transformed) if read else None


#: What `_decode_pixels` says in pydicom's place where pydicom is not asked.
PYDICOM_NOT_ASKED = (
    "pydicom was not asked to decode this file: a lossless JPEG scan in it "
    "has a point transform, which a plugin pydicom can use "
    "(pylibjpeg-libjpeg) reads as other samples")

#: The same, for a JPEG-LS stream cut short.
PYDICOM_NOT_ASKED_CUT = (
    "pydicom was not asked to decode this file: a JPEG-LS frame in it has "
    "no end marker (EOI), so it was cut short, and a plugin pydicom can use "
    "(pylibjpeg-libjpeg) fills in what is missing")


def has_a_point_transform(ds) -> bool:
    """Whether a declared frame is lossless JPEG with a point transform (#1267).

    pydicom's `pylibjpeg-libjpeg` plugin, where a user installed it, decodes
    such a frame to other samples with no error (2.5.0, every stream
    measured), and reads every lossless stream without one exactly.

    Under any T.81 syntax, not only JPEG Lossless: the plugin takes a
    lossless frame in a file labelled Baseline or Extended as well.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        bool: False too for fragments that cannot be walked, which the
        decode that follows refuses in its own words.
    """
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    if ts not in T81_SYNTAXES:
        return False
    try:
        scans = [_lossless_scans(frame) for frame in _declared_frames(ds)]
    except Exception:  # pylint: disable=broad-except
        return False
    return any(scan is not None and scan.point_transform for scan in scans)


def _stream_precision(transfer_syntax, frame) -> Tuple[Optional[str], Optional[int]]:
    """``(stream, precision)`` the frame's own header states, or ``(None, None)``.

    One reader per family, one name per family, so ingest's HighBit row
    and its precision row name a stream the same way: a JPEG 2000
    codestream's SIZ (`_j2k_sample_layout`), a JPEG-LS SOF55
    (`_jpegls_precision`), and a T.81 SOFn (`_jpeg_precision`) -- "JPEG
    Lossless stream" under `.57`/`.70`, "JPEG stream" under `.50`/`.51`.
    ``(None, None)`` for any other syntax, an empty frame, or a header
    that does not parse.
    """
    if not frame:
        return None, None
    if transfer_syntax in J2K_SYNTAXES:
        layout = _j2k_sample_layout(frame)
        return ("JPEG 2000 codestream", layout[1]) if layout else (None, None)
    if transfer_syntax in JPEGLS_SYNTAXES:
        precision = _jpegls_precision(frame)
        stream = "JPEG-LS stream"
    elif transfer_syntax in (JPEGLossless, JPEGLosslessSV1):
        precision = _jpeg_precision(frame)
        stream = "JPEG Lossless stream"
    elif transfer_syntax in (JPEGBaseline, JPEGExtended):
        precision = _jpeg_precision(frame)
        stream = "JPEG stream"
    else:
        return None, None
    return (stream, precision) if precision is not None else (None, None)


def frame_precisions(ds) -> list:
    """`_stream_precision` of every declared frame, in frame order.

    Every declared frame, not frame 0, walked as `signed_codestream_refusal`
    walks (`_declared_frames`). Cost: one transient copy of each declared
    frame's bytes.

    Args:
        ds (pydicom.Dataset): The dataset.

    Returns:
        list: One ``(stream, precision)`` pair per declared frame; empty
        on any failure (the decode that follows refuses such a buffer in
        its own words).
    """
    # A frame is a codestream, and one frame's header does not speak for
    # another's samples: `_decode_frame` reads each frame's own, and
    # pydicom's route has to be told each frame's too, or a conformant
    # frame behind a wider frame 0 is extended at frame 0's width and its
    # values change.
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    try:
        return [_stream_precision(ts, frame) for frame in _declared_frames(ds)]
    except Exception:  # pylint: disable=broad-except
        # Not this reader's refusal to make: a buffer that cannot be walked
        # has no precision to read.
        return []


def _j2k_sample_layout(codestream) -> Optional[Tuple[bool, int]]:
    """The `(is_signed, precision)` a JPEG 2000 codestream declares.

    Read from `Ssiz^0`, the first component's sample descriptor in the SIZ
    marker segment: bit 7 is the sign, and the low seven bits are the
    precision minus one (ISO/IEC 15444-1 A.5.1). The first component
    speaks for the frame because every door above reads one array; a
    codestream whose components differ in depth is not one this project
    can carry either way.

    It walks to the SIZ -- SOC first, SIZ immediately after it (15444-1
    A.3, Figure A-3) -- rather than searching for `FF 51`. A JP2 *box* is
    unwrapped first (`_j2k_codestream`): the transfer syntax names a bare
    codestream, but JP2-wrapped files exist, `imagecodecs` decodes them,
    and they must reach the same rule.

    Args:
        codestream (bytes): One frame.

    Returns:
        Optional[Tuple[bool, int]]: The first component's signedness and
        precision, or None when neither form parses (no stream
        `jpeg2k_decode` accepted can reach that); the caller then leaves
        the array exactly as the codec returned it.
    """
    # A search would find the pair wherever it falls (`_jpegls_precision`'s
    # reason); the two steps are mandatory, so a stream that fails them is
    # not a codestream.
    #
    # The offsets are pydicom's own, from `pydicom.pixels.utils.
    # get_j2k_parameters`. Ported rather than imported, because the name a
    # caller would reach it by has already moved once and its old home is
    # deprecated for removal in pydicom 4.0, and because this handler
    # exists for the files pydicom cannot decode: the rule that decides
    # whether to refuse must not come from the library being worked around.
    # Two arms are ours and not pydicom's: a JP2 box declaring length 0
    # that is not the codestream returns None where pydicom's walk would
    # not terminate, and an XLBox `jp2c` (LBox 1) is read.
    data = bytes(codestream)
    offset = _j2k_codestream(data)
    if offset is None:
        return None
    if data[offset:offset + 2] != b"\xff\x4f":
        return None
    if data[offset + 2:offset + 4] != b"\xff\x51":
        return None
    if offset + 42 >= len(data):
        return None
    ssiz = data[offset + 42]
    return bool(ssiz & 0x80), (ssiz & 0x7F) + 1


def _j2k_codestream(data) -> Optional[int]:
    """Where the codestream starts in `data`: 0, or past a JP2 box.

    `_j2k_sample_layout` and `_j2k_irreversible` share this one unwrap,
    so the XLBox handling (a box whose LBox is 1 carries its length in an
    8-byte XLBox and has a 16-byte header) lives in one place. None when
    `data` is a JP2 file whose boxes do not lead to a `jp2c`, or a box
    that is not the codestream claims the rest of the file or a length
    shorter than its own header. The caller checks for SOC itself.
    """
    offset = 0
    if data.startswith(b"\x00\x00\x00\x0c\x6a\x50\x20\x20"):
        # A JP2 file: 12-byte signature box, then boxes until `jp2c`,
        # whose payload is the codestream. A box is LBox (4 bytes), TBox
        # (4), then its payload -- unless LBox is 1, when the length is
        # the 8-byte XLBox that follows TBox and the header is 16 bytes
        # (15444-1 I.4). A walk reading LBox alone would step an XLBox
        # `jp2c` 1 byte into its own codestream and never find it: the
        # frame would pass the signedness gate unjudged.
        offset = 12
        while offset + 8 <= len(data):
            length = int.from_bytes(data[offset:offset + 4], "big")
            header = 8
            if length == 1:
                # A file that ends inside the XLBox reads a short slice,
                # which `int.from_bytes` takes without raising. No guard:
                # on a `jp2c` box the 16-byte step overruns the end and
                # fails the SOC check; on any other box the number fails
                # the header check, or is 16 or more and steps past the end.
                length = int.from_bytes(data[offset + 8:offset + 16], "big")
                header = 16
            if data[offset + 4:offset + 8] == b"\x6a\x70\x32\x63":
                # LBox 0 means "to the end of the file", which for the
                # codestream box is exactly where the codestream runs.
                offset += header
                break
            if length < header:
                # A box claiming the rest of the file (0) that is not the
                # codestream, or a length shorter than its own header:
                # stepping by it would loop or land inside the header.
                return None
            offset += length
        else:
            return None
    return offset


def _j2k_irreversible(codestream) -> Optional[bool]:
    """Whether a JPEG 2000 codestream uses the 9-7 irreversible wavelet.

    Read from the COD marker segment's SPcod transformation byte, 0 for
    the 9-7 irreversible filter and 1 for the 5-3 reversible one (ISO/IEC
    15444-1 A.6.1), `Lcod` + `Scod` + four bytes of SGcod + four of SPcod
    past the marker. The main header is **walked** from SOC to the first
    SOT (`_jpeg_marker_segments`), never searched: a COM payload can hold
    `FF 52`. A JP2 box is unwrapped first (`_j2k_codestream`).

    None when there is no COD in the main header, or the byte is neither
    value. Limits, stated: a COC that overrides the transform for one
    component and a tile-part COD are not read; and a reversible
    codestream truncated at a lossy rate is lossy in fact and cannot be
    told from a lossless one by its header.
    """
    data = bytes(codestream)
    offset = _j2k_codestream(data)
    if offset is None or data[offset:offset + 2] != b"\xff\x4f":
        return None
    for marker, pos in _jpeg_marker_segments(data, offset + 2,
                                             stops=(0x90, 0x93, 0xD9)):
        if marker == 0x52:
            transform = data[pos + 13] if pos + 13 < len(data) else None
            return {0: True, 1: False}.get(transform)
    return None


def _sign_extend(arr, ds, precision=None):
    """A lossless-JPEG or JPEG-LS decode, as the signed values it holds.

    `ljpeg_decode`, `jpegsof3_decode` and `jpegls_decode` return every
    sample as its masked unsigned bit pattern and never sign-extend, at
    every BitsStored: a signed 12-bit -800 comes back as `uint16` 3296.
    This is the rule pydicom applies with its own plugins -- keep the low
    `width` bits and extend bit `width` - 1 -- and matches pydicom with
    pylibjpeg-libjpeg and pyjpegls at 8, 12 and 16 bits. At a width equal
    to the output's it is a pure reinterpretation.

    `width` is `precision` when the caller passes one, and BitsStored
    otherwise. `_decode_frame` passes a JPEG-LS frame's own precision.
    For JPEG Lossless it passes the stream's precision only when that is
    **wider** than BitsStored -- PS3.5 8.2.1 has the stream's own
    characteristics control the decompression where they contradict the
    Data Elements -- and nothing otherwise, so the width is
    `max(precision, BitsStored)`. A stream narrower than BitsStored is
    extended from BitsStored too; whether it should extend from its own
    precision, as JPEG-LS does, is not decided here.
    `io_handlers._decode_pixels` calls this on pydicom's route, frame by
    frame on the same terms, after asking pydicom not to mask a stream
    any of whose frames is wider (`frame_precisions`).

    Called for .57/.70/.80/.81 unconditionally, and for JPEG 2000 only for
    an unsigned codestream under PixelRepresentation 1, where
    `_against_pixel_representation` passes the codestream's own precision.
    Do not pass it a *signed* decode: nothing checks the input dtype.

    With PixelRepresentation other than 1 it returns the codec's array
    object itself, not a view: an unsigned decode is untouched.

    Args:
        arr (np.ndarray): The unsigned decode.
        ds (pydicom.Dataset): The dataset.
        precision (int, optional): The width to extend from, in place of
            BitsStored.

    Returns:
        np.ndarray: The signed values, in the signed dtype of the same
        width, or `arr` itself.

    Raises:
        RuntimeError: When the width is below 1 or wider than the decoded
            array's container, naming whether it came from the stream's
            precision or from BitsStored.
    """
    # A signed J2K codestream never reaches here -- `jpeg2k_decode` has
    # already returned signed, sign-extended samples, which this would
    # return unchanged. That is pydicom's split too:
    # `_apply_sign_correction` shifts a J2K decode only when the
    # codestream's signedness and PixelRepresentation disagree.
    #
    # Read with `getattr`, never `ds.get`: on a `MagicMock(spec=Dataset)`
    # `ds.get` hands back a mock, where `getattr(..., 0)` hands back the
    # default.
    if int(getattr(ds, "PixelRepresentation", 0) or 0) != 1:
        return arr
    bits = arr.dtype.itemsize * 8
    bits_stored = int(getattr(ds, "BitsStored", bits) or bits)
    # No HighBit check here, deliberately. HighBit is an input to no
    # decoder here, and a refusal on it would depend on the sign bit while
    # the same header over an unsigned frame is read in silence; it would
    # also claim a sign extension "from BitsStored", which is false on the
    # JPEG-LS and JPEG 2000 routes. A header rule asks the question for
    # every route, and answers it with a WARNING row at ingest:
    # `io_handlers._high_bit_mismatch`. Do not put a refusal back here: it
    # would refuse on one route what every other route reads.
    # The stream's precision where it has one, not BitsStored. The
    # two agree for every conformant encoder. `imagecodecs.jpegls_encode`
    # given no `bitspersample` (it took none before 2026.10.10) writes a
    # 12-bit pattern as a precision-16 stream, which pydicom with pyjpegls
    # reads by its precision: 3296 for -800's pattern. A stream narrower than
    # BitsStored (precision 12 under BitsStored 16) is read by its 12 bits
    # the same way, -800. A precision-8 stream under BitsStored 12 and
    # BitsAllocated 16 reaches here already widened to `uint16`
    # (`_in_declared_container`), so it is extended from 8 inside
    # `int16`, pydicom's answer.
    width = precision or bits_stored
    if not 1 <= width <= bits:
        # A width the container cannot hold: the shift below would be
        # negative. One guard, naming where the width came from. BitsStored
        # above the container is refused by pydicom's validation before any
        # decode unless the container is one nothing widens -- a
        # precision-8 JPEG Lossless stream under BitsAllocated 32,
        # BitsStored 12. CharLS and openjpeg return a container at least as
        # wide as the precision they read, so a precision width reaches
        # here only from a misread header.
        source = ("its stream's precision" if precision
                  else "BitsStored")
        raise RuntimeError(
            f"cannot sign-extend a {arr.dtype} decode from {source} "
            f"{width}: the codec returns samples at most {bits} bits wide")
    shift = bits - width
    # Shift left while unsigned, reinterpret, then shift right while
    # signed: numpy's `>>` is arithmetic on a signed dtype and logical on
    # an unsigned one, so the order is the whole of the sign extension.
    return (arr << shift).view(np.dtype(f"i{arr.dtype.itemsize}")) >> shift


def _in_declared_container(arr, ds):
    """A JPEG decode, in the container the header declares.

    Widens a `uint8` decode to `uint16`, and an `int8` one to `int16`,
    under BitsAllocated 16; everything else is returned as it is (a decode
    wider than its container is left for the dtype guard to refuse).
    Exact, so it writes no row and logs nothing. Call it before
    `_sign_extend`, so a signed sample is sign-extended inside the
    declared container rather than the codec's.

    Args:
        arr (np.ndarray): The codec's decode.
        ds (pydicom.Dataset): The dataset.

    Returns:
        np.ndarray: The widened array, or `arr`.
    """
    # lj92, libjpeg-turbo, CharLS and openjpeg return the narrowest
    # container that holds the stream's precision: `uint8` for 8 or less,
    # whatever BitsAllocated says -- `int8` from openjpeg when a JPEG 2000
    # codestream is signed (lj92 and CharLS return unsigned patterns).
    # Without this a precision-8 stream under BitsAllocated 16 would reach
    # the dtype guard as 8-bit and be refused. pydicom with pyjpegls widens
    # the same stream, and Pillow gives `int16` for a signed one; for JPEG
    # Lossless pydicom with pylibjpeg-libjpeg raises on these files, so
    # there the doors agree with each other and not with pydicom.
    #
    # Read with `getattr`, never `ds.get`, for `_sign_extend`'s reason.
    if int(getattr(ds, "BitsAllocated", 0) or 0) == 16:
        if arr.dtype == np.uint8:
            return arr.astype(np.uint16)
        if arr.dtype == np.int8:
            return arr.astype(np.int16)
    return arr


def _against_pixel_representation(arr, ds, layout):
    """A JPEG 2000 decode against the signedness its header declares.

    `jpeg2k_decode` returns the codestream's own signedness whatever
    PixelRepresentation says. An **unsigned codestream under
    PixelRepresentation 1** is reinterpreted by the header, through
    `_sign_extend` at the *codestream's* precision (pydicom's
    `_apply_sign_correction`). A **signed codestream under
    PixelRepresentation 0** is refused.

    Args:
        arr (np.ndarray): The decode, in its declared container.
        ds (pydicom.Dataset): The dataset.
        layout (Optional[Tuple[bool, int]]): `_j2k_sample_layout`'s
            answer; None returns `arr` untouched.

    Returns:
        np.ndarray: The decode, reinterpreted where needed.

    Raises:
        RuntimeError: For a signed codestream under PixelRepresentation 0,
            in `signed_codestream_words`; besides what `_sign_extend`
            raises.
    """
    # The unsigned case is a real file: pydicom's own
    # `J2K_pixelrep_mismatch.dcm`, whose precision-13 unsigned codestream
    # holds `6192` for `-2000`; both of pydicom's plugins read it by the
    # header as `int16 -2000`. The codestream's precision, not BitsStored,
    # because where the two differ only the precision gives pydicom's
    # values. The signed case has no pydicom answer to agree with: at a
    # precision equal to the container's pydicom's correction does nothing,
    # and its plugins return different arrays, neither of them the file's
    # samples. It is normally refused ahead of any decoder, by
    # `signed_codestream_refusal` in `io_handlers._decode_pixels`; the raise
    # here is its twin for this module's decode called alone.
    if layout is None:
        return arr
    codestream_signed, precision = layout
    declared_signed = int(getattr(ds, "PixelRepresentation", 0) or 0) == 1
    if codestream_signed == declared_signed:
        return arr
    if codestream_signed:
        # Unreachable through `io_handlers._decode_pixels`, whose
        # `signed_codestream_refusal` gate refuses the file before any
        # decoder is asked. Kept for `decode_declared_frames` called
        # alone, in the gate's own words.
        raise RuntimeError(signed_codestream_words(precision))
    # Unsigned codestream under PixelRepresentation 1. `_sign_extend`
    # reads that 1 for itself and would return the array untouched under
    # any other value, which is why the branch above cannot fall through
    # to it.
    return _sign_extend(arr, ds, precision)


def signed_codestream_words(precision) -> str:
    """The one spelling of the signed-codestream refusal.

    Args:
        precision (int): The codestream's precision.

    Returns:
        str: The refusal text.
    """
    return (f"the JPEG 2000 codestream is signed at precision {precision}, "
            f"where PixelRepresentation 0 declares unsigned samples: no "
            f"decoder here returns these samples unsigned -- Pillow shifts "
            f"them by 2^(precision-1), pylibjpeg-openjpeg returns their bit "
            f"patterns, and `jpeg2k_decode` returns them signed -- so there "
            f"is no unsigned reading of this file to stand behind")


def _declared_frames(ds):
    """The declared frames' bytes, walked the way pydicom's decoder walks them.

    The count is `offset_table_frame_count`'s reading, so an excess a
    table names -- or one no table names -- is not read, and the
    walk takes the Extended Offset Table when pydicom's decoder does
    (`extended_offsets`). Raises what `generate_frames` raises; both
    callers catch it.
    """
    counted = offset_table_frame_count(ds)
    declared = (counted[1] if counted is not None
                else max(1, int(getattr(ds, "NumberOfFrames", 1) or 1)))
    return islice(generate_frames(ds.PixelData, number_of_frames=declared,
                                  extended_offsets=extended_offsets(ds)),
                  declared)


def signed_codestream_refusal(ds) -> Optional[str]:
    """The refusal for a signed JPEG 2000 codestream under PixelRepresentation 0.

    Asks the SIZ of every declared frame, and only those (`_declared_frames`),
    so it is one answer whichever decoder would have run. Raise the words
    **before pydicom is asked**, as `io_handlers._decode_pixels` does. Never
    raises of its own.

    Cost: one transient copy of each declared frame's bytes
    (`generate_frames` joins its fragments), and a read of its first 43.

    Args:
        ds (pydicom.Dataset): The dataset.

    Returns:
        Optional[str]: `signed_codestream_words` for the first signed
        frame, or None: the syntax is not JPEG 2000, PixelRepresentation
        is not 0 (or is absent, empty or not an integer), no declared
        frame's SIZ says signed, or the buffer cannot be walked.
    """
    # Before pydicom, because pydicom's Pillow plugin decodes such a file
    # at monochrome depths and 8-bit colour and returns the samples shifted
    # by 2^(bits-1) -- `[-32768, -800, -1]` as `uint16 [0, 31968, 32767]` --
    # with no error.
    #
    # None for an absent, empty or non-integer PixelRepresentation: the
    # words cite "PixelRepresentation 0", which such a file never wrote,
    # and pydicom's own validation refuses it in words that name the
    # element (a Type 1 element, PS3.3 C.7.6.3).
    #
    # An excess frame beyond NumberOfFrames is not read: ingest drops it
    # with its own row, and its sign is not a reason to refuse the frames
    # it keeps; the decode is asked with `allow_excess_frames=False`, so a
    # signed codestream there never reaches a reader. The walk takes the
    # Extended Offset Table when pydicom's decoder does, so a fragment no
    # frame names cannot join a signed codestream and hide its SIZ. A
    # buffer that cannot be walked, or a SIZ that does not parse, has no
    # sign to read: the decoder that runs next refuses it in its own words.
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    if ts not in J2K_SYNTAXES:
        return None
    try:
        if int(ds.PixelRepresentation) != 0:
            return None
        signed = None
        for frame in _declared_frames(ds):
            layout = _j2k_sample_layout(frame)
            if layout is not None and layout[0]:
                signed = signed_codestream_words(layout[1])
                break
    except Exception:  # pylint: disable=broad-except
        # Not this gate's refusal to make: see the comment at the top of
        # this function (the decoder that runs next refuses it).
        return None
    # **Withheld only where pydicom refuses the header** (#1085), so its
    # sentence naming the element is the one given, as for the 1-bit and
    # ragged refusals; the decode that follows raises it. **Not where it
    # could not be asked** (`HEADER_UNASKED`): those two lose only their
    # wording then, but withholding this one would hand the file to
    # Pillow, which shifts its samples with no error. Fail closed.
    if signed is not None and _header_verdict(ds) == HEADER_REFUSED:
        return None
    return signed


def cut_lossless_jpeg_words(ds) -> Optional[str]:
    """The refusal for a lossless JPEG frame cut short, or None (#1271).

    A frame is cut short when its frame header is SOF3 and its markers
    reach no EOI (`_without_eoi`). Asked **before pydicom**, of every
    declared frame, because every decoder here may answer such a frame
    with an image and no error: `ljpeg_decode` reads past the end of the
    data as zero bits, which only some Huffman tables make an error, and
    pydicom's `pylibjpeg-libjpeg` plugin and `jpeg_decode` fill the
    missing part. Never raises.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        Optional[str]: The refusal, naming the first such frame where the
        file declares more than one.
    """
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    if ts not in T81_SYNTAXES:
        return None
    try:
        cut, frames = None, 0
        for number, frame in enumerate(_declared_frames(ds), start=1):
            frames = number
            if cut is None and _without_eoi(frame) == 3:
                cut = number
    except Exception:  # pylint: disable=broad-except
        # Fragments that cannot be walked: the decode refuses them.
        return None
    # Withheld only where pydicom refuses the header, and not where it
    # could not be asked, for the reason `signed_codestream_refusal` gives.
    if cut is None or _header_verdict(ds) == HEADER_REFUSED:
        return None
    which = f"frame {cut} of {frames}" if frames > 1 else "the frame"
    return (f"the lossless JPEG stream of {which} has no end marker (EOI), "
            f"so it was cut short: a decoder here would return an image "
            f"with samples the file does not hold")


def _without_eoi(codestream, jpeg_ls=False) -> Optional[int]:
    """The frame type `n` (SOFn) of a JPEG stream with no EOI marker, or None.

    None for a stream that reaches an EOI marker, and for one with no
    frame header to say what it is. The markers are walked, never searched
    for: `FF D9` inside a segment, between two scans too, is that
    segment's content. An SOI after the frame header is another stream's,
    which pydicom joins on where a file has more fragments than frames and
    no offset table; its EOI does not close the first. Damage that makes a
    marker segment out of scan data can step over the real EOI, and such a
    stream answers as a cut one, even where `ljpeg_decode` would ignore the
    damage. With `jpeg_ls`, the frame header is SOF55 and the scan data is
    read by T.87's escape rule.
    """
    kind = None
    for marker, _at in _t81_markers(
            bytes(codestream), _T87_MARKER if jpeg_ls else _T81_MARKER):
        if kind is None and (marker == 0xF7 if jpeg_ls else (
                0xC0 <= marker <= 0xCF
                and marker not in _JPEG_NOT_FRAME_HEADERS)):
            kind = marker - 0xC0
        if marker == 0xD9:
            return None
        if marker == 0xD8 and kind is not None:
            return kind
    return kind


def has_a_dct_frame_without_eoi(ds) -> bool:
    """Whether a declared frame under `.50`/`.51` is DCT with no EOI marker (#1271).

    pydicom's `pylibjpeg-libjpeg` plugin returns an image for most such
    frames, the missing part filled in, with no error. Pillow refuses one
    that lost data, and reads one that lost the marker alone where padding
    follows, so this picks who is asked and refuses nothing. Never raises.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        bool: False too for fragments that cannot be walked.
    """
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    if ts not in (JPEGBaseline, JPEGExtended):
        return False
    try:
        return any(_without_eoi(frame) not in (None, 3)
                   for frame in _declared_frames(ds))
    except Exception:  # pylint: disable=broad-except
        return False


def has_a_jpeg_ls_frame_without_eoi(ds) -> bool:
    """Whether a declared frame is JPEG-LS with no EOI marker (#1273).

    pydicom's `pylibjpeg-libjpeg` plugin fills in the missing part of such
    a frame, with no error. CharLS, behind `imagecodecs`, refuses it, so
    this picks who is asked and refuses nothing. Never raises.

    Args:
        ds (pydicom.Dataset): The dataset about to be decoded.

    Returns:
        bool: False too for fragments that cannot be walked.
    """
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    if ts not in JPEGLS_SYNTAXES:
        return False
    try:
        return any(_without_eoi(frame, jpeg_ls=True) is not None
                   for frame in _declared_frames(ds))
    except Exception:  # pylint: disable=broad-except
        return False


def _decode_scan_per_component(bitstream):
    """A lossless JPEG frame coded one scan per component, by libjpeg-turbo.

    `ljpeg_decode` reads the first scan as every component's and returns an
    image of the right shape and dtype (imagecodecs 2026.11.11, #1267).
    A stream cut short never arrives: `cut_lossless_jpeg_words` refused it.

    Args:
        bitstream (bytes): One frame's codestream.

    Returns:
        np.ndarray: The samples as coded, with no colour conversion.

    Raises:
        ImagecodecsUnavailable: When the `_jpeg` module did not load.
    """
    try:
        # Both colour spaces named, and the same, so nothing is converted:
        # with neither, a JFIF or Adobe marker saying YCbCr makes
        # libjpeg-turbo ask for a conversion lossless mode does not have,
        # and the frame is refused. The name is not a claim about the
        # samples; `_FALLBACK_PHOTOMETRICS` decides the label.
        return imagecodecs.jpeg_decode(bitstream, colorspace="RGB",
                                       outcolorspace="RGB")
    except _delayed_import_error():
        # The module this arm uses, which is not the one `CODEC_MODULES`
        # gives for the file's syntax.
        raise _codec_module_unavailable(JPEGBaseline) from None


def _decode_frame(transfer_syntax, bitstream, ds, beyond=None):
    """One frame's codestream to an array, by the codec its syntax names.

    Args:
        transfer_syntax (UID): The file's transfer syntax.
        bitstream (bytes): One frame's codestream.
        ds (pydicom.Dataset): The dataset.
        beyond (dict, optional): For `.57`/`.70` under PixelRepresentation
            1: filled with `_masked_beyond_precision`'s facts when the
            codec returns a sample above the stream's own precision, which
            the sign extension then reads from its low bits (#682). Holds
            the widest frame's, and its largest sample, across calls.

    Returns:
        np.ndarray: The frame.

    Raises:
        ValueError: For a JPEG Baseline or Extended stream that does not
            end in EOI (it was cut short).
        RuntimeError: For a syntax this handler does not decode; besides
            what the codecs, `_sign_extend` and
            `_against_pixel_representation` raise.
    """
    if transfer_syntax in [JPEGLossless, JPEGLosslessSV1]:
        # lj92 reads one byte past the end of its input, so on an
        # odd-length codestream with nothing after it -- `ljpeg_encode`
        # output handed straight in -- it can raise `LJ92_ERROR_CORRUPT`. A
        # conformant file pads every item to even length (PS3.5 7.5), and
        # that pad is the byte lj92 reads. But pydicom writes and reads an
        # odd item length without complaint and `generate_frames` hands it
        # over as stored, so the pad is added here, the one call every door
        # reaches. Appended, after the EOI marker, where conformant framing
        # would have written it; never prepended, which breaks the SOI.
        # `jpegsof3_decode` needs no pad; it is the codec to switch to if
        # this is ever not enough.
        if len(bitstream) % 2:
            bitstream = bytes(bitstream) + b"\x00"
        # Extended from the stream's own precision where it is wider than
        # BitsStored, and from BitsStored otherwise: the wider of the two
        # (from BitsStored 8 a 12-bit -2048 would read 0). None, not
        # BitsStored, for the narrower case, so the BitsStored reading and
        # its refusal words ("from BitsStored") are the ones that run.
        precision = _jpeg_precision(bitstream)
        bits_stored = int(getattr(ds, "BitsStored", 0) or 0)
        width = (precision if precision is not None
                 and precision > bits_stored else None)
        scans = _lossless_scans(bitstream)
        raw = _in_declared_container(
            _decode_scan_per_component(bitstream)
            if scans is not None and scans.per_component
            else imagecodecs.ljpeg_decode(bitstream), ds)
        if beyond is not None:
            _masked_beyond_precision(raw, ds, precision, width, beyond)
        return _sign_extend(raw, ds, width)
    if transfer_syntax in [JPEGBaseline, JPEGExtended]:
        # Reached through the fallback, monochrome only
        # (`io_handlers._FALLBACK_JPEG`): 12-bit JPEG Extended, which
        # Pillow refuses. No container widening and no sign extension:
        # pydicom applies neither to these syntaxes, and a decode that
        # disagrees with BitsAllocated or PixelRepresentation is refused
        # by the fallback's dtype check.
        #
        # **A stream that does not end in EOI is refused first.**
        # libjpeg-turbo treats a premature end of data as a warning and
        # fills the rest of the image with mid-grey -- 128, or 2048 at 12
        # bits -- so a file cut short would decode to rows it never held,
        # pass every check after the decode, and be stored with no row.
        # A stream closed with EOI after data lost from its middle still
        # decodes with the fill; that is the mid-stream limit
        # `docs/codecs.md` states.
        # Trailing 0x00 and 0xFF are padding: an item is padded to even
        # length, and DCMTK writes `ff d9 ff` (pydicom's `JPEG-lossy.dcm`).
        if not bytes(bitstream).rstrip(b"\x00\xff").endswith(b"\xff\xd9"):
            raise ValueError(
                "the JPEG stream ends without an EOI marker, so it was cut "
                "short: libjpeg-turbo would fill the missing rows with "
                "mid-grey")
        return imagecodecs.jpeg_decode(bitstream)
    if transfer_syntax in J2K_SYNTAXES:
        # HTJ2K included, through `jpeg2k_decode`: see `J2K_SYNTAXES`.
        #
        # The codestream's own SIZ header, per frame, for the same reason
        # the JPEG-LS branch below reads its own: a frame is a codestream
        # and one frame's header does not speak for another's samples.
        #
        # In the declared container first, as the other JPEG arms are.
        # openjpeg returns `uint8` or `int8` for a precision of 8 or less
        # whatever BitsAllocated says, and Pillow, at pydicom's door,
        # returns the same samples in 16 bits. Without the widening the
        # fallback would refuse such a file against BitsAllocated 16, or
        # fail to sign-extend an unsigned one from its precision, while
        # pydicom read it: an answer that depended on which plugins were
        # installed. Before `_against_pixel_representation`, so an
        # unsigned precision-8 stream under PixelRepresentation 1 is
        # extended inside `uint16`, which is Pillow's `int16` answer.
        return _against_pixel_representation(
            _in_declared_container(imagecodecs.jpeg2k_decode(bitstream), ds),
            ds, _j2k_sample_layout(bitstream))
    if transfer_syntax in [JPEGLSLossless, JPEGLSLossy]:
        # Each frame's own precision, parsed from its own header: a frame
        # is a codestream, and one frame's header does not speak for
        # another's samples. pydicom's whole-array read applies
        # the last frame's precision to every frame; its per-frame read
        # does what this does.
        return _sign_extend(
            _in_declared_container(imagecodecs.jpegls_decode(bitstream), ds),
            ds, _jpegls_precision(bitstream))
    raise RuntimeError(f"Unsupported syntax: {transfer_syntax}")


def _masked_beyond_precision(raw, ds, precision, width, beyond):
    """Record a lossless T.81 sample above its stream's precision, before the sign extension (#682).

    Under PixelRepresentation 1, `_sign_extend` reads each sample from
    its low `max(precision, BitsStored)` bits. Where BitsStored is no wider
    than the stream's precision, a sample the codec returns above
    `2^precision - 1` is read from its low bits -- 4970 at precision 12
    reads 874 -- and the stored array's range is a conformant stream's, so
    `io_handlers._samples_beyond_stream_precision`, which reads only the
    array after this, cannot see it. This reads the codec's own array,
    before the extension.

    Args:
        raw (np.ndarray): The codec's decode, in its declared container.
        ds (pydicom.Dataset): The dataset.
        precision (Optional[int]): The stream's declared precision.
        width (Optional[int]): What `_sign_extend` is passed.
        beyond (dict): Filled in place with ``{precision, stream, sample,
            reads, width}``, plain ints and a string so they ride `meta`
            out of a spawned worker, when this frame's are wider, or the
            same width with a larger sample, than what it holds.
    """
    # PixelRepresentation 0 is not hooked: `_sign_extend` returns the array
    # untouched there, and the post-decode bound already sees the sample.
    # `reads` is the extension itself on that one sample, so there is no
    # second formula for the arithmetic (a `& mask` would agree at
    # PixelRepresentation 1, and is not used for that reason).
    if (precision is None or raw.size == 0
            or int(getattr(ds, "PixelRepresentation", 0) or 0) != 1):
        return
    sample = int(raw.max())
    if sample <= (1 << precision) - 1:
        return
    if beyond and (beyond["precision"], beyond["sample"]) >= (precision, sample):
        return
    reads = int(_sign_extend(np.array([sample], dtype=raw.dtype), ds, width)[0])
    beyond.clear()
    beyond.update(precision=precision, stream="JPEG Lossless stream",
                  sample=sample, reads=reads,
                  width=width or int(getattr(ds, "BitsStored", 0) or 0))


def decode_declared_frames(ds, number_of_frames, beyond=None, held=None):
    """Decode the first `number_of_frames` frames, and ask nothing else.

    For `io_handlers._decode_pixels`' fallback. **It does not compare
    the offset table with NumberOfFrames**: the caller has already asked
    `offset_table_frame_count` and decided.

    Args:
        ds (pydicom.Dataset): The dataset.
        number_of_frames (int): How many frames to decode, from the first.
        beyond (dict, optional): Handed to every frame's `_decode_frame`
            (#682).
        held (int, optional): The frames the buffer holds one per fragment
            (`read_one_per_fragment`), walked by so that each fragment is
            a frame (#1088); the first `number_of_frames` are decoded.

    Returns:
        np.ndarray: the frame for one, the frames stacked for more. The
        caller checks dtype and size against the header.

    Raises:
        RuntimeError: When imagecodecs did not import (`_unavailable`,
            raised `from None`, so the import error's words are in
            neither the message nor the chain), besides what
            `_decode_frame` raises.
    """
    # A mismatch check here would refuse an excess ingest means to
    # truncate, rejecting a file it means to keep. The refusal of a
    # mismatch is `_decode_with_imagecodecs`', and
    # `Instance.get_pixel_data()`'s through `frame_count_mismatch`; this is
    # not a third spelling of it. `islice`, because
    # `generate_frames(buf, number_of_frames=1)` yields every frame a
    # populated Basic Offset Table names, not one: without it an excess
    # would be decoded whole.
    if not is_available():
        raise _unavailable() from None
    transfer_syntax = ds.file_meta.TransferSyntaxUID
    try:
        frames = [_decode_frame(transfer_syntax, bitstream, ds, beyond)
                  for bitstream in islice(
                      # `held`, not the declared count, for whole
                      # streams: under one declared frame the generator
                      # joins every fragment into one buffer (#1088).
                      generate_frames(ds.PixelData,
                                      number_of_frames=held or number_of_frames,
                                      extended_offsets=extended_offsets(ds)),
                      number_of_frames)]
    except _delayed_import_error():
        if transfer_syntax not in CODEC_MODULES:
            raise
        raise _codec_module_unavailable(transfer_syntax) from None
    return frames[0] if number_of_frames == 1 else np.stack(frames)
